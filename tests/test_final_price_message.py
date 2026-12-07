"""Final framing is source-independent and never added to pending responses."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_pilot_surveys as surveys
from database import Base, SessionLocal, engine
from fastapi.testclient import TestClient
from main import app
from models import PilotPriceSearch
from pilot_price_messages import final_price_payload
from pilot_price_progress import final_price_result, price_search_snapshot
from test_kimi_provisional_prices import result as price_result


class FinalPriceMessageTests(unittest.TestCase):
    def test_exact_english_intro_for_both_providers_keeps_offer_body(self):
        body = '- Xtra | Pack: EUR **9.99** | Per use: €**0.1586** | https://www.carrefour.fr/'
        for provider in ('kimi', 'serpapi'):
            data = final_price_payload({'message': body, 'diagnostics': {'provider': provider}}, 'en')
            self.assertEqual(data['message'], 'My final refined search is the below:\n\n'+body)

    def test_idempotent_and_language_switch_replaces_only_the_heading(self):
        data = final_price_payload({'message': '- Product'}, 'en')
        self.assertEqual(final_price_payload(data, 'en'), data)
        french = final_price_payload(data, 'fr')
        self.assertEqual(french['message'], 'Voici le résultat final de ma recherche affinée:\n\n- Product')
        self.assertNotIn('My final refined', french['message'])

    def test_pending_search_and_summary_do_not_claim_final_results(self):
        now = datetime.now(timezone.utc)
        for status in ('searching', 'summarizing'):
            search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=30), status=status,
                result={**price_result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
            message = price_search_snapshot(search, now, language='en')['message']
            self.assertNotIn('My final refined search', message)

    def test_deadline_result_uses_intro_for_either_available_source(self):
        for provider in ('kimi', 'serpapi'):
            status, data = final_price_result(price_result(provider), 'en', 'deadline_150_seconds')
            self.assertEqual(status, 'complete')
            self.assertTrue(data['message'].startswith('My final refined search is the below:'))

    def test_failed_search_does_not_claim_a_refined_result(self):
        status, data = final_price_result(price_result('kimi', offers=False), 'en', 'deadline_150_seconds')
        self.assertEqual(status, 'failed')
        self.assertNotIn('My final refined search', data['message'])


class CachedFinalMessageTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'en')

    def test_cached_final_message_updates_once_without_another_agent_call(self):
        key = str(uuid4())
        data = {**price_result('serpapi'), 'language': 'en', 'language_policy_version': 2,
                'price_order_policy_version': 1}
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id, created_at=datetime.now(timezone.utc),
                                   status='complete', result=data))
        with patch('pilot.translate_price_search') as agent:
            first = self.client.get('/pilot/prices/'+key, headers=self.headers).json()
            second = self.client.get('/pilot/prices/'+key, headers=self.headers).json()
        agent.assert_not_called()
        self.assertEqual(first['message'], second['message'])
        self.assertEqual(first['message'].count('My final refined search is the below'), 1)
        with SessionLocal() as db:
            self.assertEqual(db.get(PilotPriceSearch, key).result['message'], first['message'])


if __name__ == '__main__':
    unittest.main()
