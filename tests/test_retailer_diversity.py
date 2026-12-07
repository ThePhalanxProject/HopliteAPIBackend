"""Retailer caps are enforced in the search results before Oracle summaries."""
from collections import Counter
import os
import unittest
from unittest.mock import patch

import pilot_oracle


def offer(outlet, price, key, *, domain=None):
    domain = domain or outlet.lower().replace(' ', '') + '.test'
    return {'source': outlet, 'title': 'Dash Liquid 50 washes',
            'price': f'EUR {price}', 'extracted_price': price,
            'link': f'https://www.{domain}/products/{key}'}


class RetailerDiversityTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)
        sites = patch('pilot_oracle.retailer_site_results', return_value=[])
        sites.start()
        self.addCleanup(sites.stop)

    def search(self, general, amazon=()):
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'test-key'}), \
             patch('pilot_oracle.shopping_results', return_value=general), \
             patch('pilot_oracle.amazon_results', return_value=list(amazon)):
            return pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')['offers']

    def test_many_amazon_results_leave_room_for_other_chains(self):
        amazon = [offer('Amazon.fr', i + 1, i, domain='amazon.fr') for i in range(8)]
        chains = [offer(name, 20 + i, i) for i, name in
                  enumerate(('Carrefour', 'Auchan', 'Intermarché', 'Lidl'))]
        result = self.search(chains, amazon)
        self.assertEqual(len(result), 5)
        counts = Counter(o['retailer'] for o in result)
        self.assertEqual(counts['Amazon.fr'], 1)
        self.assertEqual(set(counts), {'Amazon.fr', 'Carrefour', 'Auchan', 'Intermarché', 'Lidl'})
        self.assertEqual(next(o for o in result if o['retailer'] == 'Amazon.fr')['listed_price'], 'EUR 1')

    def test_two_per_outlet_then_continue_to_other_retailers(self):
        rows = [offer('Carrefour', i + 1, i) for i in range(6)]
        rows += [offer('Auchan', 10, 'a'), offer('Lidl', 11, 'l')]
        result = self.search(rows)
        self.assertEqual(Counter(o['retailer'] for o in result),
                         {'Carrefour': 2, 'Auchan': 1, 'Lidl': 1})
        self.assertEqual([o['listed_price'] for o in result if o['retailer'] == 'Carrefour'], ['EUR 1', 'EUR 2'])

    def test_all_eligible_serpapi_outlets_are_kept_beyond_five_extra_offers(self):
        rows = [offer('Local Shop '+str(i), i+1, i) for i in range(10)]
        result = self.search(rows)
        self.assertEqual(len(result), 10)
        self.assertEqual({o['retailer'] for o in result}, {r['source'] for r in rows})
        self.assertEqual([o['price_per_wash'] for o in result], sorted(o['price_per_wash'] for o in result))

    def test_only_one_amazon_when_it_is_the_only_eligible_outlet(self):
        rows = [offer(name, i + 1, i, domain='amazon.fr') for i, name in
                enumerate(('Amazon', 'Amazon.fr', 'Amazon Marketplace', 'Amazon.fr - Seller'))]
        self.assertEqual(len(self.search(rows)), 1)

    def test_official_outlet_aliases_share_the_two_offer_limit(self):
        rows = [offer(name, i + 1, i, domain='carrefour.fr') for i, name in
                enumerate(('Carrefour', 'CARREFOUR', 'Carrefour.fr', 'Carrefour Drive'))]
        result = self.search(rows)
        self.assertEqual(len(result), 2)
        self.assertEqual([o['listed_price'] for o in result], ['EUR 1', 'EUR 2'])

    def test_amazon_remains_guaranteed_when_more_expensive_than_five_chains(self):
        rows = [offer(name, i + 1, i) for i, name in
                enumerate(('Carrefour', 'E.Leclerc', 'Intermarché', 'Auchan', 'Super U', 'Lidl'))]
        result = self.search(rows, [offer('Amazon.fr', 30, 'amazon', domain='amazon.fr')])
        self.assertEqual(len(result), 7)
        self.assertEqual(sum(o['retailer'] == 'Amazon.fr' for o in result), 1)
        self.assertEqual([o['retailer'] for o in result[:4]],
                         ['Carrefour', 'E.Leclerc', 'Intermarché', 'Auchan'])

    def test_unknown_outlet_case_and_punctuation_variants_share_limit(self):
        rows = [offer(name, i + 1, i, domain='google.com') for i, name in
                enumerate(('Local Shop', 'LOCAL SHOP', 'Local-Shop'))]
        self.assertEqual(len(self.search(rows)), 2)

    def test_ineligible_amazon_offer_is_not_guaranteed(self):
        invalid = offer('Amazon.fr', 1, 'amazon', domain='amazon.fr')
        invalid['title'] = 'Persil Liquid 50 washes'
        result = self.search([offer('Carrefour', 10, 'carrefour')], [invalid])
        self.assertEqual([o['retailer'] for o in result], ['Carrefour'])


if __name__ == '__main__':
    unittest.main()

