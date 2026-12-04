"""Location discovery precedes offer searches; Kimi then summarizes real offers."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import agent
from agent import AgentError
import pilot_oracle
from pilot_retailers import discover_retailers, parse_retailers
from test_retailer_diversity import offer


class RetailerDiscoveryTests(unittest.TestCase):
    def test_discovery_uses_location_language_and_returns_kimi_targets(self):
        response = {'retailers': [{'name': 'Monoprix', 'aliases': ['Monoprix.fr']}]}
        with patch('pilot_retailers.call_hoplite_agent', return_value=response) as call:
            result = discover_retailers('Amiens', 'fr', 'fr', postal_code='80000', fallback=('Carrefour',))
        payload = call.call_args.args[0]
        self.assertEqual(payload['task'], 'retailer_discovery')
        self.assertEqual((payload['city'], payload['country'], payload['postal_code'], payload['language']),
                         ('Amiens', 'fr', '80000', 'fr'))
        self.assertTrue(call.call_args.kwargs['pilot_mode'])
        self.assertEqual(result['source'], 'kimi')
        self.assertEqual(result['retailers'], response['retailers'])

    def test_parser_merges_aliases_and_excludes_amazon_and_unsafe_labels(self):
        result = parse_retailers({'retailers': [
            {'name': 'Monoprix', 'aliases': ['Monoprix.fr']},
            {'name': 'MONOPRIX.FR', 'aliases': ['Monoprix Drive']},
            'Amazon', 'Amazon.fr', 'Amazon Fresh', 'https://fake.test',
            'Bad\nShop', 'site:retailer.test', {'name': 123}, None,
        ]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['name'], 'Monoprix')
        self.assertIn('Monoprix Drive', result[0]['aliases'])

    def test_nested_message_and_eight_target_limit(self):
        retailers = [f'Shop {i}' for i in range(12)]
        result = parse_retailers({'message': json.dumps({'retailers': retailers})})
        self.assertEqual(len(result), 8)
        self.assertEqual(result[0]['name'], 'Shop 0')

    def test_unavailable_or_invalid_kimi_uses_existing_country_fallback(self):
        for response in (None, {}, {'retailers': []}, {'message': 'not JSON'}, {'retailers': ['Amazon']}):
            with self.subTest(response=response), patch('pilot_retailers.call_hoplite_agent', return_value=response):
                result = discover_retailers('Amiens', 'fr', 'en', fallback=('Carrefour', 'Auchan'))
                self.assertEqual(result['source'], 'fallback')
                self.assertEqual([r['name'] for r in result['retailers']], ['Carrefour', 'Auchan'])
        with patch('pilot_retailers.call_hoplite_agent', side_effect=AgentError('timeout')):
            result = discover_retailers('Unknown', 'zz', 'en')
        self.assertEqual(result['retailers'], [])
        self.assertEqual(result['source'], 'fallback')

    def test_discovery_prompt_uses_structured_contract_and_bounded_timeout(self):
        response = Mock()
        response.json.return_value = {'message': json.dumps({'retailers': [{'name': 'Monoprix', 'aliases': []}]})}
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'test', 'HOSTMAN_AGENT_BEARER_TOKEN': 'test'}), \
             patch('agent.requests.post', return_value=response) as post:
            result = agent.call_hoplite_agent({'task': 'retailer_discovery', 'city': 'Amiens',
                                               'country': 'fr', 'language': 'fr', 'max_retailers': 8}, pilot_mode=True)
        self.assertEqual(result['retailers'][0]['name'], 'Monoprix')
        prompt = post.call_args.kwargs['json']['message']
        self.assertIn('geographic retail knowledge', prompt)
        self.assertIn('key retailers', prompt)
        self.assertIn('Exclude Amazon', prompt)
        self.assertNotIn('with one key, "message"', prompt)
        self.assertEqual(post.call_args.kwargs['timeout'], (5, 30))


class KimiSearchWorkflowTests(unittest.TestCase):
    def test_kimi_targets_drive_queries_priority_caps_and_final_message_in_order(self):
        events = []
        targets = [{'name': 'Monoprix', 'aliases': ['Monoprix.fr']}, {'name': 'Franprix', 'aliases': []}]
        def discovery(payload, **kwargs):
            events.append('discovery')
            return {'retailers': targets}
        def shopping(query, *args, **kwargs):
            events.append('search')
            self.assertEqual(events[0], 'discovery')
            if query.endswith('"Monoprix"'):
                return [offer('Monoprix.fr', 30 + i, i, domain='monoprix.fr') for i in range(3)]
            if query.endswith('"Franprix"'):
                return [offer('Franprix', 40, 'franprix', domain='franprix.fr')]
            return [offer('Local Shop', 1, 'local', domain='localshop.fr')]
        def summary(payload, **kwargs):
            events.append('summary')
            self.assertEqual(payload['task'], 'shopping_update')
            self.assertEqual({o['outlet'] for o in payload['offers'][:3]},
                             {'Monoprix.fr', 'Franprix', 'Amazon.fr'})
            self.assertTrue(all(o['url'].startswith('https://') for o in payload['offers']))
            return {'message': '\n'.join('- Dash | Pack | Per use | Outlet' for _ in payload['offers'])}
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_retailers.call_hoplite_agent', side_effect=discovery) as discover, \
             patch('pilot_oracle.shopping_results', side_effect=shopping) as search, \
             patch('pilot_oracle.amazon_results', return_value=[offer('Amazon.fr', 50, 'amazon', domain='amazon.fr')]), \
             patch('pilot_oracle.call_hoplite_agent', side_effect=summary):
            result = pilot_oracle.pilot_prices('Dash', 'fr', 'Amiens', 'fr', postal_code='80000')
        discover.assert_called_once()
        self.assertEqual(events[0], 'discovery')
        self.assertEqual(events[-1], 'summary')
        self.assertEqual({c.args[0] for c in search.call_args_list},
                         {'Dash lessive liquide', 'Dash lessive liquide "Monoprix"', 'Dash lessive liquide "Franprix"'})
        counts = {name: sum(o['retailer'] == name for o in result['offers'])
                  for name in ('Monoprix.fr', 'Franprix', 'Amazon.fr')}
        self.assertEqual(counts, {'Monoprix.fr': 2, 'Franprix': 1, 'Amazon.fr': 1})
        self.assertEqual(result['retailer_discovery']['source'], 'kimi')
        self.assertEqual(result['message_source'], 'kimi')

    def test_dynamic_aliases_share_priority_and_outlet_cap(self):
        profiles = [{'name': 'Monoprix', 'aliases': ['Monoprix Online']}]
        names = ('Monoprix', 'MONOPRIX.FR', 'Monoprix Online')
        keys = [pilot_oracle.offer_outlet_key({'retailer': name, 'url': 'https://google.com/item'}, 'fr', profiles)
                for name in names]
        self.assertEqual(len(set(keys)), 1)
        self.assertTrue(all(pilot_oracle.major_retailer(name, 'fr', profiles) for name in names))

    def test_discovered_retailer_still_needs_actual_eligible_offer(self):
        invalid = {**offer('Monoprix', 5, 'wrong-brand'), 'title': 'Ariel 50 washes'}
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_retailers.call_hoplite_agent', return_value={'retailers': ['Monoprix']}), \
             patch('pilot_oracle.shopping_results', return_value=[invalid]), \
             patch('pilot_oracle.amazon_results', return_value=[]):
            result = pilot_oracle.search_price_offers('Dash', 'fr', 'Amiens', 'fr')
        self.assertEqual(result['offers'], [])
        self.assertEqual(result['retailer_discovery']['retailers'][0]['name'], 'Monoprix')


if __name__ == '__main__':
    unittest.main()
