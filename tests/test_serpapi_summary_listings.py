"""The Oracle covers returned retailers, including incomplete listings."""
import copy
import os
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
from pilot_oracle import search_price_offers, summarize_price_offers, shopping_message_with_urls
from pilot_price_listings import collect_serpapi_listings, summary_listings, with_serpapi_listings, complete_listing_message
from pilot_price_progress import final_price_result, price_search_snapshot, _run_kimi_with_provisional
from pilot_kimi_scope import merge_price_results, result_provider
from test_kimi_provisional_prices import result, failure


def rows():
    return [
        {'title': 'XTRA liquide 63 lavages', 'source': 'Amazon.fr', 'price': 'EUR 12.60',
         'extracted_price': 12.6, 'link': 'https://www.amazon.fr/dp/TEST000001'},
        {'title': 'X-TRA liquide 38 lavages', 'source': 'Auchan', 'link': 'https://www.auchan.fr/p/xtra'},
        {'title': 'XTRA liquide Total', 'source': 'Carrefour', 'price': 'EUR 9.99',
         'extracted_price': 9.99, 'link': 'https://www.carrefour.fr/p/xtra'},
        {'title': 'Lessive liquide XTRA', 'source': 'Intermarché', 'link': 'https://www.intermarche.com/produit/xtra'},
        {'title': 'Ariel liquide 63 lavages', 'source': 'Super U', 'price': 'EUR 9.99',
         'extracted_price': 9.99, 'link': 'https://www.coursesu.com/p/ariel'},
    ]


def raw_search():
    with patch.dict(os.environ, {'SERPAPI_API_KEY': 'test'}), \
         patch('pilot_oracle.combined_shopping_results', return_value=rows()), \
         patch('pilot_oracle.enrich_product_rows', side_effect=lambda r, *a, **k: r):
        return search_price_offers('Xtra', 'en', None, 'fr')


