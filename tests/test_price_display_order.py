"""Visible prices ascend globally while coverage and selection rules persist."""
from datetime import datetime, timezone
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_pilot_surveys as surveys
import agent
from database import Base, SessionLocal, engine
from fastapi.testclient import TestClient
from main import app
from models import PilotPriceSearch
import pilot_oracle
from test_retailer_diversity import offer


class PriceDisplayOrderTests(unittest.TestCase):
    def setUp(self):
        indexed = patch('pilot_oracle.lookup_indexed_product', return_value={'_indexed_lookup': {'status': 'no_matching_product'}})
        indexed.start()
        self.addCleanup(indexed.stop)

    def search(self):
        rows = [offer('Carrefour', 10, 'first'), offer('Carrefour', 11, 'second'),
                offer('Auchan', 10.5, 'auchan'), offer('Local Shop', 5, 'local')]
        with patch.dict(os.environ, {'SERPAPI_API_KEY': 'key'}), \
             patch('pilot_oracle.shopping_results', return_value=rows), \
             patch('pilot_oracle.retailer_site_results', return_value=[]), \
             patch('pilot_oracle.amazon_results', return_value=[offer('Amazon.fr', 30, 'amazon', domain='amazon.fr')]):
            return pilot_oracle.search_price_offers('Dash', 'fr', None, 'fr', preferences={'auchan': 3})

    def test_all_outlets_are_displayed_in_actual_price_order_even_with_preferences(self):
        result = self.search()
        self.assertEqual([o['price_per_wash'] for o in result['offers']], [0.1, 0.2, 0.21, 0.22, 0.6])
        self.assertEqual(result['offers'][0]['retailer'], 'Local Shop')
        self.assertEqual(sum(o['retailer'] == 'Carrefour' for o in result['offers']), 2)
        self.assertEqual(sum(o['retailer'] == 'Amazon.fr' for o in result['offers']), 1)
        self.assertEqual(result['price_order_policy_version'], pilot_oracle.PRICE_ORDER_POLICY_VERSION)

    def test_final_summary_sorts_old_or_unordered_input_before_kimi(self):
        result = self.search()
        result['offers'].reverse()
        def summarize(payload, fallback):
            self.assertEqual([o['price_per_use'] for o in payload['offers']], [0.1, 0.2, 0.21, 0.22, 0.6])
            return None, 'fallback'
        with patch('pilot_oracle.resolve_outlet_sites', side_effect=lambda offers, *args: offers), \
             patch('pilot_oracle.oracle_copy', side_effect=summarize):
            saved = pilot_oracle.summarize_price_offers(result, 'fr', 'fr')
        self.assertEqual([o['price_per_wash'] for o in saved['offers']], sorted(o['price_per_wash'] for o in saved['offers']))

    def test_kimi_prompt_requires_global_order(self):
        response = Mock()
        response.json.return_value = {'message': '{"message":"ok"}'}
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'test', 'HOSTMAN_AGENT_BEARER_TOKEN': 'test'}), \
             patch('agent.requests.post', return_value=response) as post:
            agent.call_hoplite_agent({'task': 'shopping_update', 'language': 'en', 'offers': []}, pilot_mode=True)
        prompt = post.call_args.kwargs['json']['message']
        self.assertIn('lowest to highest actual price per use, regardless of retailer', prompt)
        self.assertIn('Never reorder', prompt)


class SavedPriceOrderTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'fr')

    def test_old_saved_result_reorders_and_regenerates_without_searching_prices(self):
        key = str(uuid4())
        offers = [dict(title='Dash 50 washes', retailer='Carrefour', listed_price='EUR 20', wash_count=50,
                       price_per_wash=0.4, currency='€', url='https://carrefour.fr/p/expensive', outlet_url='https://carrefour.fr/'),
                  dict(title='Dash 50 washes', retailer='Local Shop', listed_price='EUR 10', wash_count=50,
                       price_per_wash=0.2, currency='€', url='https://localshop.fr/p/cheap', outlet_url='https://localshop.fr/')]
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id, created_at=datetime.now(timezone.utc), status='complete',
                result={'reference_brand': 'Dash', 'location': 'France', 'country': 'fr', 'language': 'fr',
                        'language_policy_version': agent.PILOT_LANGUAGE_POLICY_VERSION, 'offers': offers, 'message': 'old ordering'}))
        with patch('pilot_price_progress.search_price_offers') as search, \
             patch('pilot_oracle.resolve_outlet_sites', side_effect=lambda offers, *args: offers), \
             patch('pilot_oracle.oracle_copy', return_value=(None, 'fallback')):
            response = self.client.get('/pilot/prices/' + key, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([o['price_per_wash'] for o in response.json()['offers']], [0.2, 0.4])
        search.assert_not_called()
        with SessionLocal() as db:
            result = db.get(PilotPriceSearch, key)
            self.assertEqual(result.status, 'complete')
            self.assertEqual(result.result['price_order_policy_version'], pilot_oracle.PRICE_ORDER_POLICY_VERSION)
            self.assertEqual([o['price_per_wash'] for o in result.result['offers']], [0.2, 0.4])
            self.assertNotEqual(result.result['message'], 'old ordering')


if __name__ == '__main__':
    unittest.main()
