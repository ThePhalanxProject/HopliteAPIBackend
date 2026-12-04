"""Both price sources use the app brand and the saved language's category."""
import unittest
from unittest.mock import Mock, patch

import pilot_amazon
import pilot_oracle


class DetergentQueryTests(unittest.TestCase):
    def test_general_search_uses_brand_then_localized_category_only(self):
        response = Mock()
        response.json.return_value = {'shopping_results': []}
        for brand in ('Dash', 'Ariel', 'Super Croix'):
            for language, category in (('en', 'liquid detergent'), ('fr', 'lessive liquide')):
                with self.subTest(brand=brand, language=language):
                    query = pilot_oracle.shopping_query(brand, language, 'fr')
                    self.assertEqual(query, f'{brand} {category}')
                    with patch('pilot_oracle.requests.get', return_value=response) as get:
                        pilot_oracle.shopping_results(query, 'Amiens', 'fr', language, 'test-key')
                    params = get.call_args.kwargs['params']
                    self.assertEqual(params['q'], f'{brand} {category}')
                    self.assertEqual(params['location'], 'France')
                    self.assertEqual(params['hl'], language)

    def test_amazon_query_language_follows_preference_not_country(self):
        response = Mock()
        response.json.return_value = {'organic_results': []}
        for country, city in (('fr', 'Amiens'), ('us', 'Boston')):
            for language, category in (('en', 'liquid detergent'), ('fr', 'lessive liquide')):
                with self.subTest(country=country, language=language):
                    with patch('pilot_amazon.requests.get', return_value=response) as get:
                        pilot_amazon.amazon_results('Dash', language, city, country, 'test-key')
                    params = get.call_args.kwargs['params']
                    self.assertEqual(params['k'], f'Dash {category}')
                    self.assertEqual(params['amazon_domain'], pilot_amazon.AMAZON_MARKETPLACES[country])

    def test_fallback_keeps_amazon_target_after_localized_query(self):
        response = Mock()
        response.json.return_value = {'shopping_results': []}
        for language, category in (('en', 'liquid detergent'), ('fr', 'lessive liquide')):
            with patch('pilot_amazon.requests.get', return_value=response) as get:
                pilot_amazon.amazon_results('Ariel', language, 'Cape Town', 'za', 'test-key')
            self.assertEqual(get.call_args.kwargs['params']['q'],
                             f'Ariel {category} site:amazon.co.za')


if __name__ == '__main__':
    unittest.main()
