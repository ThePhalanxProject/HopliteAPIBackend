"""SerpApi publication and complementary Kimi discovery use one writer."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import test_pilot_surveys  # Configure the isolated test database before app imports.
from fastapi import HTTPException
from pilot_oracle import PriceSearch
from pilot_price_progress import _run_kimi_with_provisional, _temporary_price_search, price_search_snapshot


def result(provider, offers=True):
    retailer, host = ('Auchan', 'www.auchan.fr') if provider == 'kimi' else ('Carrefour', 'www.carrefour.fr')
    return {'reference_brand': 'Xtra', 'country': 'fr', 'language': 'fr', 'location': 'France',
            'message': provider + ' offers', 'message_source': 'fallback',
            'diagnostics': {'provider': provider, 'queries': [{'source': provider, 'status': 'complete'}], 'candidates': []},
            'offers': [{'title': provider + ' Xtra lessive liquide', 'retailer': retailer,
                        'listed_price': 'EUR 9.99', 'price_per_wash': 0.1586, 'currency': '€', 'wash_count': 63,
                        'url': 'https://'+host+'/p/xtra', 'outlet_url': 'https://'+host+'/'}] if offers else []}


def failure(code):
    exc = HTTPException(502, 'safe failure')
    exc.diagnostics = {'provider': 'kimi', 'queries': [{'error': code, 'engine': 'hostman_agent_web_search'}]}
    return exc


class KimiProvisionalTests(unittest.TestCase):
    def test_temporary_formatter_has_no_additional_agent_or_homepage_requests(self):
        raw = result('serpapi')
        raw['offers'].append({**raw['offers'][0], 'title': 'Unresolved outlet', 'retailer': 'Unknown Outlet',
                              'url': 'https://www.google.com/shopping/product/123', 'outlet_url': None})
        with patch('pilot_price_progress.search_price_offers', return_value=raw), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=AssertionError('No Kimi summary')), \
             patch('pilot_oracle.find_official_outlet', side_effect=AssertionError('No extra homepage lookup')):
            data = _temporary_price_search(PriceSearch(brand='Xtra', country='fr'), 'fr', {})
        self.assertEqual(len(data['offers']), 1)
        self.assertIn('Je prépare d’autres résultats', data['message'])
        self.assertIn('https://www.carrefour.fr/', data['message'])
        self.assertEqual(data['diagnostics']['serpapi_display']['eligible_offer_count'], 2)
        self.assertEqual(data['diagnostics']['serpapi_display']['omitted'][0]['reason'], 'official_outlet_url_unresolved')

    def run_search(self, kimi, temporary, on_save=None, *, budget_seconds=150, summary=None):
        records = []
        def save(search_id, status, payload):
            records.append((status, copy.deepcopy(payload)))
            if on_save:
                on_save(status, payload)
        with patch('pilot_price_progress.search_price_offers', side_effect=kimi), \
             patch('pilot_price_progress._temporary_price_search', side_effect=temporary), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=summary or (lambda r, *_: {**r, 'message': 'Kimi final'})), \
             patch('pilot_price_progress.save_progress', side_effect=save):
            _run_kimi_with_provisional('search', PriceSearch(brand='Xtra', country='fr'), 'fr', {},
                                       {'selected_provider': 'kimi', 'reason': 'default_test_account'}, budget_seconds=budget_seconds)
        return records

    def test_timeout_does_not_repeat_the_paid_search(self):
        calls = []
        def kimi(*a, **k):
            calls.append(1)
            raise failure('kimi_timeout')
        records = self.run_search(kimi, lambda *_: result('serpapi'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['diagnostics']['active_result_provider'], 'serpapi')
        self.assertEqual(records[-1][1]['diagnostics']['kimi_attempt'], 1)
        self.assertEqual(len(records[-1][1]['diagnostics']['kimi_attempts']), 1)

    def test_permanent_auth_error_does_not_claim_a_retry_is_running(self):
        calls = []
        def kimi(*a, **k):
            calls.append(1)
            raise failure('kimi_authentication')
        records = self.run_search(kimi, lambda *_: result('serpapi'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(records[-1][0], 'complete')
        self.assertFalse(records[-1][1]['temporary_results'])
        self.assertNotIn('Je prépare', records[-1][1]['message'])

    def test_token_limit_failure_keeps_every_current_serpapi_offer_without_retry(self):
        temporary = result('serpapi')
        temporary['offers'] += [{**temporary['offers'][0], 'retailer': 'Outlet '+str(i),
                                 'url': 'https://outlet'+str(i)+'.example/p/xtra',
                                 'outlet_url': 'https://outlet'+str(i)+'.example/'} for i in range(8)]
        calls = []
        def kimi(*a, **k):
            calls.append(1)
            raise failure('kimi_token_limit_exceeded')
        records = self.run_search(kimi, lambda *_: temporary)
        self.assertEqual(calls, [1])
        self.assertEqual(len(records[-1][1]['offers']), 9)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['diagnostics']['queries'][0]['error'], 'kimi_token_limit_exceeded')

    def test_wrapped_provider_failures_are_reported_without_full_search_retries(self):
        for status in (400, 502, 503):
            calls = []
            exc = failure('kimi_upstream_http_error')
            exc.diagnostics['queries'][0].update(upstream_status=400, provider_status=status)
            def kimi(*a, **k):
                calls.append(1)
                raise exc
            records = self.run_search(kimi, lambda *_: result('serpapi'))
            self.assertEqual(len(calls), 1)
            self.assertEqual(records[-1][1]['diagnostics']['queries'][0]['provider_status'], status)

    def test_waiting_message_has_requested_english_and_saved_french_text(self):
        from pilot_price_progress import kimi_waiting_message
        self.assertEqual(kimi_waiting_message('en'), 'I’m preparing more results—hang in there.')
        self.assertEqual(kimi_waiting_message('fr'), 'Je prépare d’autres résultats, encore un peu de patience.')

    def test_serpapi_publishes_first_and_kimi_adds_missing_major_retailers(self):
        provisional_saved = Event()
        def kimi(*args, **kwargs):
            self.assertTrue(provisional_saved.wait(3), 'Kimi must not block provisional publication')
            context = kwargs['search_context']
            self.assertEqual(context['discovery_policy'], 'country_major_retailers_v1')
            self.assertEqual(context['country'], 'fr')
            self.assertNotIn('retailer_targets', context)  # Identified by Kimi, not a static list.
            return result('kimi')
        def saved(status, payload):
            if status == 'searching' and payload.get('temporary_results'):
                provisional_saved.set()
        records = self.run_search(kimi, lambda *_: result('serpapi'), saved)
        self.assertEqual([status for status, _ in records], ['searching', 'summarizing', 'complete'])
        temporary, final = records[0][1], records[-1][1]
        self.assertTrue(temporary['temporary_results'])
        self.assertEqual(temporary['diagnostics']['active_result_provider'], 'serpapi')
        self.assertEqual(temporary['primary_provider'], 'kimi')
        self.assertFalse(final['temporary_results'])
        self.assertEqual(final['diagnostics']['active_result_provider'], 'kimi+serpapi')
        self.assertEqual({o['title'] for o in final['offers']}, {'kimi Xtra lessive liquide', 'serpapi Xtra lessive liquide'})

    def test_kimi_is_not_started_until_current_serpapi_coverage_is_known(self):
        events = []
        def temporary(*_):
            events.append('serpapi')
            return result('serpapi')
        def kimi(*a, **k):
            self.assertEqual(events, ['serpapi'])
            events.append('kimi')
            return result('kimi')
        records = self.run_search(kimi, temporary)
        self.assertEqual(events, ['serpapi', 'kimi'])
        self.assertEqual([status for status, _ in records], ['searching', 'summarizing', 'complete'])
        self.assertEqual(records[-1][1]['diagnostics']['active_result_provider'], 'kimi+serpapi')

    def test_kimi_failure_preserves_visible_provisional_offers(self):
        provisional_saved = Event()
        def kimi(*a, **k):
            self.assertTrue(provisional_saved.wait(3))
            raise failure('kimi_timeout')
        records = self.run_search(kimi, lambda *_: result('serpapi'),
                                  lambda status, _: provisional_saved.set() if status == 'searching' else None)
        final_status, final = records[-1]
        self.assertEqual(final_status, 'complete')
        self.assertEqual(final['offers'][0]['title'], 'serpapi Xtra lessive liquide')
        self.assertEqual(final['diagnostics']['kimi_status'], 'failed')
        self.assertEqual(final['diagnostics']['queries'][0]['error'], 'kimi_timeout')
        self.assertEqual(final['diagnostics']['kimi_attempt'], 1)
        self.assertEqual(len(final['diagnostics']['kimi_attempts']), 1)
        self.assertIn('Carrefour', final['message'])

    def test_provisional_failure_does_not_fail_successful_kimi(self):
        records = self.run_search(lambda *a, **k: result('kimi'), lambda *_: (_ for _ in ()).throw(failure('timeout')))
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['offers'][0]['title'], 'kimi Xtra lessive liquide')

    def test_both_failures_return_a_nonempty_localized_message(self):
        records = self.run_search(lambda *a, **k: (_ for _ in ()).throw(failure('kimi_timeout')),
                                  lambda *_: (_ for _ in ()).throw(failure('timeout')))
        status, final = records[-1]
        self.assertEqual(status, 'failed')
        self.assertEqual(final['offers'], [])
        self.assertIn('trop de temps', final['message'])

    def test_empty_kimi_result_preserves_serpapi_offers(self):
        saved = Event()
        def kimi(*a, **k):
            self.assertTrue(saved.wait(3))
            return result('kimi', offers=False)
        records = self.run_search(kimi, lambda *_: result('serpapi'),
                                  lambda status, _: saved.set() if status == 'searching' else None)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['offers'][0]['title'], 'serpapi Xtra lessive liquide')
        self.assertFalse(records[-1][1]['temporary_results'])

    def test_kimi_polling_keeps_waiting_until_150_seconds(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=149),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now)
        self.assertEqual(snapshot['status'], 'searching')
        self.assertEqual(snapshot['stage'], '15_seconds')
        self.assertTrue(snapshot['temporary_results'])

    def test_search_is_final_after_150_seconds_with_existing_offers(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=150),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now)
        self.assertEqual(snapshot['status'], 'complete')
        self.assertEqual(snapshot['stage'], 'final')
        self.assertFalse(snapshot['temporary_results'])
        self.assertNotIn('prépare', snapshot['message'])

    def test_waiting_snapshot_uses_the_current_account_language(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=30),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now, language='en')
        self.assertIn('I’m preparing more results—hang in there.', snapshot['message'])
        self.assertIn('Per use', snapshot['message'])
        self.assertEqual(snapshot['language'], 'en')

    def test_running_search_is_finalized_at_budget_and_late_result_is_ignored(self):
        released = Event()
        calls = []
        def kimi(*a, **k):
            calls.append(1)
            self.assertTrue(released.wait(3))
            return result('kimi')
        records = self.run_search(kimi, lambda *_: result('serpapi'),
            lambda status, _: released.set() if status == 'complete' else None, budget_seconds=0.05)
        self.assertEqual(len(calls), 1)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['diagnostics']['finalized_reason'], 'deadline_150_seconds')
        self.assertEqual(records[-1][1]['diagnostics']['deadline_phase'], 'search')
        self.assertEqual(records[-1][1]['offers'][0]['title'], 'serpapi Xtra lessive liquide')

    def test_serpapi_cannot_start_paid_kimi_work_after_the_shared_deadline(self):
        released, finished = Event(), Event()
        calls = []
        def temporary(*_):
            self.assertTrue(released.wait(3))
            finished.set()
            return result('serpapi')
        def kimi(*a, **k):
            calls.append(1)
            return result('kimi')
        records = self.run_search(kimi, temporary,
            lambda status, _: released.set() if status in ('complete', 'failed') else None,
            budget_seconds=0.05)
        self.assertTrue(finished.wait(3))
        self.assertEqual(calls, [])
        self.assertEqual(records[-1][1]['diagnostics']['finalized_reason'], 'deadline_150_seconds')

    def test_completed_kimi_discovery_is_kept_if_summary_misses_deadline(self):
        released = Event()
        def summary(raw, *_):
            self.assertTrue(released.wait(3))
            return {**raw, 'message': 'Late summary'}
        records = self.run_search(lambda *a, **k: result('kimi'), lambda *_: result('serpapi'),
            lambda status, _: released.set() if status == 'complete' else None,
            budget_seconds=0.05, summary=summary)
        self.assertTrue(any(status == 'summarizing' for status, _ in records))
        self.assertEqual(records[-1][1]['diagnostics']['deadline_phase'], 'summary')
        self.assertIn('kimi Xtra lessive liquide', [o['title'] for o in records[-1][1]['offers']])
        self.assertNotEqual(records[-1][1]['message'], 'Late summary')


if __name__ == '__main__':
    unittest.main()
