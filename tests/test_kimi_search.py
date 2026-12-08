"""Kimi experiment stays opt-in and shares the existing authenticated price contract."""
import json
import os
import unittest
from threading import Event, Thread
from contextlib import ExitStack
from unittest.mock import Mock, patch
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import requests
import test_pilot_surveys as surveys
from agent import AgentError, KimiSearchError, call_kimi_search_agent, _hostman_error_info
from database import Base, SessionLocal, engine
from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app
from models import PilotPriceSearch, PilotUser
from pilot_oracle import search_price_offers
from pilot_price_provider import price_search_provider, price_search_routing

CARREFOUR = 'https://www.carrefour.fr/p/lessive-liquide-total-4en1-x-tra-3178041363488'


def offer(retailer='Carrefour', price=9.99, count=63, link=CARREFOUR, **changes):
    value = {
        'product_title': 'Lessive liquide Total 4en1 X-TRA', 'retailer': retailer,
        'product_url': link, 'country': 'fr', 'pack_price': price, 'currency': 'EUR',
        'wash_count': count, 'availability': 'unknown',
        'price_evidence': {'url': link, 'quote': f'Prix {price:.2f} EUR. 3,52 € / L'},
        'wash_evidence': {'url': link, 'quote': f'Nombre de lavages : {count}'},
    }
    value.update(changes)
    return value


def discovery(offers=None):
    return {'web_search_performed': True, 'offers': offers if offers is not None else [offer()],
            'retailer_checks': [{'retailer': 'Carrefour', 'status': 'found'}]}


