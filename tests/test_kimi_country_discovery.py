"""Country-led broad discovery never changes or evicts the SerpApi selection."""
import copy
import json
import os
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch

import test_pilot_surveys  # Isolated SQLite before application imports.
from fastapi import HTTPException
from agent import KimiSearchError
from pilot_kimi_country import country_price_search, retailer_targets, safe_retailer_url
from pilot_kimi_scope import COUNTRY_DISCOVERY_POLICY, country_search_context, merge_price_results, result_provider
from pilot_oracle import PriceSearch, collect_serpapi_listings, search_price_offers, shopping_message_with_urls
from pilot_price_budget import AgentCallAudit, price_agent_budget
from pilot_price_listings import summary_listings
from pilot_price_progress import _run_kimi_with_provisional, final_price_result
from test_kimi_provisional_prices import result as existing_result


def plan(*names):
    sites = {'Carrefour': 'https://www.carrefour.fr/', 'Auchan': 'https://www.auchan.fr/',
             'Metro': 'https://www.metro.ca/', 'Bazar Nouveau': 'https://bazarnouveau.fr/'}
    return {'retailers': [{'retailer': name, 'website': sites[name]} for name in names]}


def offer(title='Xtra liquid detergent', suffix='xtra', **changes):
    return {'product_title': title, 'product_url': 'https://www.carrefour.fr/p/' + suffix,
            'pack_price': None, 'currency': None, 'wash_count': None, **changes}


def findings(*offers):
    return {'web_search_performed': True, 'offers': list(offers)}


