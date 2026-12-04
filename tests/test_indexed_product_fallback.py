"""Recover exact-product evidence while rejecting unit prices and mismatched packs."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import requests
import pilot_oracle
from pilot_product_evidence import (indexed_row_evidence, lookup_indexed_product,
                                    retailer_site_results, same_product, text_prices)

TARGET = 'https://www.carrefour.fr/p/lessive-liquide-total-4en1-x-tra-3178041363488'
OTHER_PACK = 'https://www.carrefour.fr/p/lessive-liquide-total-4en1-x-tra-3178041364485'
TITLE = 'Lessive liquide Total 4en1 X-TRA'


def result_row(snippet, link=TARGET, title=TITLE, **extra):
    return {'title': title, 'link': link, 'snippet': snippet, **extra}


def response_with(rows):
    response = Mock()
    response.json.return_value = {'organic_results': rows}
    return response


class IndexedPriceParsingTests(unittest.TestCase):
    def test_pack_and_unit_price_can_coexist_without_losing_pack_price(self):
        row = {'rich_snippet': {'bottom': {'extensions': ['9,99 €', '3,52 € / L'],
               'detected_extensions': {'price': '9.99', 'currency': 'EUR'}}}}
        self.assertEqual(indexed_row_evidence(row)['price'], 'EUR 9.99')

    def test_unit_detected_field_does_not_override_explicit_pack_price(self):
        row = {'rich_snippet': {'bottom': {'extensions': ['9,99 €', '3,52 € / L'],
               'detected_extensions': {'price': '3.52', 'currency': 'EUR'}}}}
        self.assertEqual(indexed_row_evidence(row)['price'], 'EUR 9.99')
        self.assertEqual(indexed_row_evidence(row)['_price_source'], 'official_indexed_text')

    def test_unit_only_and_ambiguous_pack_prices_remain_unusable(self):
        row = {'snippet': '3,52 € / litre', 'rich_snippet': {'bottom': {'extensions': ['3,52 € / L'],
               'detected_extensions': {'price': '3.52', 'currency': 'EUR'}}}}
        self.assertNotIn('price', indexed_row_evidence(row))
        self.assertNotIn('price', indexed_row_evidence({'snippet': 'Prix 9,99 € ou 11,99 €'}))

    def test_plain_product_snippet_and_split_decimal_are_read(self):
        self.assertEqual(indexed_row_evidence({'snippet': 'Prix : 9 ,99 €; Nombre de lavages 63. 3,52 € / L'})['price'], 'EUR 9.99')

    def test_detected_price_cannot_bypass_unit_and_conditional_text(self):
        for text in ('3,52 € / litre', 'À partir de 3,52 €', '3,52 € avec la carte',
                     '3,52 € - 9,99 €', '3,52 € offerts dès 80 € d’achats'):
            with self.subTest(text=text):
                row = {'snippet': text, 'rich_snippet': {'bottom': {
                    'detected_extensions': {'price': '3.52', 'currency': 'EUR'}}}}
                self.assertNotIn('price', indexed_row_evidence(row))

    def test_detected_range_is_not_promoted_to_an_exact_price(self):
        row = {'rich_snippet': {'bottom': {'extensions': ['9,99 €'],
               'detected_extensions': {'price_from': 9.99, 'price_to': 12.99, 'currency': 'EUR'}}}}
        self.assertNotIn('price', indexed_row_evidence(row))

    def test_ranges_coupons_thresholds_and_member_prices_are_not_pack_prices(self):
        for text in ('À partir de 9,99 €', '9,99 € - 12,99 €', '20 € offerts dès 80 € d’achats',
                     '9,99 € avec la carte', 'Prix membre Clubcard 9,99 €'):
            self.assertFalse(text_prices(text)[0], text)
        self.assertEqual(list(text_prices('9,99 € au lieu de 12,99 €')[0]), ['EUR 9.99'])

    def test_plain_prices_are_not_taken_from_category_pages(self):
        rows = [result_row('Prix 9,99 € pour 63 lavages', 'https://www.carrefour.fr/r/lessives')]
        with patch('pilot_product_evidence.requests.get', return_value=response_with(rows)):
            parsed = retailer_site_results('Xtra lessive liquide site:carrefour.fr', 'Carrefour', ('carrefour.fr',),
                                           'France', 'fr', 'fr', 'key')
        self.assertNotIn('price', parsed[0])


class ExactProductLookupTests(unittest.TestCase):
    def lookup(self, rows, **options):
        with patch('pilot_product_evidence.requests.get', return_value=response_with(rows)) as get:
            result = lookup_indexed_product(TARGET, ('carrefour.fr',), TITLE, 'fr', 'fr', 'key',
                location='France', need_price=options.get('need_price', True), need_washes=options.get('need_washes', True), refresh=True)
        self.assertEqual(get.call_args.kwargs['params']['location'], 'France')
        self.assertEqual(get.call_args.kwargs['params']['no_cache'], 'true')
        self.assertNotIn('postal_code', get.call_args.kwargs['params'])
        return result

    def test_same_reference_recovers_price_and_count(self):
        result = self.lookup([result_row('Prix 9,99 €. Nombre de lavages : 63. 3,52 € / L')])
        self.assertEqual(result['price'], 'EUR 9.99')
        self.assertEqual(result['_indexed_lookup']['wash_counts'], [63])
        self.assertEqual(result['_indexed_lookup']['product_reference'], '3178041363488')
        self.assertEqual(result['_indexed_lookup']['evidence_urls'], [TARGET])

    def test_wrong_pack_and_wrong_retailer_are_never_combined(self):
        rows = [result_row('Prix 1,99 €. 28 lavages', OTHER_PACK),
                result_row('Prix 2,99 €. 63 lavages', 'https://www.monoprix.fr/p/xtra-3178041363488')]
        result = self.lookup(rows)
        self.assertNotIn('price', result)
        self.assertNotIn('_indexed_details', result)
        self.assertEqual(result['_indexed_lookup']['status'], 'no_matching_product')

    def test_tracking_is_ignored_but_variant_parameters_are_respected(self):
        self.assertTrue(same_product(TARGET + '?utm_source=google', TARGET, ('carrefour.fr',)))
        self.assertFalse(same_product(TARGET + '?variant=2', TARGET + '?variant=1', ('carrefour.fr',)))
        self.assertFalse(same_product(OTHER_PACK, TARGET, ('carrefour.fr',)))

    def test_conflicting_prices_remain_ambiguous(self):
        result = self.lookup([result_row('Prix 9,99 €. 63 lavages'), result_row('Prix 11,99 €. 63 lavages')])
        self.assertNotIn('price', result)
        self.assertEqual(result['_indexed_lookup']['price_status'], 'ambiguous')

    def test_rich_snippet_wash_counts_are_preserved(self):
        row = result_row('Prix 9,99 €', rich_snippet={'bottom': {'extensions': ['Nombre de lavages : 63']}})
        result = self.lookup([row])
        self.assertEqual(result['_indexed_lookup']['wash_counts'], [63])
        self.assertIn('Nombre de lavages : 63', result['_indexed_details'])

    def test_provider_failure_has_safe_diagnostics(self):
        with patch('pilot_product_evidence.requests.get', side_effect=requests.Timeout('API_KEY_SECRET')):
            result = lookup_indexed_product(TARGET, ('carrefour.fr',), TITLE, 'fr', 'fr', 'key',
                location='France', need_price=True, need_washes=True)
        self.assertEqual(result['_indexed_lookup']['error'], 'timeout')
        self.assertNotIn('API_KEY_SECRET', str(result))

    def test_category_page_does_not_trigger_product_lookup(self):
        with patch('pilot_product_evidence.requests.get') as get:
            result = lookup_indexed_product('https://www.carrefour.fr/r/lessives', ('carrefour.fr',), TITLE,
                'fr', 'fr', 'key', location='France', need_price=True, need_washes=True)
        get.assert_not_called()
        self.assertEqual(result['_indexed_lookup']['status'], 'not_product_url')


class IndexedFallbackWorkflowTests(unittest.TestCase):
    def search(self, original, indexed, *, direct=None):
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=[original]), \
             patch('pilot_oracle.retailer_site_results', return_value=[]), \
             patch('pilot_oracle.amazon_results', return_value=[]), \
             patch('pilot_product_evidence.requests.get', return_value=response_with(indexed)) as index_request, \
             patch('pilot_oracle.fetch_product_details', return_value=direct or {'_detail_status': 'http_403'}) as page:
            result = pilot_oracle.search_price_offers('Xtra', 'fr', 'ignored city', 'fr', postal_code='80000')
        return result, index_request, page

    def original(self, **extra):
        return {'title': TITLE, 'source': 'Carrefour', 'link': TARGET, **extra}

    def test_blocked_page_is_not_needed_when_indexed_count_completes_existing_price(self):
        result, index, page = self.search(self.original(price='EUR 9.99', extracted_price=9.99),
                                         [result_row('Nombre de lavages : 63')])
        index.assert_called_once()
        page.assert_not_called()
        self.assertEqual(len(result['offers']), 1)
        self.assertEqual(result['offers'][0]['price_per_wash'], 0.1586)
        self.assertEqual(result['offers'][0]['wash_count_source'], 'indexed_product_lookup')
        self.assertEqual(result['diagnostics']['evidence_lookups'][0]['status'], 'matched')

    def test_indexed_pack_price_completes_existing_wash_count(self):
        result, _, page = self.search(self.original(title=TITLE + ' 63 lavages'),
                                      [result_row('9,99 €; 3,52 € / L')])
        page.assert_not_called()
        self.assertEqual(result['offers'][0]['listed_price'], 'EUR 9.99')
        self.assertEqual(result['offers'][0]['price_source'], 'official_indexed_product')

    def test_existing_price_is_not_replaced_during_count_lookup(self):
        result, _, page = self.search(self.original(price='EUR 9.99', extracted_price=9.99),
                                      [result_row('Prix 11,59 €. Nombre de lavages : 63')])
        page.assert_not_called()
        self.assertEqual(result['offers'][0]['listed_price'], 'EUR 9.99')

    def test_wrong_reference_leaves_missing_count_and_preserves_page_failure(self):
        result, _, page = self.search(self.original(price='EUR 9.99', extracted_price=9.99),
                                      [result_row('Prix 5 €. 28 lavages', OTHER_PACK)])
        page.assert_called_once()
        self.assertEqual(result['offers'], [])
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'missing_wash_count')
        self.assertEqual(result['diagnostics']['candidates'][0]['detail_status'], 'http_403')

    def test_indexed_multipack_business_and_out_of_stock_evidence_still_reject(self):
        cases = [('63 lavages. Prix 9,99 € HT', TITLE, 'business_only'),
                 ('63 lavages. Prix 9,99 €', 'Xtra les 3 bidons 63 lavages', 'multipack'),
                 ('63 lavages. Prix 9,99 €. Produit indisponible', TITLE, 'out_of_stock')]
        for snippet, title, reason in cases:
            with self.subTest(reason=reason):
                result, _, _ = self.search(self.original(), [result_row(snippet, title=title)])
                self.assertEqual(result['offers'], [])
                self.assertEqual(result['diagnostics']['candidates'][0]['reason'], reason)

    def test_conflicting_wash_counts_do_not_get_resolved_by_guessing(self):
        result, _, _ = self.search(self.original(price='EUR 9.99', extracted_price=9.99),
                                   [result_row('Nombre de lavages : 63'), result_row('Nombre de lavages : 28')])
        self.assertEqual(result['offers'], [])
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'ambiguous_wash_count')

    def test_incomplete_indexed_evidence_can_still_use_verified_product_page(self):
        direct = {'_detail_status': 'verified_product', '_product_brand': 'X-TRA', '_product_title': TITLE,
                  '_product_details': 'Nombre de lavages : 63', 'price': 'EUR 9.99', 'extracted_price': 9.99}
        result, _, page = self.search(self.original(), [], direct=direct)
        page.assert_called_once()
        self.assertEqual(result['offers'][0]['price_per_wash'], 0.1586)

    def test_complete_initial_evidence_does_not_add_lookup_cost(self):
        result, index, page = self.search(self.original(title=TITLE + ' 63 lavages', price='EUR 9.99', extracted_price=9.99), [])
        index.assert_not_called()
        page.assert_not_called()
        self.assertEqual(result['offers'][0]['price_per_wash'], 0.1586)


if __name__ == '__main__':
    unittest.main()