class KimiValidationTests(unittest.TestCase):
    def search(self, offers=None, response=None, preferences=None):
        with patch.dict(os.environ, {'SERPAPI_API_KEY': ''}), \
             patch('pilot_kimi_search.call_kimi_search_agent', return_value=response if response is not None else discovery(offers)) as agent, \
             patch('pilot_oracle.shopping_results', side_effect=AssertionError('SerpApi must not run')), \
             patch('pilot_oracle.retailer_site_results', side_effect=AssertionError('SerpApi must not run')), \
             patch('requests.get', side_effect=AssertionError('No hidden page/provider search')):
            result = search_price_offers('Xtra', 'fr', 'ignored city', 'fr', postal_code='80000',
                                         provider='kimi', preferences=preferences)
        return result, agent.call_args.args[0]

    def test_explicit_evidence_uses_backend_math_without_serpapi_and_country_only(self):
        result, payload = self.search(preferences={'carrefour': 2})
        self.assertEqual(result['offers'][0]['price_per_wash'], 0.1586)
        self.assertEqual(result['offers'][0]['preference_score'], 2)
        self.assertEqual(result['offers'][0]['price_source'], 'kimi_web_search_reported')
        self.assertEqual(result['diagnostics']['evidence_origin'], 'agent_reported_not_independently_verified')
        self.assertNotIn('80000', str(payload))
        self.assertNotIn('ignored city', str(payload))
        self.assertEqual(payload['preference_scores'], {'carrefour': 2})
        self.assertIn('Xtra lessive liquide', payload['queries'])
        self.assertIn('Xtra liquid detergent', payload['queries'])
        self.assertIn('Auchan', [t['retailer'] for t in payload['retailer_targets']])

    def test_one_live_excerpt_accepts_different_same_brand_variants_without_exact_product_name(self):
        items = []
        for title, count, price, suffix in (('XTRA Marseille 38 lavages', 38, '8,50', 'marseille'),
                                            ('XTRA Total 63 lavages', 63, '9.99', 'total')):
            items.append({'product_title': title, 'retailer': 'Carrefour',
                          'product_url': 'https://www.carrefour.fr/s?q='+suffix,
                          'pack_price': price, 'currency': 'EUR', 'wash_count': None,
                          'source_text': f'{title} - Prix {price} EUR'})
        data, _ = self.search(items)
        self.assertEqual(len(data['offers']), 2)
        self.assertEqual({o['wash_count'] for o in data['offers']}, {38, 63})
        self.assertEqual({e['evidence_format'] for e in data['diagnostics']['evidence_lookups']}, {'search_excerpt'})
        self.assertEqual(data['diagnostics']['queries'][0]['response_kind'], 'offers')
        self.assertEqual(data['diagnostics']['queries'][0]['prompt_version'], 3)

    def test_relaxed_excerpt_still_rejects_missing_or_inconsistent_price_and_washes(self):
        base = {'product_title': 'XTRA liquide', 'retailer': 'Carrefour', 'product_url': CARREFOUR,
                'pack_price': 9.99, 'currency': 'EUR', 'wash_count': 63}
        for changes, reason in (({'source_text': '9.99 EUR - 38 lavages'}, 'wash_evidence_mismatch'),
                                ({'source_text': '12.99 EUR - 63 lavages'}, 'price_evidence_mismatch'),
                                ({'source_text': '9.99 EUR - 1.5 L', 'wash_count': None}, 'missing_wash_count'),
                                ({'source_text': '9.99 EUR / L - 63 lavages'}, 'price_evidence_mismatch')):
            data, _ = self.search([{**base, **changes}])
            self.assertEqual(data['offers'], [])
            self.assertEqual(data['diagnostics']['candidates'][0]['reason'], reason)

    def test_message_only_reply_is_distinguished_from_a_search_with_no_eligible_offers(self):
        with self.assertRaises(HTTPException) as raised:
            self.search(response={'message': 'Your stock looks fine.'})
        trace = raised.exception.diagnostics['queries'][0]
        self.assertEqual(trace['response_kind'], 'message_only')
        self.assertEqual(trace['error'], 'live_search_not_reported')
        data, _ = self.search(response=discovery([]))
        self.assertEqual(data['diagnostics']['queries'][0]['response_kind'], 'offers')
        self.assertEqual(data['diagnostics']['queries'][0]['raw_count'], 0)

    def test_known_retailer_cannot_use_another_domain_or_another_pack(self):
        for change in ({'product_url': 'https://carrefour.evil.example/p/xtra'},
                       {'price_evidence': {'url': CARREFOUR.replace('3488', '4485'), 'quote': '9.99 EUR'}}):
            with self.subTest(change=change):
                result, _ = self.search([offer(**change)])
                self.assertEqual(result['offers'], [])
                self.assertIn(result['diagnostics']['candidates'][0]['reason'],
                              ('outside_official_domain', 'missing_same_product_evidence'))

    def test_unit_only_conditional_or_conflicting_prices_are_not_pack_evidence(self):
        for quote in ('9.99 EUR / L', 'À partir de 9.99 EUR', '9.99 EUR avec la carte', '9.99 EUR ou 12.99 EUR'):
            with self.subTest(quote=quote):
                result, _ = self.search([offer(price_evidence={'url': CARREFOUR, 'quote': quote})])
                self.assertEqual(result['offers'], [])
                self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'price_evidence_mismatch')

    def test_missing_and_conflicting_wash_evidence_are_rejected(self):
        for quote in ('2.835 L', '28 lavages', '63 lavages ou 28 lavages'):
            result, _ = self.search([offer(wash_evidence={'url': CARREFOUR, 'quote': quote})])
            self.assertEqual(result['offers'], [])
            self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'wash_evidence_mismatch')

    def test_existing_brand_business_multipack_country_and_stock_filters_apply(self):
        for changes, reason in (
            ({'product_title': 'Lessive liquide Ariel'}, 'brand_mismatch'),
            ({'price_evidence': {'url': CARREFOUR, 'quote': '9.99 EUR HT'}}, 'business_only'),
            ({'product_title': 'Lot de 3 lessives liquides XTRA'}, 'multipack'),
            ({'country': 'be'}, 'country_conflict'),
            ({'availability': 'out_of_stock'}, 'out_of_stock'),
            ({'product_title': 'Lessive capsules XTRA'}, 'not_liquid_detergent'),
        ):
            with self.subTest(reason=reason):
                result, _ = self.search([offer(**changes)])
                self.assertEqual(result['offers'], [])
                self.assertEqual(result['diagnostics']['candidates'][0]['reason'], reason)

    def test_kimi_rejects_amazon_and_keeps_chain_caps_and_global_price_order(self):
        offers = [offer(link=CARREFOUR+f'?sku={i}', price=p) for i, p in enumerate((12, 9.99, 11))]
        offers += [offer('Amazon.fr', p, link=f'https://www.amazon.fr/dp/TEST00000{i}') for i, p in enumerate((8, 10))]
        result, _ = self.search(offers, preferences={'carrefour': 100})
        self.assertEqual([o['retailer'] for o in result['offers']].count('Amazon.fr'), 0)
        self.assertTrue(any(c['reason'] == 'outside_requested_retailers' for c in result['diagnostics']['candidates']))
        self.assertEqual([o['retailer'] for o in result['offers']].count('Carrefour'), 2)
        amounts = [o['price_per_wash'] for o in result['offers']]
        self.assertEqual(amounts, sorted(amounts))

    def test_kimi_rejects_outlets_outside_the_country_major_chain_list(self):
        result, _ = self.search([offer('ShopExample', link='https://shopexample.fr/p/xtra-3178041363488')])
        self.assertEqual(result['offers'], [])
        self.assertEqual(result['diagnostics']['candidates'][0]['reason'], 'outside_requested_retailers')

    def test_malformed_fields_do_not_crash_request(self):
        for changes in ({'country': None}, {'country': []}, {'pack_price': True}, {'wash_count': True},
                        {'retailer': {}}, {'price_evidence': None}):
            result, _ = self.search([offer(**changes)])
            self.assertEqual(result['offers'], [])

    def test_no_live_search_claim_and_invalid_response_fail_with_audit(self):
        for response, code in (({}, 'live_search_not_reported'),
                               ({'web_search_performed': True, 'offers': 'invalid'}, 'invalid_kimi_response')):
            with self.assertRaises(HTTPException) as raised:
                self.search(response=response)
            self.assertEqual(raised.exception.diagnostics['queries'][0]['error'], code)