class CountryDiscoveryTests(unittest.TestCase):
    def run_discovery(self, response=None, *, country='fr', brand='Xtra', targets=None, callback=None):
        calls = []
        def agent(payload):
            calls.append(copy.deepcopy(payload))
            if payload['task'] == 'country_retailers':
                return targets if targets is not None else plan('Carrefour')
            return response if response is not None else findings(offer())
        with patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent), \
             patch('requests.get', side_effect=AssertionError('No hidden SerpApi or product-page calls')), \
             patch('pilot_oracle.select_price_offers', side_effect=AssertionError('Kimi must not use SerpApi eligibility rules')):
            data = search_price_offers(brand, 'fr', 'ignored city', country, postal_code='80000', provider='kimi',
                                      search_context=country_search_context(country), on_partial=callback)
        return data, calls

    def test_country_and_brand_from_primio_drive_a_dynamic_retailer_plan(self):
        data, calls = self.run_discovery(findings(offer('Gain capsules lot de 3', product_url='https://www.metro.ca/p/gain',
                                                    matched_brand='Gain', brand_match='closest')),
                                         country='ca', brand='Tide', targets=plan('Metro'))
        self.assertEqual(calls[0], {'task': 'country_retailers', 'country': 'ca', 'country_name': 'Canada'})
        self.assertEqual(calls[1]['brand'], 'Tide')
        self.assertEqual(calls[1]['retailer'], 'Metro')
        self.assertNotIn('80000', str(calls))
        self.assertNotIn('ignored city', str(calls))
        self.assertEqual(data['kimi_listings'][0]['title'], 'Gain capsules lot de 3')
        self.assertEqual(data['kimi_listings'][0]['brand_match'], 'closest')
        self.assertEqual(len(summary_listings(data)), 1)

    def test_missing_prices_and_counts_multipacks_powder_capsules_and_closest_brands_survive(self):
        for title in ('Xtra lot de 3 bouteilles', 'Xtra poudre 2 kg', 'Dash capsules 44 lavages'):
            with self.subTest(title=title):
                data, _ = self.run_discovery(findings(offer(title, matched_brand='Dash', brand_match='closest')))
                listing = summary_listings(data)[0]
                self.assertEqual(listing['title'], title)
                self.assertIsNone(listing['listed_price'])
                self.assertIsNone(listing['price_per_wash'])
                self.assertEqual(data['offers'], [])  # Existing numeric comparison array stays numeric.

    def test_pack_prices_are_indicative_and_volume_never_creates_a_wash_count(self):
        data, _ = self.run_discovery(findings(offer('Xtra 1.5 L', pack_price='10,09', currency='EUR')))
        listing = summary_listings(data)[0]
        self.assertEqual(listing['listed_price'], 'EUR 10.09')
        self.assertEqual(listing['price_status'], 'indicative')
        self.assertIsNone(listing['wash_count'])
        self.assertIsNone(listing['price_per_wash'])

    def test_two_missing_product_urls_keep_two_distinct_products_with_official_homepage_links(self):
        data, _ = self.run_discovery(findings(offer('Xtra liquid', product_url=None),
                                             offer('Xtra capsules', product_url=None),
                                             offer('Xtra powder', product_url=None)))
        self.assertEqual(len(data['kimi_listings']), 2)
        self.assertEqual(len(summary_listings(data)), 2)
        self.assertEqual({o['url_kind'] for o in data['kimi_listings']}, {'outlet_homepage'})
        self.assertEqual({o['url'] for o in data['kimi_listings']}, {'https://www.carrefour.fr/'})

    def test_dynamic_targets_are_not_limited_to_the_static_serpapi_registry(self):
        data, calls = self.run_discovery(findings(offer(product_url='https://bazarnouveau.fr/p/xtra')),
                                         targets=plan('Bazar Nouveau'))
        self.assertEqual(calls[1]['retailer'], 'Bazar Nouveau')
        self.assertEqual(summary_listings(data)[0]['retailer'], 'Bazar Nouveau')

    def test_invalid_or_foreign_targets_do_not_turn_into_fake_official_links(self):
        rows = {'retailers': [
            {'retailer': 'Carrefour', 'website': 'https://auchan.fr/'},
            {'retailer': 'Amazon.fr', 'website': 'https://amazon.fr/'},
            {'retailer': 'Search', 'website': 'https://google.com/search?q=xtra'},
            {'retailer': 'Private', 'website': 'http://127.0.0.1/'},
            {'retailer': 'Broken', 'website': 'javascript:alert(1)'},
            *plan('Carrefour')['retailers'], *plan('Carrefour')['retailers']]}
        self.assertEqual([o['retailer'] for o in retailer_targets(rows, 'fr')], ['Carrefour'])
        self.assertIsNone(safe_retailer_url('https://user:password@shop.fr/'))
        data, _ = self.run_discovery(findings(offer(country='us')))
        self.assertEqual(data['kimi_listings'], [])
        self.assertEqual(data['diagnostics']['candidates'][0]['reason'], 'country_conflict')

    def test_outlet_aliases_cannot_trigger_multiple_two_offer_lookups_and_planning_is_bounded(self):
        rows = {'retailers': [{'retailer': 'Super U', 'website': 'https://www.coursesu.com/'},
                              {'retailer': 'Hyper U', 'website': 'https://www.magasins-u.com/'}]}
        self.assertEqual(len(retailer_targets(rows, 'fr')), 1)
        rows = {'retailers': [{'retailer': 'Chain '+str(i), 'website': 'https://chain'+str(i)+'.example/'} for i in range(20)]}
        self.assertEqual(len(retailer_targets(rows, 'ca')), 8)

    def test_an_outlet_failure_does_not_remove_another_outlets_findings(self):
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan')
            if payload['retailer'] == 'Auchan':
                raise KimiSearchError('kimi_upstream_http_error', upstream_status=504)
            return findings(offer())
        with patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent):
            data = country_price_search('Xtra', 'en', 'fr')
        self.assertEqual([o['retailer'] for o in summary_listings(data)], ['Carrefour'])
        failure = next(q for q in data['diagnostics']['queries'] if q['source'] == 'Auchan')
        self.assertEqual(failure['upstream_status'], 504)

    def test_partial_results_are_published_before_other_outlets_finish_and_snapshots_are_independent(self):
        release = Event()
        snapshots = []
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan')
            if payload['retailer'] == 'Auchan':
                self.assertTrue(release.wait(2))
                return findings(offer('Xtra powder', product_url='https://www.auchan.fr/p/xtra'))
            return findings(offer())
        def published(data):
            snapshots.append(data)
            if data['kimi_listings']:
                release.set()
        with patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent):
            final = country_price_search('Xtra', 'en', 'fr', on_partial=published)
        self.assertEqual(snapshots[0]['kimi_listings'], [])
        self.assertEqual(len(next(s for s in snapshots if s['kimi_listings'])['kimi_listings']), 1)
        self.assertEqual(len(final['kimi_listings']), 2)

    def test_deadline_keeps_completed_findings_and_never_publishes_late_results(self):
        release = Event()
        snapshots = []
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan')
            if payload['retailer'] == 'Auchan':
                release.wait(2)
                return findings(offer('Late Xtra', product_url='https://www.auchan.fr/p/xtra'))
            return findings(offer())
        try:
            with patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent), \
                 price_agent_budget(monotonic()+0.1, 'search', AgentCallAudit()):
                data = country_price_search('Xtra', 'en', 'fr', on_partial=snapshots.append)
            self.assertEqual(len(data['kimi_listings']), 1)
            self.assertEqual(data['diagnostics']['search_phase'], 'partial_deadline')
            count = len(snapshots)
        finally:
            release.set()
        self.assertEqual(len(snapshots), count)

    def test_permanent_provider_errors_stop_queued_calls_without_retries(self):
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan', 'Metro', 'Bazar Nouveau')
            raise KimiSearchError('kimi_token_limit_exceeded', upstream_status=402)
        with patch('pilot_kimi_country.RETAILER_WORKERS', 1), \
             patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent) as call:
            with self.assertRaises(HTTPException):
                country_price_search('Xtra', 'en', 'fr')
        self.assertEqual(call.call_count, 2)  # One plan, one failed product call.

    def test_native_call_audit_separates_planning_from_each_retailer_and_keeps_remaining_budget(self):
        def transport(url, **kwargs):
            supplied = json.loads(kwargs['json']['message'].split('BACKEND_DATA:\n', 1)[1])
            data = plan('Carrefour') if supplied['task'] == 'country_retailers' else findings(offer())
            response = Mock(status_code=200)
            response.json.return_value = {'message': json.dumps(data), 'finish_reason': 'stop'}
            return response
        audit = AgentCallAudit()
        env = {'HOSTMAN_KIMI_SEARCH_ACCESS_ID': 'test-agent', 'HOSTMAN_KIMI_SEARCH_BEARER_TOKEN': 'test-secret'}
        with patch.dict(os.environ, env), patch('requests.post', side_effect=transport) as post, \
             price_agent_budget(monotonic()+5, 'search', audit):
            data = country_price_search('Xtra', 'en', 'fr')
        self.assertEqual(len(data['kimi_listings']), 1)
        self.assertEqual(post.call_count, 2)
        self.assertEqual([c['phase'] for c in audit.snapshot()], ['retailer_discovery', 'retailer:Carrefour'])
        self.assertTrue(all(c['http_status'] == 200 and not c['usage_reported'] for c in audit.snapshot()))
        for call in post.call_args_list:
            self.assertLessEqual(sum(call.kwargs['timeout']), 5.1)
        self.assertNotIn('test-secret', json.dumps(data))

    def test_no_static_fallback_or_product_calls_when_the_country_plan_fails(self):
        with patch('pilot_kimi_country.call_kimi_country_agent', return_value={'message': 'No plan'}) as agent:
            with self.assertRaises(HTTPException) as caught:
                country_price_search('Xtra', 'en', 'fr')
        agent.assert_called_once()
        self.assertEqual(caught.exception.diagnostics['retailer_plan_status'], 'failed')

    def test_renderer_keeps_returned_names_formats_prices_and_localizes_alternative_labels(self):
        data, _ = self.run_discovery(findings(offer('Dash capsules lot de 3', pack_price=12.99, currency='EUR',
                                                    matched_brand='Dash', brand_match='closest')))
        for language, label in (('en', 'alternative brand'), ('fr', 'marque alternative')):
            message, _ = shopping_message_with_urls(summary_listings(data), '- Invented replacement | x | x | x', language)
            self.assertIn('Dash capsules lot de 3', message)
            self.assertIn(label, message)
            self.assertNotIn('Invented', message)
            self.assertIn('**12.99**', message)
            self.assertIn('https://www.carrefour.fr/', message)


