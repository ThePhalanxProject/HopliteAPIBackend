"""Country-only provider scope and filtering, with legacy app fields accepted."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import pilot_amazon
import pilot_oracle
from test_retailer_diversity import offer


class CountryOnlyPriceTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)
        sites = patch('pilot_oracle.retailer_site_results', return_value=[])
        sites.start()
        self.addCleanup(sites.stop)

    def test_request_can_omit_city_and_accept_legacy_postcode(self):
        request = pilot_oracle.PriceSearch(brand='Dash', country='FR')
        self.assertEqual(request.country, 'fr')
        self.assertIsNone(request.city)
        legacy = pilot_oracle.PriceSearch(brand='Dash', country='fr', city='Amiens', postal_code='80000')
        self.assertEqual(legacy.postal_code, '80000')

    def test_shopping_params_use_country_even_when_city_is_supplied(self):
        response = Mock()
        response.json.return_value = {'shopping_results': []}
        with patch('pilot_oracle.requests.get', return_value=response) as get:
            pilot_oracle.shopping_results('Dash lessive liquide', 'Amiens', 'fr', 'fr', 'key')
        params = get.call_args.kwargs['params']
        self.assertEqual(params['gl'], 'fr')
        self.assertEqual(params['location'], 'France')
        self.assertNotIn('Amiens', json.dumps(params))
        self.assertNotIn('postal_code', params)

    def test_amazon_direct_ignores_all_city_and_postcode_inputs(self):
        response = Mock()
        response.json.return_value = {'organic_results': []}
        for country in ('fr', 'us', 'ae', 'sa', 'eg'):
            with self.subTest(country=country), patch('pilot_amazon.requests.get', return_value=response) as get:
                pilot_amazon.amazon_results('Dash', 'en', 'Private City', country, 'key', postal_code='12345')
                params = get.call_args.kwargs['params']
                self.assertEqual(params['shipping_location'], country.upper())
                self.assertNotIn('delivery_city', params)
                self.assertNotIn('delivery_zip', params)
                self.assertNotIn('Private City', json.dumps(params))
                self.assertNotIn('12345', json.dumps(params))

    def test_amazon_fallback_uses_country_name_only(self):
        response = Mock()
        response.json.return_value = {'shopping_results': []}
        with patch('pilot_amazon.requests.get', return_value=response) as get:
            pilot_amazon.amazon_results('Dash', 'en', 'Cape Town', 'za', 'key', postal_code='8001')
        params = get.call_args.kwargs['params']
        self.assertEqual(params['location'], 'South Africa')
        self.assertNotIn('Cape Town', json.dumps(params))
        self.assertNotIn('8001', json.dumps(params))

    def test_destination_filter_allows_other_cities_but_blocks_explicit_foreign_countries(self):
        for destination in ('Bordeaux', '33000 Bordeaux', 'Paris France', 'France', 'FR',
                            'your home', 'your local store', 'Berlin'):
            self.assertFalse(pilot_oracle.conflicts_with_country({'delivery': ['Delivery to ' + destination]}, 'fr'), destination)
        for destination in ('Germany', 'Berlin Germany', 'Allemagne', 'US', 'USA', 'your home in Germany'):
            self.assertTrue(pilot_oracle.conflicts_with_country({'delivery': ['Delivery to ' + destination]}, 'fr'), destination)
        self.assertFalse(pilot_oracle.conflicts_with_country({'source': 'Germany Shop'}, 'fr'))
        self.assertFalse(pilot_oracle.conflicts_with_country({'delivery': ['Free delivery']}, 'fr'))

    def test_search_does_not_call_kimi_until_final_summary_and_ignores_city(self):
        events = []
        row = {**offer('Carrefour', 10, 'carrefour', domain='carrefour.fr'), 'delivery': ['Delivery to Bordeaux']}
        def shopping(*args, **kwargs):
            events.append('search')
            self.assertEqual(args[1], 'France')
            return [row]
        def kimi(payload, **kwargs):
            events.append('kimi')
            self.assertEqual(payload['task'], 'shopping_update')
            self.assertEqual(payload['location'], 'France')
            self.assertNotIn('city', payload)
            self.assertNotIn('postal_code', payload)
            return {'message': '- Dash | Pack | Per use | Carrefour'}
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', side_effect=shopping), \
             patch('pilot_oracle.amazon_results', return_value=[]) as amazon, \
             patch('pilot_oracle.call_hoplite_agent', side_effect=kimi):
            result = pilot_oracle.pilot_prices('Dash', 'fr', 'Amiens', 'fr', postal_code='80000')
        self.assertEqual(events[0], 'search')
        self.assertEqual(events[-1], 'kimi')
        self.assertEqual(result['location'], 'France')
        self.assertEqual(len(result['offers']), 1)
        self.assertNotIn('postal_code', amazon.call_args.kwargs)
        self.assertNotIn('retailer_discovery', result)

    def test_official_outlet_lookup_uses_country_not_legacy_city(self):
        response = Mock()
        response.json.return_value = {'organic_results': [
            {'title': 'Local Shop', 'link': 'https://localshop.fr/store', 'snippet': 'Official store'}]}
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.requests.get', return_value=response) as get, \
             patch('pilot_oracle.call_hoplite_agent', return_value={'message': '0'}) as kimi:
            result = pilot_oracle.find_official_outlet('Local Shop', 'fr', 'fr', 'Amiens')
        self.assertEqual(get.call_args.kwargs['params']['location'], 'France')
        self.assertNotIn('Amiens', json.dumps(get.call_args.kwargs['params']))
        self.assertNotIn('city', kimi.call_args.args[0])
        self.assertEqual(result, 'https://localshop.fr/')


if __name__ == '__main__':
    unittest.main()