class SerpApiListingTests(unittest.TestCase):
    def test_incomplete_major_retailers_are_retained_without_changing_comparison_schema(self):
        data = raw_search()
        self.assertEqual([o['retailer'] for o in data['offers']], ['Amazon.fr'])
        self.assertEqual({o['retailer'] for o in data['serpapi_listings']}, {'Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché'})
        self.assertIsNone(next(o for o in data['serpapi_listings'] if o['retailer'] == 'Auchan')['listed_price'])
        self.assertIsNone(next(o for o in data['serpapi_listings'] if o['retailer'] == 'Carrefour')['price_per_wash'])
        self.assertTrue(all(isinstance(o['price_per_wash'], (float, int)) for o in data['offers']))

    def test_model_cannot_omit_missing_price_retailers_from_english_or_french_summary(self):
        for language, unavailable in [('en', 'unavailable'), ('fr', 'indisponible')]:
            data = raw_search()
            with patch('pilot_oracle.oracle_copy', return_value=('- Amazon only | Pack | Use | URL', 'kimi')):
                final = summarize_price_offers(data, language, 'fr')
            self.assertEqual(sum(line.startswith('- ') for line in final['message'].splitlines()), 4)
            for name in ('Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché'):
                self.assertIn(name, final['message'])
            self.assertIn(unavailable, final['message'])
            self.assertIn('EUR **9.99**', final['message'])
            self.assertNotIn('None', final['message'])
            self.assertIn('https://www.auchan.fr/', final['message'])

    def test_waiting_summary_includes_all_serpapi_outlets_for_both_primary_providers(self):
        now = datetime.now(timezone.utc)
        for provider in ('serpapi', 'kimi'):
            for language in ('en', 'fr'):
                for temporary in (False, True):
                    data = {**raw_search(), 'primary_provider': provider, 'temporary_results': temporary,
                            'message': 'Amazon only'}
                    search = SimpleNamespace(id='search', status='summarizing',
                        created_at=now-timedelta(seconds=16), result=data)
                    snapshot = price_search_snapshot(search, now, language=language)
                    self.assertEqual(snapshot['status'], 'summarizing')
                    self.assertEqual(snapshot['summary_result_count'], 4)
                    for retailer in ('Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché'):
                        self.assertIn('**'+retailer+'**', snapshot['message'])
                    self.assertEqual(snapshot['message'].count('**Amazon.fr**'), 1)
                    self.assertNotIn('My final refined', snapshot['message'])

    def test_every_priced_listing_precedes_unpriced_even_for_an_already_covered_outlet(self):
        data = raw_search()
        full = {**data['serpapi_listings'][2], 'url': 'https://www.carrefour.fr/p/full',
                'listed_price': 'EUR 15.00', 'wash_count': 50, 'price_per_wash': 0.3,
                'comparison_available': True}
        data['serpapi_listings'].append(full)
        shown = summary_listings(data)
        positions = {o['url']: i for i, o in enumerate(shown)}
        pack_only = 'https://www.carrefour.fr/p/xtra'
        self.assertLess(positions[pack_only], positions['https://www.auchan.fr/p/xtra'])
        self.assertLess(positions[pack_only], positions['https://www.intermarche.com/produit/xtra'])
        self.assertEqual([o['price_per_wash'] for o in shown if o.get('price_per_wash') is not None], [0.2, 0.3])
        priced = [bool(o.get('listed_price')) for o in shown]
        self.assertEqual(priced, sorted(priced, reverse=True))

    def test_final_summary_preserves_priced_serpapi_listings_alongside_kimi_results(self):
        data = merge_price_results(raw_search(), result('kimi'), 'fr')
        with patch('pilot_oracle.oracle_copy', return_value=(None, 'fallback')):
            final = summarize_price_offers(data, 'en', 'fr')
        text = final['message']
        self.assertIn('EUR **9.99**', text)
        self.assertLess(text.index('**Carrefour**'), text.index('**Intermarché**'))
        self.assertEqual(text.count('**Amazon.fr**'), 1)
        self.assertLessEqual(text.count('**Auchan**'), 2)

    def test_cached_version_two_price_priority_is_updated_without_paid_calls(self):
        data = {**raw_search(), 'listing_policy_version': 2, 'message': 'Old price order'}
        with patch('agent.requests.post') as agent:
            final = complete_listing_message(data, 'en')
        agent.assert_not_called()
        self.assertEqual(final['listing_policy_version'], 4)
        self.assertLess(final['message'].index('**Carrefour**'), final['message'].index('**Auchan**'))

    def test_missing_prices_and_counts_are_never_invented_and_exclusions_stay_excluded(self):
        data = rows()
        data += [dict(data[1], title='XTRA liquide 63 lavages', price='EUR 2.00 / L'),
                 dict(data[1], title='Lot de 3 XTRA liquides 63 lavages', link='https://www.auchan.fr/p/lot'),
                 dict(data[1], title='XTRA poudre 63 lavages', link='https://www.auchan.fr/p/powder'),
                 dict(data[1], title='XTRA liquide 63 lavages', price='EUR 9.99 HT', link='https://www.auchan.fr/p/b2b')]
        listings = collect_serpapi_listings(data, 'Xtra', 'fr')
        self.assertEqual(len(listings), 4)
        self.assertNotIn('Ariel', str(listings))
        self.assertFalse(any(o['url'].endswith(('/lot', '/powder', '/b2b')) for o in listings))

    def test_all_matching_hits_are_retained_but_amazon_cannot_flood_the_message(self):
        data = rows()[:1]
        data += [dict(data[0], link='https://www.amazon.fr/dp/TEST00000'+str(i)) for i in range(2, 6)]
        listings = collect_serpapi_listings(data, 'Xtra', 'fr')
        self.assertEqual(len(listings), 5)
        final = summary_listings({'offers': [], 'serpapi_listings': listings})
        message, _ = shopping_message_with_urls(final, None, 'en')
        self.assertEqual(message.count('- '), 1)

    def test_reported_amazon_heavy_result_keeps_each_major_retailer_visible(self):
        data = rows()[:1]
        data += [dict(data[0], price='EUR '+str(20+i), extracted_price=20+i,
                      link='https://www.amazon.fr/dp/TEST0000'+str(i).zfill(2)) for i in range(2, 20)]
        for retailer, domain in [('Auchan', 'auchan.fr'), ('Carrefour', 'carrefour.fr'),
                                 ('Intermarché', 'intermarche.com'), ('Super U', 'coursesu.com')]:
            data += [{'title': 'XTRA liquide '+str(i)+' lavages', 'source': retailer,
                      'link': 'https://www.'+domain+'/p/xtra-'+str(i)} for i in (38, 41, 63)]
        listings = collect_serpapi_listings(data, 'Xtra', 'fr')
        shown = summary_listings({'country': 'fr', 'offers': [], 'serpapi_listings': listings})
        self.assertEqual(len(shown), 9)
        self.assertEqual(sum(o['retailer'] == 'Amazon.fr' for o in shown), 1)
        self.assertEqual({o['retailer'] for o in shown[:5]}, {'Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché', 'Super U'})
        for retailer in ('Auchan', 'Carrefour', 'Intermarché', 'Super U'):
            self.assertEqual(sum(o['retailer'] == retailer for o in shown), 2)

    def test_cached_tablets_and_set_of_four_are_excluded_from_the_compact_message(self):
        candidates = collect_serpapi_listings(rows(), 'Xtra', 'fr')
        # Older saved listings predate the corrected exclusion patterns.
        candidates += [dict(candidates[1], title='Lessive tablettes et doses X-tra', url='https://www.auchan.fr/p/tablettes'),
                       dict(candidates[0], title='Xtra Total - Set of 4 Liquid Detergents', url='https://www.amazon.fr/dp/SET0000001')]
        shown = summary_listings({'country': 'fr', 'offers': [], 'serpapi_listings': candidates})
        self.assertEqual(len(shown), 4)
        self.assertFalse(any('tablettes' in o['title'] or 'Set of 4' in o['title'] for o in shown))

    def test_version_one_cached_message_is_shortened_without_another_agent_call(self):
        data = raw_search()
        data['serpapi_listings'] += [dict(data['serpapi_listings'][0], url='https://www.amazon.fr/dp/TEST00000'+str(i)) for i in range(2, 6)]
        data.update(listing_policy_version=1, message='Old Amazon-heavy message')
        with patch('agent.requests.post') as agent:
            final = complete_listing_message(data, 'en')
        agent.assert_not_called()
        self.assertEqual(final['listing_policy_version'], 4)
        self.assertEqual(final['summary_result_count'], 4)
        self.assertEqual(final['message'].count('**Amazon.fr**'), 1)
        self.assertIn('**Auchan**', final['message'])
        self.assertEqual(len(final['serpapi_listings']), 8)

    def test_deadline_is_successful_with_found_listings_even_without_calculable_comparisons(self):
        data = raw_search()
        data['offers'] = []
        data['serpapi_listings'] = [o for o in data['serpapi_listings'] if o['retailer'] != 'Amazon.fr']
        status, final = final_price_result(data, 'en', 'deadline_150_seconds')
        self.assertEqual(status, 'complete')
        self.assertEqual(final['offers'], [])
        self.assertIn('Auchan', final['message'])
        self.assertIn('My final refined search is the below:', final['message'])

    def test_kimi_failure_keeps_all_serpapi_listings_in_final_message(self):
        saved = []
        with patch('pilot_price_progress._temporary_price_search', return_value=raw_search()), \
             patch('pilot_price_progress.search_price_offers', side_effect=failure('kimi_token_limit_exceeded')), \
             patch('pilot_price_progress.save_progress', side_effect=lambda key, status, payload: saved.append((status, payload))):
            from pilot_oracle import PriceSearch
            _run_kimi_with_provisional('search', PriceSearch(brand='Xtra', country='fr'), 'en', {}, {})
        self.assertEqual(saved[-1][0], 'complete')
        for name in ('Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché'):
            self.assertIn(name, saved[-1][1]['message'])

    def test_kimi_additions_preserve_serpapi_listings_and_fill_same_product_gaps(self):
        provisional = raw_search()
        discovered = result('kimi')
        discovered['offers'][0]['url'] = 'https://www.auchan.fr/p/xtra'
        combined = merge_price_results(provisional, discovered, 'fr')
        shown = summary_listings(combined)
        self.assertEqual(len(shown), 4)
        self.assertEqual(next(o for o in shown if o['retailer'] == 'Auchan')['listed_price'], 'EUR 9.99')
        self.assertEqual(result_provider(combined), 'kimi+serpapi')


class CachedSerpApiListingTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'en')

    def test_existing_saved_trace_is_recovered_and_persisted_without_new_paid_requests(self):
        data = raw_search()
        # Reproduce the deployed trace: no separate found-listing array existed.
        del data['serpapi_listings']
        data['diagnostics'] = {'provider': 'kimi', 'provisional_search': data['diagnostics'], 'kimi_status': 'failed'}
        data.update(primary_provider='kimi', language_policy_version=2, price_order_policy_version=1,
                    message='Amazon only')
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id, created_at=datetime.now(timezone.utc),
                                   status='complete', result=data))
        with patch('pilot.translate_price_search') as paid, patch('agent.requests.post') as agent:
            first = self.client.get('/pilot/prices/'+key, headers=self.headers)
            second = self.client.get('/pilot/prices/'+key, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['message'], second.json()['message'])
        for name in ('Amazon.fr', 'Auchan', 'Carrefour', 'Intermarché'):
            self.assertIn(name, first.json()['message'])
        paid.assert_not_called()
        agent.assert_not_called()
        with SessionLocal() as db:
            stored = db.get(PilotPriceSearch, key).result
            self.assertEqual(stored['listing_policy_version'], 4)
            self.assertEqual(len(stored['serpapi_listings']), 4)

    def test_existing_click_endpoint_accepts_a_displayed_incomplete_listing_with_account_isolation(self):
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=self.user_id, created_at=datetime.now(timezone.utc),
                                   status='complete', result=raw_search()))
        body = {'request_id': str(uuid4()), 'search_id': key,
                'offer_url': 'https://www.auchan.fr/', 'action': 'click'}
        response = self.client.post('/pilot/prices/preferences', headers=self.headers, json=body)
        self.assertEqual(response.status_code, 204, response.text)
        repeated = self.client.post('/pilot/prices/preferences', headers=self.headers, json=body)
        self.assertEqual(repeated.status_code, 204, repeated.text)
        _, other = surveys.SurveyTests.account(self, 'en')
        body['request_id'] = str(uuid4())
        denied = self.client.post('/pilot/prices/preferences', headers=other, json=body)
        self.assertEqual(denied.status_code, 404, denied.text)


if __name__ == '__main__':
    unittest.main()
