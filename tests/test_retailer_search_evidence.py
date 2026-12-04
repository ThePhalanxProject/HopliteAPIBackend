"""Official-domain discovery, product evidence and explainable filtering."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import requests
from fastapi import HTTPException
import pilot_oracle
from pilot_product_evidence import (SEARCH_TIMEOUT, exact_price, fetch_product_details,
                                    official_url, parse_product_html, retailer_site_results, wash_evidence)
from test_retailer_diversity import offer


def product_html(**overrides):
    product = {'@type': 'Product', 'url': 'https://www.carrefour.fr/p/dash',
               'name': 'Lessive liquide concentrée DASH', 'brand': {'name': 'Dash'},
               'additionalProperty': [{'name': 'Nombre de lavages', 'value': 44}],
               'offers': {'@type': 'Offer', 'price': '12.99', 'priceCurrency': 'EUR'}}
    product.update(overrides)
    return '<script type="application/ld+json">' + json.dumps(product) + '</script>'


class ProductEvidenceTests(unittest.TestCase):
    def test_exact_price_excludes_ranges_units_and_missing_currency(self):
        self.assertEqual(exact_price('12,99 €')['extracted_price'], 12.99)
        self.assertEqual(exact_price('12.99', 'EUR')['price'], 'EUR 12.99')
        self.assertEqual(exact_price('AED 25.90')['price'], 'AED 25.90')
        for value in ('from €12', '€12–€15', '4.12 €/L', '0', '-1', True, 'NaN'):
            self.assertIsNone(exact_price(value, 'EUR'), value)
        self.assertIsNone(exact_price('12.99'))

    def test_wash_count_accepts_x_prefix_and_product_property_labels(self):
        self.assertEqual(wash_evidence({'title': 'Dash x44 Lavages'}), ({44}, 'title'))
        self.assertEqual(wash_evidence({'title': 'Dash 1.98 L', '_product_details': 'Nombre de lavages: 44'}),
                         ({44}, 'product_details'))
        self.assertEqual(wash_evidence({'title': 'Dash 44 washes', 'snippet': '70 washes'} )[0], {44, 70})
        self.assertEqual(wash_evidence({'title': 'Dash 1.5 L'})[0], set())

    def test_product_schema_extracts_exact_price_and_number_of_washes(self):
        result = parse_product_html(product_html(), 'https://www.carrefour.fr/p/dash')
        self.assertEqual(result['price'], 'EUR 12.99')
        self.assertEqual(result['_product_brand'], 'Dash')
        self.assertEqual(wash_evidence(result)[0], {44})

    def test_percent_encoded_canonical_product_path_is_the_same_product(self):
        html = product_html(url='https://courses.monoprix.fr/products/détergent')
        result = parse_product_html(html, 'https://courses.monoprix.fr/products/d%C3%A9tergent')
        self.assertEqual(result['price'], 'EUR 12.99')

    def test_product_page_labels_are_used_without_scooping_related_wash_counts(self):
        html = product_html(additionalProperty=[]) + '<div>Nombre de lavages</div><div>44</div><aside>Related Ariel 70 washes</aside>'
        result = parse_product_html(html, 'https://www.carrefour.fr/p/dash')
        self.assertEqual(wash_evidence(result)[0], {44})

    def test_recommendation_product_does_not_replace_main_product(self):
        other = {'@type': 'Product', 'url': 'https://www.carrefour.fr/p/other', 'name': 'Ariel 70 washes',
                 'offers': {'price': '1.00', 'priceCurrency': 'EUR'}}
        html = product_html() + '<script type="application/ld+json">' + json.dumps(other) + '</script>'
        result = parse_product_html(html, 'https://www.carrefour.fr/p/dash')
        self.assertEqual(result['price'], 'EUR 12.99')
        self.assertEqual(wash_evidence(result)[0], {44})
        result = parse_product_html('<script type="application/ld+json">' + json.dumps(other) + '</script>',
                                    'https://www.carrefour.fr/p/dash')
        self.assertNotIn('price', result)

    def test_price_ranges_and_out_of_stock_are_not_manufactured_as_pack_prices(self):
        result = parse_product_html(product_html(offers={'@type': 'AggregateOffer', 'lowPrice': '9',
                                                        'highPrice': '12', 'priceCurrency': 'EUR'}),
                                    'https://www.carrefour.fr/p/dash')
        self.assertNotIn('price', result)
        result = parse_product_html(product_html(offers={'@type': 'Offer', 'price': '12.99', 'priceCurrency': 'EUR',
                                                        'availability': 'https://schema.org/OutOfStock'}),
                                    'https://www.carrefour.fr/p/dash')
        self.assertTrue(result['_out_of_stock'])

    def test_no_fetch_to_untrusted_domain_or_redirect_destination(self):
        with patch('pilot_product_evidence.requests.get') as get:
            result = fetch_product_details('https://carrefour.fr.evil.test/p/1', ('carrefour.fr',))
            get.assert_not_called()
        self.assertEqual(result['_detail_status'], 'redirect_outside_official_domain')
        response = Mock(status_code=302, headers={'Location': 'http://169.254.169.254/metadata'})
        with patch('pilot_product_evidence.requests.get', return_value=response) as get:
            result = fetch_product_details('https://www.carrefour.fr/p/dash', ('carrefour.fr',))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result['_detail_status'], 'redirect_outside_official_domain')

    def test_http_failure_and_timeout_are_reported_without_raw_request_errors(self):
        with patch('pilot_product_evidence.requests.get', return_value=Mock(status_code=403)):
            self.assertEqual(fetch_product_details('https://carrefour.fr/p/dash', ('carrefour.fr',))['_detail_status'], 'http_403')
        with patch('pilot_product_evidence.requests.get', side_effect=requests.Timeout('secret_url')):
            self.assertEqual(fetch_product_details('https://carrefour.fr/p/dash', ('carrefour.fr',)), {'_detail_status': 'timeout'})

    def test_indexed_unit_price_is_not_treated_as_a_pack_price(self):
        response = Mock()
        response.json.return_value = {'organic_results': [{
            'title': 'Dash x44 Lavages', 'link': 'https://courses.monoprix.fr/products/dash',
            'rich_snippet': {'bottom': {'extensions': ['6,56 € / litre'],
                'detected_extensions': {'price': '6.56', 'currency': 'EUR'}}}}]}
        with patch('pilot_product_evidence.requests.get', return_value=response):
            rows = retailer_site_results('Dash lessive liquide site:monoprix.fr', 'Monoprix', ('monoprix.fr',),
                                         'France', 'fr', 'fr', 'key')
        self.assertNotIn('price', rows[0])

    def test_site_search_enforces_domain_and_retains_product_specific_rich_price(self):
        rows = [{'title': 'Dash x44 Lavages', 'link': 'https://courses.monoprix.fr/products/dash',
                 'rich_snippet': {'bottom': {'detected_extensions': {'price': '12.99', 'currency': 'EUR'}}}},
                {'title': 'Dash x44 Lavages', 'link': 'https://amazon.fr/dp/other'},
                {'title': 'Dash x44 Lavages', 'link': 'https://monoprix.fr.evil.test/products/dash'}]
        response = Mock()
        response.json.return_value = {'organic_results': rows}
        trace = {}
        with patch('pilot_product_evidence.requests.get', return_value=response) as get:
            result = retailer_site_results('Dash lessive liquide site:monoprix.fr', 'Monoprix', ('monoprix.fr',),
                                            'France', 'fr', 'fr', 'key', diagnostics=trace)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['source'], 'Monoprix')
        self.assertEqual(result[0]['price'], 'EUR 12.99')
        self.assertEqual(trace['raw_count'], 3)
        self.assertEqual(len(trace['discarded_links']), 2)
        self.assertEqual(get.call_args.kwargs['timeout'], SEARCH_TIMEOUT)
        self.assertEqual(get.call_args.kwargs['params']['engine'], 'google')


class SearchCorrectionsTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)
        self.sites = patch('pilot_oracle.retailer_site_results', return_value=[])
        self.sites.start()
        self.addCleanup(self.sites.stop)

    def search(self, rows):
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=rows), \
             patch('pilot_oracle.amazon_results', return_value=[]):
            return pilot_oracle.search_price_offers('Dash', 'fr', 'ignored city', 'fr', postal_code='80000')

    def test_monoprix_is_a_major_retailer_with_official_domain(self):
        self.assertIn('Monoprix', pilot_oracle.RETAIL_CHAINS['fr'])
        self.assertTrue(pilot_oracle.major_retailer('Monoprix.fr', 'fr'))
        self.assertEqual(pilot_oracle.retailer_domains('Monoprix', 'fr'), ('monoprix.fr',))

    def test_leclerc_drive_and_national_site_are_the_same_major_outlet(self):
        self.assertEqual(pilot_oracle.retailer_domains('E.Leclerc', 'fr'), ('e.leclerc', 'leclercdrive.fr'))
        self.assertTrue(pilot_oracle.major_retailer('LeclercDrive', 'fr'))
        self.assertEqual(pilot_oracle.offer_outlet_key({'retailer': 'LeclercDrive'}, 'fr'),
                         pilot_oracle.offer_outlet_key({'retailer': 'E.Leclerc'}, 'fr'))

    def test_brand_can_follow_descriptive_words_but_not_be_substring_or_alternative(self):
        self.assertTrue(pilot_oracle.matches_brand({}, 'Lessive liquide concentrée DASH 44 lavages', ['dash']))
        self.assertFalse(pilot_oracle.matches_brand({}, 'Dashcam 44 washes', ['dash']))
        self.assertFalse(pilot_oracle.matches_brand({}, 'Alternative compatible Dash 44 washes', ['dash']))
        self.assertFalse(pilot_oracle.matches_brand({'brand': 'Ariel'}, 'Dash 44 washes', ['dash']))

    def test_missing_title_count_is_verified_against_product_page_and_shared_by_duplicate(self):
        row = {**offer('Carrefour', 10, 'dash', domain='carrefour.fr'), 'title': 'Lessive concentrée DASH 1.98 L'}
        detail = parse_product_html(product_html(), 'https://www.carrefour.fr/p/dash')
        with patch('pilot_oracle.fetch_product_details', return_value=detail) as fetch:
            result = self.search([row, row])
        fetch.assert_called_once()
        self.assertEqual(len(result['offers']), 1)
        self.assertEqual(result['offers'][0]['wash_count'], 44)
        self.assertEqual(result['offers'][0]['wash_count_source'], 'product_details')
        self.assertAlmostEqual(result['offers'][0]['price_per_wash'], 12.99 / 44, places=4)
        self.assertIn('duplicate', [c['reason'] for c in result['diagnostics']['candidates']])

    def test_fetched_business_only_and_multipack_evidence_still_blocks_offer(self):
        row = {**offer('Carrefour', 10, 'dash', domain='carrefour.fr'), 'title': 'Dash liquid 1.98 L'}
        for extra, expected in (({'_product_details': '44 washes professionals only'}, 'business_only'),
                                ({'_product_details': '44 washes', '_product_title': 'Dash pack of 2 44 washes'}, 'multipack')):
            detail = {'_detail_status': 'verified_product', '_product_brand': 'Dash', **extra}
            with self.subTest(expected=expected), patch('pilot_oracle.fetch_product_details', return_value=detail):
                result = self.search([row])
                self.assertEqual(result['offers'], [])
                self.assertEqual(result['diagnostics']['candidates'][0]['reason'], expected)

    def test_explicit_count_in_search_details_avoids_unnecessary_page_fetch(self):
        row = {**offer('Carrefour', 10, 'dash', domain='carrefour.fr'),
               'title': 'Lessive concentrée DASH 1.98 L', 'snippet': 'Nombre de lavages : 44'}
        with patch('pilot_oracle.fetch_product_details') as fetch:
            result = self.search([row])
        fetch.assert_not_called()
        self.assertEqual(result['offers'][0]['wash_count_source'], 'search_details')

    def test_missing_and_conflicting_counts_have_distinct_rejection_reasons(self):
        rows = [{**offer('Local Shop', 10, 'missing'), 'title': 'Dash liquid 1.5 L'},
                {**offer('Local Shop', 10, 'ambiguous'), 'title': 'Dash 44 washes', 'snippet': '70 washes'}]
        result = self.search(rows)
        self.assertEqual(result['offers'], [])
        self.assertEqual({c['reason'] for c in result['diagnostics']['candidates']},
                         {'missing_wash_count', 'ambiguous_wash_count'})

    def test_blocked_page_and_wrong_product_brand_are_traced(self):
        row = {**offer('Carrefour', 10, 'dash', domain='carrefour.fr'), 'title': 'Dash liquid 1.5 L'}
        with patch('pilot_oracle.fetch_product_details', return_value={'_detail_status': 'http_403'}):
            result = self.search([row])
        self.assertEqual(result['diagnostics']['candidates'][0]['detail_status'], 'http_403')
        with patch('pilot_oracle.fetch_product_details', return_value={'_detail_status': 'verified_product',
                  '_product_brand': 'Ariel', '_product_title': 'Ariel 44 washes', '_product_details': '44 washes'}):
            result = self.search([row])
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'product_brand_mismatch')

    def test_other_filters_and_outlet_cap_have_specific_trace_reasons(self):
        rows = [offer('Carrefour', 5 + i, i) for i in range(3)]
        rows += [{**offer('Local Shop', 5, 'brand'), 'title': 'Ariel 50 washes'},
                 {**offer('Local Shop', 5, 'b2b'), 'price': 'EUR 5 ex VAT'},
                 {**offer('Local Shop', 5, 'country'), 'delivery': ['Delivery to Germany']},
                 {**offer('Local Shop', 5, 'multi'), 'title': 'Dash multipack 50 washes'},
                 {**offer('Local Shop', 5, 'currency'), 'price': 'USD 5'}]
        result = self.search(rows)
        reasons = {c['reason'] for c in result['diagnostics']['candidates']}
        self.assertTrue({'outlet_limit', 'brand_mismatch', 'business_only', 'country_conflict', 'multipack', 'comparison_currency'} <= reasons)
        self.assertEqual(sum(o['retailer'] == 'Carrefour' for o in result['offers']), 2)

    def test_final_url_failure_is_not_mistaken_for_successful_selection(self):
        result = self.search([offer('Local Shop', 10, 'valid')])
        with patch('pilot_oracle.resolve_outlet_sites', return_value=[]):
            result = pilot_oracle.summarize_price_offers(result, 'fr', 'fr')
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'official_outlet_url_unresolved')


if __name__ == '__main__':
    unittest.main()