class KimiAgentClientTests(unittest.TestCase):
    def test_documented_hostman_error_detail_is_bounded_and_redacted(self):
        response = Mock()
        response.json.return_value = {
            'error_code': 'provider_error', 'message': 'Invalid tools for agent private-agent-id, Bearer private-token. https://private.example/call?token=other-secret',
            'details': {'provider_status': 400, 'provider_error': {'message': 'Unsupported tool schema. api_key=other-secret'},
                        'input': 'do-not-copy-the-request', 'headers': {'Authorization': 'do-not-copy-this'}},
            'response_id': '018f1c2e-3d4b-7a90-b1c2-d3e4f5a6b7c',
        }
        info = _hostman_error_info(response, secrets=('private-agent-id', 'private-token'))
        self.assertEqual(info['upstream_code'], 'provider_error')
        self.assertEqual(info['provider_status'], 400)
        self.assertIn('Unsupported tool schema', info['upstream_detail'])
        self.assertLessEqual(len(info['upstream_detail']), 500)
        for secret in ('private-agent-id', 'private-token', 'other-secret', 'do-not-copy', 'https://'):
            self.assertNotIn(secret, str(info))

    def test_hostman_400_preserves_underlying_provider_status(self):
        for provider_status, code in ((400, 'kimi_upstream_http_error'), (429, 'kimi_rate_limited'),
                                      (502, 'kimi_upstream_http_error')):
            response = Mock(status_code=400)
            response.raise_for_status.side_effect = requests.HTTPError('raw-url-secret', response=response)
            response.json.return_value = {'error_code': 'provider_error', 'message': 'Provider rejected request',
                                          'details': {'provider_status': provider_status}}
            with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
                 patch('agent.requests.post', return_value=response):
                with self.assertRaises(KimiSearchError) as error:
                    call_kimi_search_agent({})
            self.assertEqual(error.exception.code, code)
            self.assertEqual(error.exception.upstream_status, 400)
            self.assertEqual(error.exception.provider_status, provider_status)
            self.assertEqual(error.exception.upstream_code, 'provider_error')

    def test_validation_messages_are_selected_without_copying_input_and_long_text(self):
        response = Mock()
        response.json.return_value = {'error_code': 'bad_request', 'message': ['message must be a string', 'x'*1000],
                                      'input': {'password': 'private-input'}}
        info = _hostman_error_info(response)
        self.assertEqual(info['upstream_code'], 'bad_request')
        self.assertIn('message must be a string', info['upstream_detail'])
        self.assertEqual(len(info['upstream_detail']), 500)
        self.assertNotIn('private-input', str(info))

    def test_native_web_agent_call_has_no_shared_history_and_uses_dedicated_credentials(self):
        response = Mock()
        response.json.return_value = {'message': json.dumps(discovery())}
        env = {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'normal-secret',
               'HOSTMAN_KIMI_SEARCH_ACCESS_ID': 'search', 'HOSTMAN_KIMI_SEARCH_BEARER_TOKEN': 'search-secret'}
        with patch.dict(os.environ, env), patch('agent.requests.post', return_value=response) as post:
            result = call_kimi_search_agent({'reference_brand': 'Xtra'})
        self.assertTrue(result['web_search_performed'])
        self.assertIn('/agents/search/call', post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer search-secret')
        self.assertNotIn('parent_message_id', post.call_args.kwargs['json'])
        self.assertIn('WEB SEARCH', post.call_args.kwargs['json']['message'])
        self.assertIn('not an Oracle stock message or a summary', post.call_args.kwargs['json']['message'])
        self.assertIn('You do not need an exact product-name', post.call_args.kwargs['json']['message'])
        self.assertIn('two separate evidence objects are not required', post.call_args.kwargs['json']['message'])
        self.assertEqual(post.call_args.kwargs['timeout'], (5, 120))

    def test_token_limit_and_payment_blocks_are_distinct_from_upstream_timeouts(self):
        for status, body, expected in (
            (402, {'error_code': 'token_limit_exceeded', 'message': 'Token limit exceeded'}, 'kimi_token_limit_exceeded'),
            (400, {'error_code': 'token_limit_exceeded'}, 'kimi_token_limit_exceeded'),
            (402, {'message': 'Payment required'}, 'kimi_payment_required'),
            (400, {'error_code': 'provider_error', 'details': {'provider_status': 402}}, 'kimi_payment_required'),
        ):
            response = Mock(status_code=status)
            response.raise_for_status.side_effect = requests.HTTPError('secret', response=response)
            response.json.return_value = body
            with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
                 patch('agent.requests.post', return_value=response) as post:
                with self.assertRaises(KimiSearchError) as raised:
                    call_kimi_search_agent({})
            self.assertEqual(raised.exception.code, expected)
            post.assert_called_once()

    def test_failure_messages_do_not_expose_credentials_or_provider_error_urls(self):
        with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
             patch('agent.requests.post', side_effect=requests.Timeout('secret')):
            with self.assertRaises(AgentError) as error:
                call_kimi_search_agent({})
        self.assertNotIn('secret', str(error.exception))
        self.assertEqual(error.exception.code, 'kimi_timeout')

    def test_auth_rate_limits_and_upstream_http_status_have_safe_distinct_codes(self):
        for status, code in ((401, 'kimi_authentication'), (403, 'kimi_authentication'),
                             (429, 'kimi_rate_limited'), (502, 'kimi_upstream_http_error')):
            response = Mock(status_code=status)
            response.raise_for_status.side_effect = requests.HTTPError('secret-url', response=response)
            with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
                 patch('agent.requests.post', return_value=response):
                with self.assertRaises(KimiSearchError) as error:
                    call_kimi_search_agent({})
            self.assertEqual(error.exception.code, code)
            self.assertEqual(error.exception.upstream_status, status)
            self.assertNotIn('secret', str(error.exception))

    def test_json_transport_reply_format_and_truncation_are_distinct(self):
        cases = ((ValueError('secret'), None, 'kimi_invalid_http_json'),
                 (None, {'message': 'Not a JSON result'}, 'kimi_non_json_response'),
                 (None, {'finish_reason': 'length'}, 'kimi_response_incomplete'))
        for exception, data, code in cases:
            response = Mock()
            response.json.side_effect = exception
            response.json.return_value = data
            with patch.dict(os.environ, {'HOSTMAN_AGENT_ACCESS_ID': 'normal', 'HOSTMAN_AGENT_BEARER_TOKEN': 'secret'}), \
                 patch('agent.requests.post', return_value=response):
                with self.assertRaises(KimiSearchError) as error:
                    call_kimi_search_agent({})
            self.assertEqual(error.exception.code, code)
            if code == 'kimi_non_json_response':
                self.assertEqual(error.exception.response_kind, 'text_only')


class KimiRoutingTests(unittest.TestCase):
    def test_all_accounts_default_to_kimi_without_participant_opt_ins(self):
        for setting in ('', 'SMOKE-B', 'SMOKE-A,SMOKE-B'):
            with patch.dict(os.environ, {'PILOT_KIMI_TEST_PARTICIPANTS': setting}):
                for code in ('SMOKE-A', 'SMOKE-C', 'TRIAL-10', 'newly-registered-user'):
                    provider, route = price_search_routing(code)
                    self.assertEqual(provider, 'kimi')
                    self.assertEqual(route['reason'], 'default_all_users')
                    self.assertIsNone(route['requested_provider'])

    def test_old_participant_lists_do_not_limit_rollout_and_explicit_provider_comparisons_still_work(self):
        with patch.dict(os.environ, {'PILOT_KIMI_TEST_PARTICIPANTS': 'SMOKE-B'}):
            provider, route = price_search_routing('SMOKE-B')
            self.assertEqual((provider, route['reason']), ('kimi', 'default_all_users'))
            self.assertEqual(price_search_provider('not-on-the-list'), 'kimi')
            provider, route = price_search_routing('SMOKE-A', 'serpapi')
            self.assertEqual((provider, route['reason']), ('serpapi', 'explicit_request'))
            self.assertEqual(route['requested_provider'], 'serpapi')

    def test_existing_off_switch_rolls_back_all_accounts_but_keeps_explicit_comparisons(self):
        with patch.dict(os.environ, {'PILOT_KIMI_TEST_PARTICIPANTS': 'off'}):
            provider, route = price_search_routing('SMOKE-A')
            self.assertEqual((provider, route['reason']), ('serpapi', 'experiment_disabled'))
            self.assertEqual(price_search_provider('SMOKE-B'), 'serpapi')
            self.assertEqual(price_search_provider('newly-registered-user'), 'serpapi')
            self.assertEqual(price_search_provider('SMOKE-B', 'kimi'), 'kimi')


class KimiApiTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'fr')

    def stubs(self, response=None):
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, {'PILOT_KIMI_TEST_PARTICIPANTS': ''}))
        def country_agent(payload):
            if payload['task'] == 'country_retailers':
                return {'retailers': [{'retailer': 'Carrefour', 'website': 'https://www.carrefour.fr/'}]}
            return response if response is not None else discovery()
        self.agent = stack.enter_context(patch('pilot_kimi_country.call_kimi_country_agent', side_effect=country_agent))
        stack.enter_context(patch('pilot_price_progress._temporary_price_search', side_effect=HTTPException(503, 'test provisional unavailable')))
        stack.enter_context(patch('pilot_oracle.oracle_copy', return_value=(
            '- Lessive liquide XTRA | Pack | Utilisation | URL', 'kimi')))
        return stack

    def test_synchronous_same_endpoint_and_body_return_existing_fields_and_save_trace(self):
        with self.stubs():
            r = self.client.post('/pilot/prices?provider=kimi', headers=self.headers,
                                 json={'brand': 'Xtra', 'country': 'fr', 'refresh': True})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        for key in ('search_id', 'status_url', 'offers', 'message', 'message_source', 'country', 'language'):
            self.assertIn(key, data)
        self.assertIn('https://www.carrefour.fr/', data['message'])
        self.assertIn('Par utilisation', data['message'])
        self.assertEqual(data['diagnostics']['provider_routing']['reason'], 'explicit_request')
        with SessionLocal() as db:
            saved = db.get(PilotPriceSearch, data['search_id'])
            self.assertEqual(saved.result['diagnostics']['provider'], 'kimi')
            self.assertEqual(saved.user_id, self.user_id)

    def test_progressive_search_and_polling_preserve_auth_and_provider_trace(self):
        with self.stubs():
            r = self.client.post('/pilot/prices?provider=kimi&progressive=true', headers=self.headers,
                                 json={'brand': 'Xtra', 'country': 'fr'})
        self.assertEqual(r.status_code, 200, r.text)
        status = self.client.get(r.json()['status_url'], headers=self.headers)
        self.assertEqual(status.json()['status'], 'complete')
        self.assertEqual(status.json()['diagnostics']['provider'], 'kimi')
        self.assertEqual(status.json()['diagnostics']['provider_routing']['reason'], 'explicit_request')
        self.assertEqual(self.client.get(r.json()['status_url']).status_code, 401)
        _, other = surveys.SurveyTests.account(self)
        self.assertEqual(self.client.get(r.json()['status_url'], headers=other).status_code, 404)

    def test_newly_registered_account_uses_combined_strategy_without_an_opt_in_or_app_change(self):
        with SessionLocal() as db:
            code = db.get(PilotUser, self.user_id).participant_code
        self.assertEqual(price_search_provider(code), 'kimi')
        with self.stubs(), patch.dict(os.environ, {'PILOT_KIMI_TEST_PARTICIPANTS': code}):
            r = self.client.post('/pilot/prices', headers=self.headers, json={'brand': 'Xtra', 'country': 'fr'})
            self.assertEqual(price_search_provider('different-user'), 'kimi')
            self.assertEqual(price_search_provider(code, 'serpapi'), 'serpapi')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['diagnostics']['provider'], 'kimi')
        self.assertEqual(r.json()['diagnostics']['provider_routing']['reason'], 'default_all_users')

    def test_ordinary_registered_accounts_use_kimi_in_both_execution_modes(self):
        for path in ('/pilot/prices', '/pilot/prices?progressive=true'):
            with self.stubs():
                r = self.client.post(path, headers=self.headers, json={'brand': 'Xtra', 'country': 'fr'})
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                if 'progressive' in path:
                    self.assertEqual(data['diagnostics']['provider_routing']['reason'], 'default_all_users')
                    data = self.client.get(data['status_url'], headers=self.headers).json()
                self.assertEqual(data['diagnostics']['provider'], 'kimi')
                self.assertEqual(data['diagnostics']['provider_routing']['reason'], 'default_all_users')
                self.assertEqual([c.args[0]['task'] for c in self.agent.call_args_list],
                                 ['country_retailers', 'retailer_search'])

    def test_existing_select_event_is_reused_and_preferences_are_separate_per_user(self):
        with self.stubs():
            first = self.client.post('/pilot/prices?provider=kimi', headers=self.headers,
                                     json={'brand': 'Xtra', 'country': 'fr'}).json()
            event = self.client.post('/pilot/prices/preferences', headers=self.headers, json={
                'request_id': str(uuid4()), 'search_id': first['search_id'],
                'offer_url': 'https://www.carrefour.fr/', 'action': 'select'})
            self.assertEqual(event.status_code, 204, event.text)
            r = self.client.post('/pilot/prices?provider=kimi', headers=self.headers,
                                 json={'brand': 'Xtra', 'country': 'fr'})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.agent.call_args.args[0]['preference_scores'], {'carrefour': 2})
            _, other = surveys.SurveyTests.account(self)
            self.client.post('/pilot/prices?provider=kimi', headers=other, json={'brand': 'Xtra', 'country': 'fr'})
            self.assertEqual(self.agent.call_args.args[0]['preference_scores'], {})

    def test_failed_live_search_is_saved_in_both_execution_modes(self):
        for mode in ('', '&progressive=true'):
            with self.stubs(response={'web_search_performed': False, 'offers': []}):
                r = self.client.post('/pilot/prices?provider=kimi'+mode, headers=self.headers,
                                     json={'brand': 'Xtra', 'country': 'fr'})
            if not mode:
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()['status'], 'failed')
                self.assertTrue(r.json()['message'])
            else:
                status = self.client.get(r.json()['status_url'], headers=self.headers).json()
                self.assertEqual(status['status'], 'failed')
                self.assertTrue(status['message'])
            with SessionLocal() as db:
                saved = db.query(PilotPriceSearch).filter_by(user_id=self.user_id).order_by(PilotPriceSearch.created_at.desc()).first()
                self.assertEqual(saved.status, 'failed')
                self.assertIn('live_search_not_reported',
                              [q.get('error') for q in saved.result['diagnostics']['queries']])
                self.assertEqual(saved.result['diagnostics']['provider_routing']['reason'], 'explicit_request')

    def test_timeout_keeps_a_specific_trace_and_current_language_failure_message(self):
        for language, fragment in (('fr', 'trop de temps'), ('en', 'timed out')):
            self.client.put('/pilot/preferences/message-language', headers=self.headers, json={'language': language})
            with self.stubs():
                self.agent.side_effect = KimiSearchError('kimi_timeout')
                r = self.client.post('/pilot/prices?provider=kimi&progressive=true', headers=self.headers,
                                     json={'brand': 'Xtra', 'country': 'fr'})
            data = self.client.get(r.json()['status_url'], headers=self.headers).json()
            self.assertEqual(data['status'], 'failed')
            self.assertIn(fragment, data['message'])
            self.assertEqual(data['diagnostics']['queries'][0]['error'], 'kimi_timeout')

    def test_hostman_rejection_details_are_saved_in_the_search_trace(self):
        with self.stubs():
            self.agent.side_effect = KimiSearchError('kimi_upstream_http_error', upstream_status=400,
                upstream_code='provider_error', provider_status=400, upstream_detail='Unsupported tool schema')
            r = self.client.post('/pilot/prices?provider=kimi&progressive=true', headers=self.headers,
                                 json={'brand': 'Xtra', 'country': 'fr'})
        data = self.client.get(r.json()['status_url'], headers=self.headers).json()
        trace = data['diagnostics']['queries'][0]
        self.assertEqual(trace['upstream_code'], 'provider_error')
        self.assertEqual(trace['provider_status'], 400)
        self.assertEqual(trace['upstream_detail'], 'Unsupported tool schema')

    def test_existing_status_url_serves_temporary_then_combined_results(self):
        import pilot_price_progress
        from test_kimi_provisional_prices import result as price_result
        provisional_saved, finish_kimi = Event(), Event()
        state = {}
        original_save = pilot_price_progress.save_progress
        def save(search_id, status, payload):
            original_save(search_id, status, payload)
            if status == 'searching' and payload.get('temporary_results'):
                state['search_id'] = search_id
                provisional_saved.set()
        def kimi(*a, **k):
            if not finish_kimi.wait(5):
                raise AssertionError('Kimi release signal missing')
            return price_result('kimi')
        def post():
            try:
                state['response'] = TestClient(app).post('/pilot/prices?provider=kimi&progressive=true',
                    headers=self.headers, json={'brand': 'Xtra', 'country': 'fr'})
            except Exception as exc:
                state['exception'] = exc
        with patch('pilot_price_progress.search_price_offers', side_effect=kimi), \
             patch('pilot_price_progress._temporary_price_search', return_value=price_result('serpapi')), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=lambda r, *_: {
                 **r, 'message': 'Kimi final', 'language_policy_version': 2, 'price_order_policy_version': 1,
                 'listing_policy_version': 4}), \
             patch('pilot_price_progress.save_progress', side_effect=save):
            thread = Thread(target=post)
            thread.start()
            try:
                self.assertTrue(provisional_saved.wait(5))
                url = '/pilot/prices/' + state['search_id']
                temporary = self.client.get(url, headers=self.headers).json()
                self.assertEqual(temporary['status'], 'searching')
                self.assertNotEqual(temporary['stage'], 'final')
                self.assertTrue(temporary['temporary_results'])
                self.assertEqual(temporary['diagnostics']['active_result_provider'], 'serpapi')
                finish_kimi.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertNotIn('exception', state)
                final = self.client.get(url, headers=self.headers).json()
                self.assertEqual(final['status'], 'complete')
                self.assertFalse(final['temporary_results'])
                self.assertTrue(final['message'].startswith('Voici le résultat final de ma recherche affinée:'))
                self.assertTrue(final['message'].endswith('Kimi final'))
                self.assertEqual({o['title'] for o in final['offers']}, {'kimi Xtra lessive liquide', 'serpapi Xtra lessive liquide'})
                self.assertEqual(final['diagnostics']['active_result_provider'], 'kimi+serpapi')
            finally:
                finish_kimi.set()
                thread.join(5)

    def test_repeated_progressive_refresh_reuses_active_job_without_another_agent_call(self):
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id, created_at=datetime.now(timezone.utc),
                status='searching', result={'primary_provider': 'kimi', 'reference_brand': 'Xtra',
                                           'country': 'fr', 'language': 'fr'}))
        with self.stubs():
            r = self.client.post('/pilot/prices?provider=kimi&progressive=true', headers=self.headers,
                                 json={'brand': 'Xtra', 'country': 'fr', 'refresh': True})
            self.agent.assert_not_called()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['search_id'], key)
        self.assertTrue(r.json()['reused_search'])
        with SessionLocal() as db:
            self.assertEqual(db.query(PilotPriceSearch).count(), 1)

    def test_polling_persists_deadline_and_late_worker_cannot_replace_final_offers(self):
        from test_kimi_provisional_prices import result as price_result
        from pilot_price_progress import save_progress
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id,
                created_at=datetime.now(timezone.utc)-timedelta(seconds=151), status='searching',
                result={**price_result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True}))
        r = self.client.get('/pilot/prices/'+key, headers=self.headers)
        self.assertEqual(r.json()['status'], 'complete')
        self.assertEqual(r.json()['stage'], 'final')
        self.assertNotIn('prépare', r.json()['message'])
        save_progress(key, 'complete', price_result('kimi'))
        with SessionLocal() as db:
            saved = db.get(PilotPriceSearch, key)
            self.assertEqual(saved.status, 'complete')
            self.assertEqual(saved.result['offers'][0]['title'], 'serpapi Xtra lessive liquide')

    def test_expired_kimi_cache_localizes_without_starting_another_paid_summary(self):
        from test_kimi_provisional_prices import result as price_result
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id,
                created_at=datetime.now(timezone.utc)-timedelta(seconds=151), status='complete',
                result={**price_result('kimi'), 'primary_provider': 'kimi'}))
        self.client.put('/pilot/preferences/message-language', headers=self.headers, json={'language': 'en'})
        with patch('pilot.translate_price_search') as paid_summary:
            r = self.client.get('/pilot/prices/'+key, headers=self.headers)
        paid_summary.assert_not_called()
        self.assertEqual(r.json()['status'], 'complete')
        self.assertIn('Per use', r.json()['message'])


if __name__ == '__main__':
    unittest.main()
