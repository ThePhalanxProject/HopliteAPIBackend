"""Target local chains and cover each eligible outlet before adding extras."""
from collections import Counter
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import pilot_oracle
from test_retailer_diversity import offer


class MajorRetailerCoverageTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)
        sites = patch('pilot_oracle.retailer_site_results', return_value=[])
        sites.start()
        self.addCleanup(sites.stop)

    def test_country_selects_target_queries_with_app_brand_language_and_location(self):
        for country, city in (('fr', 'Amiens'), ('us', 'Boston'), ('ae', 'Dubai'), ('sa', 'Riyadh')):
            for language, words in (('en', 'liquid detergent'), ('fr', 'lessive liquide')):
                with self.subTest(country=country, language=language):
                    with patch('pilot_oracle.shopping_results', return_value=[]) as shopping, \
                         patch('pilot_oracle.retailer_site_results', return_value=[]) as sites, \
                         patch('pilot_oracle.amazon_results', return_value=[]) as amazon:
                        pilot_oracle.combined_shopping_results(
                            'Dash', language, city, country, 'key', refresh=True, postal_code='12345')
                    configured = pilot_oracle.RETAIL_CHAINS[country]
                    site_chains = [chain for chain in configured if pilot_oracle.retailer_domains(chain, country)]
                    expected = {f'Dash {words}'} | {
                        f'Dash {words} "{chain}"' for chain in configured if chain not in site_chains}
                    self.assertEqual({call.args[0] for call in shopping.call_args_list}, expected)
                    self.assertEqual(sites.call_count, len(site_chains))
                    for call in sites.call_args_list:
                        self.assertIn('site:', call.args[0])
                        self.assertEqual(call.args[3:6], (pilot_oracle.country_location(country), country, language))
                    for call in shopping.call_args_list:
                        self.assertEqual(call.args[1:], (pilot_oracle.country_location(country), country, language, 'key'))
                        self.assertTrue(call.kwargs['refresh'])
                    amazon.assert_called_once_with('Dash', language, pilot_oracle.country_location(country), country, 'key', refresh=True)

    def test_targeted_source_can_succeed_when_general_and_amazon_fail(self):
        def shopping(query, *args, **kwargs):
            if 'site:carrefour.fr' in query:
                return [offer('Carrefour', 10, 'carrefour')]
            raise HTTPException(502, 'unavailable')
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', side_effect=shopping), \
             patch('pilot_oracle.retailer_site_results', side_effect=shopping), \
             patch('pilot_oracle.amazon_results', side_effect=HTTPException(502, 'unavailable')):
            result = pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')
        self.assertEqual([o['retailer'] for o in result['offers']], ['Carrefour'])

    def test_all_sources_failing_still_returns_provider_error(self):
        with patch('pilot_oracle.shopping_results', side_effect=HTTPException(502, 'unavailable')), \
             patch('pilot_oracle.retailer_site_results', side_effect=HTTPException(502, 'unavailable')), \
             patch('pilot_oracle.amazon_results', side_effect=HTTPException(502, 'unavailable')):
            with self.assertRaises(HTTPException):
                pilot_oracle.combined_shopping_results('Dash', 'fr', 'Amiens', 'fr', 'key')

    def test_every_major_chain_and_amazon_remain_selected_without_a_global_extra_cutoff(self):
        chains = pilot_oracle.RETAIL_CHAINS['fr']
        rows = [offer(chain, (i + 1) * 10 + j, f'{i}-{j}')
                for i, chain in enumerate(chains) for j in range(3)]
        rows += [offer('Local Shop', 1, 'local')]
        amazon = [offer('Amazon.fr', 100 + i, i, domain='amazon.fr') for i in range(4)]
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=rows), \
             patch('pilot_oracle.amazon_results', return_value=amazon):
            result = pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')['offers']
        self.assertEqual(len(result), 2 * len(chains) + 2)
        self.assertTrue(set(chains) | {'Amazon.fr'} <= {o['retailer'] for o in result})
        self.assertEqual([o['price_per_wash'] for o in result], sorted(o['price_per_wash'] for o in result))
        counts = Counter(o['retailer'] for o in result)
        self.assertEqual(counts['Amazon.fr'], 1)
        self.assertTrue(all(count <= 2 for count in counts.values()))
        self.assertEqual([o['listed_price'] for o in result if o['retailer'] == 'Carrefour'],
                         ['EUR 20', 'EUR 21'])

    def test_target_query_never_relabels_actual_seller_or_invents_missing_chains(self):
        row = offer('Amazon.fr', 10, 'amazon', domain='amazon.fr')
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=[row]), \
             patch('pilot_oracle.amazon_results', return_value=[]):
            result = pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')['offers']
        self.assertEqual([o['retailer'] for o in result], ['Amazon.fr'])

    def test_targeted_offers_still_pass_brand_wash_count_and_location_filters(self):
        rows = [offer('Carrefour', 10, 'good')]
        rows += [{**offer('Auchan', 10, 'wrong-brand'), 'title': 'Ariel Liquid 50 washes'},
                 {**offer('Lidl', 10, 'no-washes'), 'title': 'Dash Liquid 1.5 L'},
                 {**offer('Super U', 10, 'wrong-city'), 'delivery': ['Delivery to Germany']},
                 {**offer('E.Leclerc', 10, 'b2b'), 'price': 'EUR 10 ex VAT'}]
        def shopping(query, *args, **kwargs):
            return rows if 'site:carrefour.fr' in query else []
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', side_effect=shopping), \
             patch('pilot_oracle.retailer_site_results', side_effect=shopping), \
             patch('pilot_oracle.amazon_results', return_value=[]):
            result = pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')['offers']
        self.assertEqual([o['retailer'] for o in result], ['Carrefour'])

    def test_official_aliases_receive_chain_priority(self):
        for alias in ('Leclerc', 'E.Leclerc', 'Courses U', 'Super U'):
            self.assertTrue(pilot_oracle.major_retailer(alias, 'fr'), alias)

    def test_chain_cap_groups_google_and_direct_links_consistently(self):
        rows = [offer('Walmart', i + 1, i, domain='walmart.com' if i % 2 else 'google.com')
                for i in range(4)]
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=rows), \
             patch('pilot_oracle.amazon_results', return_value=[]):
            result = pilot_oracle.search_price_offers('Dash', 'en', 'Boston', 'us')['offers']
        self.assertEqual(len(result), 2)
        self.assertEqual([o['listed_price'] for o in result], ['EUR 1', 'EUR 2'])

    def test_unconfigured_country_keeps_general_and_amazon_searches(self):
        with patch('pilot_oracle.shopping_results', return_value=[]) as shopping, \
             patch('pilot_oracle.amazon_results', return_value=[]) as amazon:
            self.assertEqual(pilot_oracle.combined_shopping_results('Dash', 'en', 'Unknown', 'zz', 'key'), [])
        shopping.assert_called_once_with('Dash liquid detergent', 'ZZ', 'zz', 'en', 'key', refresh=False)
        amazon.assert_called_once()


if __name__ == '__main__':
    unittest.main()

