"""Enforce a shared deadline and report actual usage without inventing token counts."""
import json
import os
import unittest
from time import monotonic
from unittest.mock import Mock, patch
from uuid import uuid4

from agent import KimiSearchError, call_kimi_search_agent, call_hoplite_agent
from pilot_price_budget import AgentCallAudit, agent_request_timeout, price_agent_budget


class PriceBudgetTests(unittest.TestCase):
    def test_normal_agent_timeout_is_unchanged_outside_price_jobs(self):
        self.assertEqual(agent_request_timeout(60), (5, 60))

    def test_request_timeout_is_capped_by_the_remaining_job_time(self):
        audit = AgentCallAudit()
        with price_agent_budget(monotonic()+10, 'search', audit):
            connect, read = agent_request_timeout(120)
        self.assertLessEqual(connect+read, 10)
        self.assertGreater(read, 0)

    def test_expired_budget_prevents_another_paid_request(self):
        audit = AgentCallAudit()
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
             patch('agent.requests.post') as post, price_agent_budget(monotonic()-1, 'search', audit):
            with self.assertRaises(KimiSearchError):
                call_kimi_search_agent({})
        post.assert_not_called()
        self.assertEqual(audit.snapshot(), [])

    def test_provider_supplied_usage_and_response_id_are_recorded(self):
        audit = AgentCallAudit()
        key = str(uuid4())
        response = Mock(status_code=200)
        response.json.return_value = {'id': key, 'message': json.dumps({'web_search_performed': True, 'offers': []}),
                                      'usage': {'prompt_tokens': 12, 'completion_tokens': 34, 'total_tokens': 46}}
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
             patch('agent.requests.post', return_value=response), price_agent_budget(monotonic()+10, 'search', audit):
            call_kimi_search_agent({})
        item = audit.snapshot()[0]
        self.assertEqual(item['usage']['total_tokens'], 46)
        self.assertTrue(item['usage_reported'])
        self.assertEqual(item['request_id'], key)
        self.assertEqual(item['phase'], 'search')
        self.assertNotIn('secret', str(item))

    def test_absent_usage_is_unknown_rather_than_zero(self):
        audit = AgentCallAudit()
        response = Mock(status_code=200)
        response.json.return_value = {'message': json.dumps({'web_search_performed': True, 'offers': []})}
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
             patch('agent.requests.post', return_value=response), price_agent_budget(monotonic()+10, 'search', audit):
            call_kimi_search_agent({})
        item = audit.snapshot()[0]
        self.assertFalse(item['usage_reported'])
        self.assertNotIn('usage', item)

    def test_summary_is_accounted_separately_and_context_does_not_leak(self):
        audit = AgentCallAudit()
        response = Mock(status_code=200)
        response.json.return_value = {'message': json.dumps({'message': 'Summary'})}
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
             patch('agent.requests.post', return_value=response):
            with price_agent_budget(monotonic()+10, 'summary', audit):
                call_hoplite_agent({'task': 'shopping_update'}, pilot_mode=True)
            call_hoplite_agent({'task': 'shopping_update'}, pilot_mode=True)
        self.assertEqual(len(audit.snapshot()), 1)
        self.assertEqual(audit.snapshot()[0]['phase'], 'summary')


if __name__ == '__main__':
    unittest.main()
