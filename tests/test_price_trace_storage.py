"""Provider failures retain an audit trace for both API execution modes."""
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import test_pilot_surveys as surveys
from database import Base, SessionLocal, engine
from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app
from models import PilotPriceSearch
from pilot_oracle import RETAIL_CHAINS


class PriceTraceStorageTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'fr')

    def fail_providers(self):
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, {'SERPAPI_API_KEY': 'secret-test-key'}))
        for name in ('shopping_results', 'retailer_site_results', 'amazon_results'):
            stack.enter_context(patch('pilot_oracle.' + name, side_effect=HTTPException(502, 'unavailable')))
        return stack

    def check_saved_failure(self):
        with SessionLocal() as db:
            rows = db.query(PilotPriceSearch).filter_by(user_id=self.user_id).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, 'failed')
            trace = rows[0].result['diagnostics']
            self.assertEqual(len(trace['queries']), len(RETAIL_CHAINS['fr']) + 2)
            self.assertTrue(all(q['status'] == 'failed' for q in trace['queries']))
            self.assertNotIn('secret-test-key', str(trace))
            self.assertTrue(any('site:monoprix.fr' in q['query'] for q in trace['queries']))

    def test_synchronous_failed_search_is_saved_with_trace(self):
        with self.fail_providers():
            response = self.client.post('/pilot/prices?provider=serpapi', headers=self.headers,
                                        json={'brand': 'Dash', 'country': 'fr'})
        self.assertEqual(response.status_code, 502, response.text)
        self.check_saved_failure()

    def test_progressive_failed_search_keeps_trace_for_status_polling(self):
        with self.fail_providers():
            response = self.client.post('/pilot/prices?provider=serpapi&progressive=true', headers=self.headers,
                                        json={'brand': 'Dash', 'country': 'fr'})
        self.assertEqual(response.status_code, 200, response.text)
        self.check_saved_failure()
        status = self.client.get(response.json()['status_url'], headers=self.headers)
        self.assertEqual(status.json()['status'], 'failed')
        self.assertTrue(status.json()['diagnostics']['queries'])


if __name__ == '__main__':
    unittest.main()

