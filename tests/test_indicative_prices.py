"""Observed prices can be useful without pretending they were independently confirmed."""
import copy
import unittest
from unittest.mock import patch

import test_pilot_surveys
from pilot_oracle import search_price_offers, summarize_price_offers, shopping_message_with_urls
from pilot_price_listings import summary_listings, complete_listing_message, collect_serpapi_listings
from pilot_price_progress import final_price_result
from pilot_kimi_scope import merge_price_results, result_provider
from test_kimi_search import offer, discovery
from test_serpapi_summary_listings import raw_search


def indicative_offer(**changes):
    value = {'product_title': 'Lessive Liquide Total + X-TRA 1,25 L', 'retailer': 'Carrefour',
             'product_url': 'https://www.carrefour.fr/p/lessive-liquide-total-x-tra-3178041334914',
             'pack_price': 10.09, 'currency': 'EUR', 'wash_count': None,
             'source_text': 'X-TRA Total + 1,25 L : 10,09 €. Page blocked; snippet may reflect another variant.',
             'variant_match': 'uncertain'}
    value.update(changes)
    return value


def search(items=None):
    with patch('pilot_kimi_search.call_kimi_search_agent', return_value=discovery(items if items is not None else [indicative_offer()])):
        return search_price_offers('Xtra', 'en', None, 'fr', provider='kimi')


class IndicativePriceTests(unittest.TestCase):
    def test_reported_carrefour_snippet_is_kept_with_no_invented_price_per_wash(self):
        data = search()
        self.assertEqual(data['offers'], [])
        self.assertEqual(len(data['kimi_listings']), 1)
        listing = data['kimi_listings'][0]
        self.assertEqual(listing['listed_price'], 'EUR 10.09')
        self.assertEqual(listing['price_status'], 'indicative')
        self.assertEqual(listing['variant_match'], 'uncertain')
        self.assertIsNone(listing['price_per_wash'])
        self.assertFalse(listing['comparison_available'])
        self.assertEqual(data['diagnostics']['queries'][0]['listing_count'], 1)
        self.assertEqual(data['diagnostics']['queries'][0]['comparison_count'], 0)
        self.assertEqual(result_provider(data), 'kimi')

    def test_uncertain_variant_does_not_use_even_an_explicit_wash_count(self):
        data = search([indicative_offer(wash_count=63, source_text='XTRA liquide 63 lavages : 10,09 €; variant uncertain.')])
        self.assertEqual(data['offers'], [])
        self.assertEqual(data['kimi_listings'][0]['wash_count'], 63)
        self.assertIsNone(data['kimi_listings'][0]['price_per_wash'])

    def test_variant_caveat_in_excerpt_blocks_per_wash_math_even_without_structured_flag(self):
        value = indicative_offer(wash_count=63, source_text='XTRA liquide 63 washes, 10.09 EUR; price may reflect another variant.')
        del value['variant_match']
        data = search([value])
        self.assertEqual(data['offers'], [])
        self.assertEqual(data['kimi_listings'][0]['variant_match'], 'uncertain')
        self.assertIsNone(data['kimi_listings'][0]['price_per_wash'])

    def test_observed_same_pack_price_and_count_allow_labelled_indicative_comparison(self):
        data = search([offer()])
        self.assertEqual(data['offers'][0]['price_per_wash'], 0.1586)
        self.assertEqual(data['offers'][0]['price_status'], 'indicative')
        text, _ = shopping_message_with_urls(summary_listings(data), None, 'en')
        self.assertIn('EUR **9.99** (indicative)', text)
        self.assertIn('€**0.1586** (indicative)', text)

    def test_english_and_french_final_messages_keep_indicative_pack_prices(self):
        data = search()
        for language, label, missing in [('en', 'indicative', 'unavailable'), ('fr', 'indicatif', 'indisponible')]:
            with patch('pilot_oracle.oracle_copy', return_value=(None, 'fallback')):
                final = summarize_price_offers(data, language, 'fr')
            self.assertIn('EUR **10.09** ('+label+')', final['message'])
            self.assertIn(missing, final['message'])
            self.assertIn('https://www.carrefour.fr/', final['message'])
            self.assertNotIn('None', final['message'])
            self.assertNotIn('snippet may reflect', final['message'])

    def test_deadline_and_cached_messages_keep_the_indicative_listing_without_agent_calls(self):
        data = search()
        with patch('agent.requests.post') as agent:
            status, final = final_price_result(data, 'en', 'deadline_150_seconds')
            cached = complete_listing_message({**data, 'listing_policy_version': 3, 'message': 'old'}, 'en')
        agent.assert_not_called()
        self.assertEqual(status, 'complete')
        self.assertIn('10.09** (indicative)', final['message'])
        self.assertIn('10.09** (indicative)', cached['message'])

    def test_indicative_kimi_price_can_fill_an_unpriced_serpapi_listing(self):
        provisional = raw_search()
        discovered = search([indicative_offer(product_url='https://www.auchan.fr/p/xtra', retailer='Auchan')])
        combined = merge_price_results(provisional, discovered, 'fr')
        listing = next(o for o in summary_listings(combined) if o['retailer'] == 'Auchan')
        self.assertEqual(listing['listed_price'], 'EUR 10.09')
        self.assertEqual(listing['search_provider'], 'kimi')
        self.assertEqual(result_provider(combined), 'kimi+serpapi')

    def test_product_page_prices_are_distinguished_from_search_snippet_prices(self):
        row = {'source': 'Carrefour', 'title': 'XTRA liquide 63 lavages', 'price': 'EUR 9.99',
               'link': 'https://www.carrefour.fr/p/xtra', '_price_source': 'official_product_details'}
        listing = collect_serpapi_listings([row], 'Xtra', 'fr')[0]
        self.assertEqual(listing['price_status'], 'retailer_page')
        text, _ = shopping_message_with_urls([listing], None, 'en')
        self.assertNotIn('(indicative)', text)
        row['_price_source'] = 'official_indexed_product'
        snippet = collect_serpapi_listings([row], 'Xtra', 'fr')[0]
        self.assertEqual(snippet['price_status'], 'indicative')

    def test_no_price_is_fabricated_when_the_quote_has_no_matching_money(self):
        data = search([indicative_offer(source_text='XTRA detergent, no price shown')])
        self.assertEqual(data['offers'], [])
        self.assertEqual(data['kimi_listings'], [])


if __name__ == '__main__':
    unittest.main()