class CountryMergeTests(unittest.TestCase):
    def broad(self, rows):
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour')
            return findings(*rows)
        with patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent):
            return country_price_search('Xtra', 'en', 'fr')

    def test_serpapi_filters_remain_strict_while_kimi_accepts_the_same_formats(self):
        rows = [{'source': 'Carrefour', 'title': title, 'link': 'https://www.carrefour.fr/p/' + str(i)}
                for i, title in enumerate(('Xtra poudre', 'Xtra capsules', 'Xtra lot de 3 bouteilles', 'Dash liquid detergent'))]
        self.assertEqual(collect_serpapi_listings(rows, 'Xtra', 'fr'), [])
        for row in rows:
            self.assertEqual(len(self.broad([offer(row['title'])])['kimi_listings']), 1)

    def test_serpapi_entries_are_preserved_even_if_kimi_has_cheaper_or_more_complete_choices(self):
        temporary = existing_result('serpapi')
        temporary['offers'].append({**temporary['offers'][0], 'url': 'https://www.carrefour.fr/p/second', 'price_per_wash': 0.3})
        original = copy.deepcopy(temporary)
        broad = self.broad([offer('Xtra capsules cheapest', suffix='new', pack_price=0.99, currency='EUR'),
                            offer('Dash multipack', suffix='new2')])
        combined = merge_price_results(temporary, broad, 'fr')
        displayed = summary_listings(combined)
        self.assertEqual({o['url'] for o in displayed}, {o['url'] for o in temporary['offers']})
        self.assertEqual(temporary, original)
        self.assertEqual(combined['offers'], original['offers'])
        self.assertEqual(len(combined['kimi_listings']), 2)  # Full Kimi findings remain stored.

    def test_duplicate_enrichment_fills_missing_data_without_overwriting_serpapi_prices(self):
        temporary = existing_result('serpapi', offers=False)
        temporary['serpapi_listings'] = [{**existing_result('serpapi')['offers'][0],
                                          'listed_price': None, 'price_per_wash': None, 'wash_count': None}]
        original = copy.deepcopy(temporary)
        broad = self.broad([offer(suffix='xtra', pack_price=10.09, currency='EUR')])
        combined = merge_price_results(temporary, broad, 'fr')
        self.assertEqual(summary_listings(combined)[0]['listed_price'], 'EUR 10.09')
        self.assertEqual(result_provider(combined), 'kimi+serpapi')
        self.assertEqual(temporary, original)
        temporary['serpapi_listings'][0]['listed_price'] = 'EUR 9.99'
        broad['kimi_listings'][0].update(wash_count=63, price_per_wash=0.1602)
        combined = merge_price_results(temporary, broad, 'fr')
        self.assertEqual(summary_listings(combined)[0]['listed_price'], 'EUR 9.99')
        self.assertIsNone(summary_listings(combined)[0]['price_per_wash'])
        temporary['serpapi_listings'][0].update(listed_price=None, wash_count=44)
        combined = merge_price_results(temporary, broad, 'fr')
        self.assertEqual(summary_listings(combined)[0]['price_per_wash'], round(10.09/44, 4))

    def test_partial_deadline_finalization_keeps_serpapi_and_kimi_in_the_same_message(self):
        temporary = existing_result('serpapi')
        temporary['offers'][0].update(retailer='Auchan', url='https://www.auchan.fr/p/xtra', outlet_url='https://www.auchan.fr/')
        broad = self.broad([offer('Dash capsules lot de 3')])
        combined = merge_price_results(temporary, broad, 'fr')
        status, final = final_price_result(combined, 'en', 'deadline_150_seconds')
        self.assertEqual(status, 'complete')
        self.assertIn('Auchan', final['message'])
        self.assertIn('Dash capsules lot de 3', final['message'])
        self.assertIn('My final refined search is the below:', final['message'])
        self.assertEqual(result_provider(combined), 'kimi+serpapi')


