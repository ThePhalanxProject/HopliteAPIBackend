"""Concurrent provisional publication and final replacement use one writer."""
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
    return {'reference_brand': 'Xtra', 'country': 'fr', 'language': 'fr', 'location': 'France',
            'message': provider + ' offers', 'message_source': 'fallback',
            'diagnostics': {'provider': provider, 'queries': [{'source': provider, 'status': 'complete'}], 'candidates': []},
            'offers': [{'title': provider + ' Xtra lessive liquide', 'retailer': 'Carrefour',
                        'listed_price': 'EUR 9.99', 'price_per_wash': 0.1586, 'currency': '€', 'wash_count': 63,
                        'url': 'https://www.carrefour.fr/p/xtra', 'outlet_url': 'https://www.carrefour.fr/'}] if offers else []}


def failure(code):
    exc = HTTPException(502, 'safe failure')
    exc.diagnostics = {'provider': 'kimi', 'queries': [{'error': code, 'engine': 'hostman_agent_web_search'}]}
    return exc


class KimiProvisionalTests(unittest.TestCase):
    def test_temporary_formatter_has_no_additional_agent_or_homepage_requests(self):
        raw = result('serpapi')
        raw['offers'].append({**raw['offers'][0], 'title': 'Unresolved outlet', 'outlet_url': None})
        with patch('pilot_price_progress.search_price_offers', return_value=raw), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=AssertionError('No Kimi summary')), \
             patch('pilot_oracle.find_official_outlet', side_effect=AssertionError('No extra homepage lookup')):
            data = _temporary_price_search(PriceSearch(brand='Xtra', country='fr'), 'fr', {})
        self.assertEqual(len(data['offers']), 1)
        self.assertIn('Je prépare d’autres résultats', data['message'])
        self.assertIn('https://www.carrefour.fr/', data['message'])

    def run_search(self, kimi, temporary, on_save=None):
        records = []
        def save(search_id, status, payload):
            records.append((status, copy.deepcopy(payload)))
            if on_save:
                on_save(status, payload)
        with patch('pilot_price_progress.search_price_offers', side_effect=kimi), \
             patch('pilot_price_progress.KIMI_RETRY_DELAYS', (0, 0, 0)), \
             patch('pilot_price_progress._temporary_price_search', side_effect=temporary), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=lambda r, *_: {**r, 'message': 'Kimi final'}), \
             patch('pilot_price_progress.save_progress', side_effect=save):
            _run_kimi_with_provisional('search', PriceSearch(brand='Xtra', country='fr'), 'fr', {},
                                       {'selected_provider': 'kimi', 'reason': 'default_test_account'})
        return records

    def test_retry_stays_open_if_serpapi_arrives_after_the_first_kimi_error(self):
        retry_started, provisional_saved = Event(), Event()
        calls = []
        def kimi(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise failure('kimi_timeout')
            retry_started.set()
            self.assertTrue(provisional_saved.wait(3))
            return result('kimi')
        def temporary(*_):
            self.assertTrue(retry_started.wait(3))
            return result('serpapi')
        def saved(status, payload):
            if status == 'searching' and payload.get('offers'):
                self.assertIn('Je prépare d’autres résultats', payload['message'])
                provisional_saved.set()
        records = self.run_search(kimi, temporary, saved)
        self.assertEqual(len(calls), 2)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['diagnostics']['active_result_provider'], 'kimi')
        self.assertEqual(records[-1][1]['diagnostics']['kimi_attempt'], 2)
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

    def test_retry_uses_the_nested_provider_status_for_wrapped_hostman_400(self):
        from pilot_price_progress import _retryable_kimi_error
        for status, expected in ((400, False), (502, True), (503, True)):
            exc = failure('kimi_upstream_http_error')
            exc.diagnostics['queries'][0].update(upstream_status=400, provider_status=status)
            self.assertEqual(_retryable_kimi_error(exc), expected)

    def test_waiting_message_has_requested_english_and_saved_french_text(self):
        from pilot_price_progress import kimi_waiting_message
        self.assertEqual(kimi_waiting_message('en'), 'I’m preparing more results—hang in there.')
        self.assertEqual(kimi_waiting_message('fr'), 'Je prépare d’autres résultats, encore un peu de patience.')

    def test_serpapi_publishes_while_kimi_waits_then_is_replaced_not_merged(self):
        provisional_saved = Event()
        def kimi(*args, **kwargs):
            self.assertTrue(provisional_saved.wait(3), 'Kimi must not block provisional publication')
            return result('kimi')
        def saved(status, payload):
            if status == 'searching' and payload.get('temporary_results'):
                provisional_saved.set()
        records = self.run_search(kimi, lambda *_: result('serpapi'), saved)
        self.assertEqual([status for status, _ in records], ['searching', 'complete'])
        temporary, final = [payload for _, payload in records]
        self.assertTrue(temporary['temporary_results'])
        self.assertEqual(temporary['diagnostics']['active_result_provider'], 'serpapi')
        self.assertEqual(temporary['primary_provider'], 'kimi')
        self.assertFalse(final['temporary_results'])
        self.assertEqual(final['diagnostics']['active_result_provider'], 'kimi')
        self.assertEqual([o['title'] for o in final['offers']], ['kimi Xtra lessive liquide'])

    def test_late_serpapi_result_cannot_overwrite_kimi_final(self):
        final_saved, temporary_finished, temporary_started = Event(), Event(), Event()
        def temporary(*_):
            temporary_started.set()
            self.assertTrue(final_saved.wait(3))
            temporary_finished.set()
            return result('serpapi')
        def kimi(*a, **k):
            self.assertTrue(temporary_started.wait(3))
            return result('kimi')
        records = self.run_search(kimi, temporary,
                                  lambda status, _: final_saved.set() if status == 'complete' else None)
        self.assertTrue(temporary_finished.wait(3))
        self.assertEqual([status for status, _ in records], ['complete'])
        self.assertEqual(records[0][1]['diagnostics']['active_result_provider'], 'kimi')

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
        self.assertEqual(final['diagnostics']['kimi_attempt'], 3)
        self.assertEqual(len(final['diagnostics']['kimi_attempts']), 3)
        self.assertIn('offres disponibles', final['message'])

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

    def test_final_empty_kimi_result_replaces_provisional_offers(self):
        saved = Event()
        def kimi(*a, **k):
            self.assertTrue(saved.wait(3))
            return result('kimi', offers=False)
        records = self.run_search(kimi, lambda *_: result('serpapi'),
                                  lambda status, _: saved.set() if status == 'searching' else None)
        self.assertEqual(records[-1][0], 'complete')
        self.assertEqual(records[-1][1]['offers'], [])
        self.assertFalse(records[-1][1]['temporary_results'])

    def test_kimi_polling_keeps_waiting_beyond_old_two_minute_cutoff(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=150),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now)
        self.assertEqual(snapshot['status'], 'searching')
        self.assertEqual(snapshot['stage'], '15_seconds')
        self.assertTrue(snapshot['temporary_results'])

    def test_retrying_search_keeps_polling_after_the_old_ten_minute_guard(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=750),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now)
        self.assertEqual(snapshot['status'], 'searching')
        self.assertNotEqual(snapshot['stage'], 'final')

    def test_waiting_snapshot_uses_the_current_account_language(self):
        now = datetime.now(timezone.utc)
        search = SimpleNamespace(id='search', created_at=now-timedelta(seconds=30),
                                 status='searching', result={**result('serpapi'), 'primary_provider': 'kimi', 'temporary_results': True})
        snapshot = price_search_snapshot(search, now, language='en')
        self.assertIn('I’m preparing more results—hang in there.', snapshot['message'])
        self.assertIn('Per use', snapshot['message'])
        self.assertEqual(snapshot['language'], 'en')


if __name__ == '__main__':
    unittest.main()
