"""Reproduce Xtra/X-TRA retailer rejections and expose safe failure categories."""
import os
import unittest
from unittest.mock import Mock, patch

import requests
import pilot_amazon
import pilot_oracle
from pilot_product_evidence import provider_failure, provider_results, retailer_site_results


class BrandVariantTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)

    def test_brand_spelling_variants_match_in_both_titles_and_metadata(self):
        variants = ('Xtra', 'X-TRA', 'X–TRA', 'X.TRA', 'X TRA')
        for requested in variants:
            for listed in variants:
                with self.subTest(requested=requested, listed=listed):
                    words = pilot_oracle.brand_words(requested)
                    self.assertTrue(pilot_oracle.matches_brand({}, f'Lessive liquide {listed} 44 lavages', words))
                    self.assertTrue(pilot_oracle.matches_brand({'brand': listed}, 'Lessive liquide', words))

    def test_other_brands_substrings_and_substitutes_remain_excluded(self):
        for title in ('Extra 44 washes', 'Xtramax 44 washes', 'X-trade 44 washes',
                      'SKIP 44 washes', 'BISSELL CrossWave', 'Alternative compatible X-TRA 44 washes'):
            self.assertFalse(pilot_oracle.matches_brand({}, title, ['xtra']), title)
        self.assertFalse(pilot_oracle.matches_brand({'brand': 'Ariel'}, 'X-TRA 44 washes', ['xtra']))
        self.assertFalse(pilot_oracle.matches_brand({}, 'Dashcam 44 washes', ['dash']))
        self.assertTrue(pilot_oracle.matches_brand({}, 'Lessive Le-Chat 44 lavages', ['le', 'chat']))

    def test_observed_retailer_titles_reach_price_and_count_checks(self):
        entries = [
            ('Auchan', 'X-TRA Lessive liquide format économique 41 lavages', 41),
            ('Auchan', 'X-TRA Lessive liquide protection des couleurs 38 lavages', 38),
            ('Auchan', 'X-TRA Lessive liquide Total 4+1 63 lavages', 63),
            ('Carrefour', 'Lessive liquide Total 4en1 X-TRA', 44),
            ('Intermarché', 'Lessive liquide Total savon de Marseille et aloé vera X-Tra', 63),
            ('Intermarché', 'Lessive liquide Total X-Tra - Intermarché', 27),
        ]
        domains = {'Auchan': 'auchan.fr', 'Carrefour': 'carrefour.fr', 'Intermarché': 'intermarche.com'}
        by_retailer, details = {}, {}
        for i, (retailer, title, washes) in enumerate(entries):
            link = f'https://www.{domains[retailer]}/p/{i}'
            by_retailer.setdefault(retailer, []).append({'title': title, 'source': retailer, 'link': link})
            details[link] = {'_detail_status': 'verified_product', '_product_brand': 'X-TRA',
                             '_product_title': title, '_product_details': f'Nombre de lavages: {washes}',
                             'price': 'EUR 10.00', 'extracted_price': 10.0}
        def sites(query, retailer, *args, **kwargs):
            return by_retailer.get(retailer, [])
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=[]), \
             patch('pilot_oracle.amazon_results', return_value=[]), \
             patch('pilot_oracle.retailer_site_results', side_effect=sites), \
             patch('pilot_oracle.fetch_product_details', side_effect=lambda url, domains: details[url]) as fetch:
            result = pilot_oracle.search_price_offers('Xtra', 'fr', None, 'fr')
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual(len(result['offers']), 5)
        self.assertEqual({o['retailer'] for o in result['offers']}, {'Auchan', 'Carrefour', 'Intermarché'})
        self.assertNotIn('brand_mismatch', {c['reason'] for c in result['diagnostics']['candidates']})
        self.assertEqual(sum(c['reason'] == 'outlet_limit' for c in result['diagnostics']['candidates']), 1)

    def test_off_brand_pages_do_not_consume_three_product_candidate_slots(self):
        rows = [{'title': title, 'link': f'https://www.lidl.fr/p/{i}'}
                for i, title in enumerate(('Informations produits', 'SKIP Lessive 54 lavages',
                                           'BISSELL Aspirateur', 'X-TRA Lessive 44 lavages'))]
        response = Mock()
        response.json.return_value = {'organic_results': rows}
        trace = {}
        with patch('pilot_product_evidence.requests.get', return_value=response):
            result = retailer_site_results('Xtra lessive liquide site:lidl.fr', 'Lidl', ('lidl.fr',),
                'France', 'fr', 'fr', 'key', diagnostics=trace,
                candidate_filter=lambda row: pilot_oracle.matches_brand(row, row['title'], ['xtra']))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'X-TRA Lessive 44 lavages')
        self.assertEqual(len(trace['discarded_links']), 3)
        self.assertTrue(all(r['reason'] == 'brand_mismatch' for r in trace['discarded_links']))

    def test_brand_fix_does_not_invent_a_price_for_blocked_page(self):
        row = {'title': 'Lessive liquide X-TRA 44 lavages', 'source': 'Carrefour',
               'link': 'https://www.carrefour.fr/p/xtra'}
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=[row]), \
             patch('pilot_oracle.amazon_results', return_value=[]), \
             patch('pilot_oracle.retailer_site_results', return_value=[]), \
             patch('pilot_oracle.fetch_product_details', return_value={'_detail_status': 'http_403'}):
            result = pilot_oracle.search_price_offers('Xtra', 'fr', None, 'fr')
        self.assertEqual(result['offers'], [])
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'missing_or_invalid_pack_price')
        self.assertEqual(result['diagnostics']['candidates'][0]['detail_status'], 'http_403')


class ProviderFailureTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)

    def test_upstream_http_status_and_timeouts_are_classified_without_secrets(self):
        for status, expected in ((429, 'rate_limited'), (401, 'authentication_or_access_denied'),
                                 (403, 'authentication_or_access_denied'), (503, 'upstream_http_error')):
            response = requests.Response()
            response.status_code = status
            cause = requests.HTTPError('URL contains API_KEY_SECRET', response=response)
            error = provider_failure(cause, 'Unavailable')
            self.assertEqual(error.provider_error, expected)
            self.assertEqual(error.provider_status, status)
            self.assertNotIn('API_KEY_SECRET', str(vars(error)))
        self.assertEqual(provider_failure(requests.Timeout('secret'), 'Unavailable').provider_error, 'timeout')
        self.assertEqual(provider_failure(requests.ConnectionError('secret'), 'Unavailable').provider_error, 'network_error')

    def test_provider_json_errors_keep_safe_categories_only(self):
        for message, expected in (('Your account has run out of searches', 'quota_exhausted'),
                                  ('Too many concurrent requests', 'rate_limited'),
                                  ('Invalid API key API_KEY_SECRET', 'authentication')):
            with self.assertRaises(ValueError) as caught:
                provider_results({'error': message}, 'organic_results')
            error = provider_failure(caught.exception, 'Unavailable')
            self.assertEqual(error.provider_error, expected)
            self.assertNotIn('API_KEY_SECRET', str(vars(error)))

    def test_all_three_provider_wrappers_keep_timeout_classification(self):
        calls = [lambda: pilot_oracle.shopping_results('Xtra lessive liquide', 'France', 'fr', 'fr', 'key'),
                 lambda: pilot_amazon.amazon_results('Xtra', 'fr', 'France', 'fr', 'key'),
                 lambda: retailer_site_results('Xtra lessive liquide site:monoprix.fr', 'Monoprix',
                                               ('monoprix.fr',), 'France', 'fr', 'fr', 'key')]
        for call in calls:
            with self.subTest(call=call), patch('requests.get', side_effect=requests.Timeout('API_KEY_SECRET')):
                with self.assertRaises(Exception) as caught:
                    call()
                self.assertEqual(caught.exception.provider_error, 'timeout')
                self.assertNotIn('API_KEY_SECRET', str(vars(caught.exception)))

    def test_failed_major_retailers_record_precise_error_in_saved_result_trace(self):
        response = requests.Response()
        response.status_code = 429
        def sites(query, retailer, *args, **kwargs):
            if retailer == 'Monoprix':
                raise provider_failure(requests.HTTPError('secret', response=response), 'Unavailable')
            if retailer == 'E.Leclerc':
                raise provider_failure(requests.Timeout('secret'), 'Unavailable')
            return []
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=[]), \
             patch('pilot_oracle.amazon_results', return_value=[]), \
             patch('pilot_oracle.retailer_site_results', side_effect=sites):
            result = pilot_oracle.search_price_offers('Xtra', 'fr', None, 'fr')
        queries = {q['source']: q for q in result['diagnostics']['queries']}
        self.assertEqual(queries['Monoprix']['error'], 'rate_limited')
        self.assertEqual(queries['Monoprix']['upstream_status'], 429)
        self.assertEqual(queries['E.Leclerc']['error'], 'timeout')
        self.assertNotIn('secret', str(result['diagnostics']))


if __name__ == '__main__':
    unittest.main()