class CountryWorkerTests(unittest.TestCase):
    def test_same_worker_publishes_serpapi_before_planning_then_keeps_every_serpapi_item_without_a_summary_call(self):
        temporary = existing_result('serpapi')
        original = copy.deepcopy(temporary)
        records, calls = [], []
        def agent(payload):
            calls.append(copy.deepcopy(payload))
            self.assertTrue(records)
            self.assertTrue(records[0][1]['temporary_results'])
            self.assertEqual(records[0][1]['diagnostics']['active_result_provider'], 'serpapi')
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan')
            site = payload['website']
            return findings(offer('Dash capsules lot de 3', product_url=site+'p/capsules', brand_match='closest'),
                            offer('Xtra poudre', product_url=site+'p/powder'))
        with patch('pilot_price_progress._temporary_price_search', return_value=temporary), \
             patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent), \
             patch('pilot_price_progress.summarize_price_offers', side_effect=AssertionError('No extra summary call')), \
             patch('pilot_price_progress.save_progress', side_effect=lambda _, status, data: records.append((status, copy.deepcopy(data)))):
            _run_kimi_with_provisional('test', PriceSearch(brand='Xtra', country='fr'), 'fr', {}, {'selected_provider': 'kimi'})
        status, final = records[-1]
        self.assertEqual(status, 'complete')
        self.assertEqual(final['summary_mode'], 'returned_search_findings')
        self.assertEqual(final['diagnostics']['active_result_provider'], 'kimi+serpapi')
        self.assertIn('serpapi Xtra lessive liquide', final['message'])
        self.assertIn('Dash capsules lot de 3', final['message'])
        self.assertIn('Xtra poudre', final['message'])
        self.assertEqual(temporary, original)
        self.assertEqual(len(calls), 3)  # Plan plus two independently scoped retailer lookups.
        self.assertEqual(final['offers'], original['offers'])

    def test_partial_kimi_findings_survive_the_outer_deadline_and_late_results_do_not_write(self):
        release = Event()
        records = []
        def agent(payload):
            if payload['task'] == 'country_retailers':
                return plan('Carrefour', 'Auchan')
            if payload['retailer'] == 'Auchan':
                release.wait(2)
                return findings(offer('Late powder', product_url='https://www.auchan.fr/p/late'))
            return findings(offer('Kimi capsules', suffix='capsules'))
        def save(_, status, data):
            records.append((status, copy.deepcopy(data)))
            if status in ('complete', 'failed'):
                release.set()
        try:
            with patch('pilot_price_progress._temporary_price_search', return_value=existing_result('serpapi')), \
                 patch('pilot_kimi_country.call_kimi_country_agent', side_effect=agent), \
                 patch('pilot_price_progress.save_progress', side_effect=save):
                _run_kimi_with_provisional('test', PriceSearch(brand='Xtra', country='fr'), 'en', {}, {}, budget_seconds=0.1)
            status, final = records[-1]
            self.assertEqual(status, 'complete')
            self.assertIn('Kimi capsules', final['message'])
            self.assertIn('serpapi Xtra lessive liquide', final['message'])
            self.assertNotIn('Late powder', final['message'])
            self.assertEqual(sum(status in ('complete', 'failed') for status, _ in records), 1)
        finally:
            release.set()


if __name__ == '__main__':
    unittest.main()
