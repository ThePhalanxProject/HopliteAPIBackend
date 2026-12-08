"""Complementary discovery skips covered chains and safely reuses account-local links."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import test_pilot_surveys as surveys
from database import Base, SessionLocal, engine
from fastapi.testclient import TestClient
from main import app
from models import PilotPriceSearch
from pilot_kimi_scope import focused_search_context, latest_search_seed, merge_price_results, result_provider
from pilot_oracle import PriceSearch, RETAIL_CHAINS, retailer_domains, search_price_offers
from pilot_price_progress import run_price_search
from test_kimi_search import CARREFOUR, discovery, offer
from test_kimi_provisional_prices import result


def normalized(retailer, url, price=0.15, **changes):
    value = {**result('serpapi')['offers'][0], 'retailer': retailer, 'url': url,
             'outlet_url': 'https://'+retailer_domains(retailer, 'fr')[0]+'/'
                           if retailer_domains(retailer, 'fr') else 'https://other.example/',
             'price_per_wash': price}
    value.update(changes)
    return value


class KimiScopeTests(unittest.TestCase):
    def test_targets_follow_country_list_and_never_include_amazon(self):
        for country in ('fr', 'us', 'ae', 'sa'):
            context = focused_search_context(country)
            self.assertEqual([t['retailer'] for t in context['retailer_targets']], list(RETAIL_CHAINS[country]))
            self.assertIn('Amazon', context['excluded_retailers'])
        self.assertNotEqual(focused_search_context('fr')['retailer_targets'], focused_search_context('us')['retailer_targets'])

    def test_only_verified_current_offers_cover_a_chain_and_aliases_count(self):
        current = [normalized('Carrefour Drive', CARREFOUR),
                   normalized('Auchan', 'https://auchan.evil.example/p/xtra'),
                   normalized('Amazon.fr', 'https://www.amazon.fr/dp/TEST000001')]
        context = focused_search_context('fr', current)
        targets = [t['retailer'] for t in context['retailer_targets']]
        self.assertNotIn('Carrefour', targets)
        self.assertNotIn('Amazon', targets)
        self.assertIn('Auchan', targets)
        self.assertEqual(context['excluded_retailers'], ['Amazon', 'Carrefour'])

    def test_previous_search_supplies_official_target_links_without_prices_or_history(self):
        previous = {'search_id': 'prior', 'created_at': '2026-12-07T12:00:00+00:00', 'offers': [
            normalized('Carrefour', CARREFOUR, listed_price='EUR 0.01'),
            normalized('Monoprix', 'https://courses.monoprix.fr/products/xtra'),
            normalized('Auchan', 'https://auchan.evil.example/p/xtra'),
            normalized('Amazon.fr', 'https://www.amazon.fr/dp/TEST000001'),
        ], 'email': 'must-not-be-sent', 'message': 'must-not-be-sent'}
        context = focused_search_context('fr', [previous['offers'][1]], previous)
        self.assertEqual(context['previous_search']['seed_products'], [{'retailer': 'Carrefour', 'product_url': CARREFOUR}])
        self.assertNotIn('listed_price', str(context))
        self.assertNotIn('0.01', str(context))
        self.assertNotIn('must-not-be-sent', str(context))

    def test_agent_cannot_add_amazon_unknown_or_already_covered_retailers(self):
        context = focused_search_context('fr', [normalized('Carrefour', CARREFOUR)])
        items = [offer(), offer('Amazon.fr', link='https://www.amazon.fr/dp/TEST000001'),
                 offer('ShopExample', link='https://shopexample.fr/p/xtra')]
        with patch('pilot_kimi_search.call_kimi_search_agent', return_value=discovery(items)) as agent:
            data = search_price_offers('Xtra', 'fr', 'ignored', 'fr', provider='kimi', search_context=context)
        self.assertEqual(data['offers'], [])
        self.assertEqual({c['reason'] for c in data['diagnostics']['candidates']}, {'outside_requested_retailers'})
        self.assertNotIn('Carrefour', [t['retailer'] for t in agent.call_args.args[0]['retailer_targets']])

    def test_no_paid_discovery_when_all_chains_covered_or_no_list_exists(self):
        for country, current in [('xx', []), ('fr', [normalized(c, 'https://'+retailer_domains(c, 'fr')[0]+'/p/xtra') for c in RETAIL_CHAINS['fr']])]:
            context = focused_search_context(country, current)
            with patch('pilot_kimi_search.call_kimi_search_agent') as agent:
                data = search_price_offers('Xtra', 'en', '', country, provider='kimi', search_context=context)
            agent.assert_not_called()
            self.assertTrue(data['diagnostics']['discovery_skipped'])
            self.assertEqual(data['diagnostics']['queries'][0]['reason'], 'no_uncovered_major_retailers')

    def test_seed_link_still_requires_fresh_price_and_wash_evidence(self):
        context = focused_search_context('fr', previous_search={
            'search_id': 'prior', 'created_at': '2026-12-06T12:00:00+00:00',
            'offers': [normalized('Carrefour', CARREFOUR, listed_price='EUR 999.00')]})
        with patch('pilot_kimi_search.call_kimi_search_agent', return_value=discovery()) as agent:
            data = search_price_offers('Xtra', 'fr', '', 'fr', provider='kimi', search_context=context)
        self.assertEqual(data['offers'][0]['listed_price'], 'EUR 9.99')
        self.assertNotIn('999.00', str(agent.call_args))
        with patch('pilot_kimi_search.call_kimi_search_agent', return_value=discovery([offer(price_evidence=None)])):
            invalid = search_price_offers('Xtra', 'fr', '', 'fr', provider='kimi', search_context=context)
        self.assertEqual(invalid['offers'], [])

    def test_combined_selection_preserves_amazon_deduplicates_and_sorts_with_outlet_caps(self):
        provisional = result('serpapi')
        provisional['offers'] += [normalized('Amazon.fr', 'https://www.amazon.fr/dp/TEST000001', 0.11),
                                  normalized('Amazon.fr', 'https://www.amazon.fr/dp/TEST000002', 0.22)]
        original = copy.deepcopy(provisional)
        discovered = result('kimi')
        discovered['offers'] += [copy.deepcopy(provisional['offers'][0]),
                                normalized('Auchan', 'https://www.auchan.fr/p/xtra-2', 0.09),
                                normalized('Auchan', 'https://www.auchan.fr/p/xtra-3', 0.25)]
        data = merge_price_results(provisional, discovered, 'fr')
        self.assertEqual(provisional, original)
        self.assertEqual(sum(o['retailer'] == 'Amazon.fr' for o in data['offers']), 1)
        self.assertEqual(sum(o['retailer'] == 'Auchan' for o in data['offers']), 2)
        self.assertEqual(sum(o['retailer'] == 'Carrefour' for o in data['offers']), 1)
        self.assertEqual([o['price_per_wash'] for o in data['offers']], sorted(o['price_per_wash'] for o in data['offers']))
        self.assertEqual(result_provider(data), 'kimi+serpapi')
        self.assertIn('duplicate', [c['reason'] for c in data['diagnostics']['combined_selection']['candidates']])

    def test_kimi_cannot_remove_current_serpapi_outlets_or_change_their_currency(self):
        provisional = result('serpapi')
        provisional['offers'] += [normalized('Local Shop '+str(i), 'https://local'+str(i)+'.example/p/xtra', 0.1+i/100,
                                             outlet_url='https://local'+str(i)+'.example/') for i in range(8)]
        discovered = result('kimi')
        discovered['offers'] += [normalized('Auchan', 'https://www.auchan.fr/p/usd-'+str(i), 0.2, currency='US$') for i in range(12)]
        data = merge_price_results(provisional, discovered, 'fr')
        retained = {o['url'] for o in data['offers']}
        self.assertTrue({o['url'] for o in provisional['offers']} <= retained)
        self.assertEqual({o['currency'] for o in data['offers']}, {'€'})


class KimiSeedAccountTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.client = TestClient(app)
        self.user_id, self.headers = surveys.SurveyTests.account(self, 'fr')
        self.other_id, _ = surveys.SurveyTests.account(self, 'fr')

    def add_search(self, user_id=None, country='fr', brand='Xtra', status='complete', age=0, offers=None):
        key = str(uuid4())
        with SessionLocal.begin() as db:
            db.add(PilotPriceSearch(id=key, user_id=user_id or self.user_id, status=status,
                created_at=datetime.now(timezone.utc)-timedelta(seconds=age),
                result={**result('serpapi'), 'country': country, 'reference_brand': brand,
                        'offers': offers if offers is not None else result('serpapi')['offers']}))
        return key

    def test_latest_seed_is_scoped_by_account_brand_country_and_completed_status(self):
        expected = self.add_search(age=30, brand='X-TRA')
        self.add_search(age=60)
        self.add_search(user_id=self.other_id)
        self.add_search(country='us')
        self.add_search(brand='Ariel')
        self.add_search(status='failed')
        current = self.add_search(status='searching')
        with SessionLocal() as db:
            seed = latest_search_seed(db, self.user_id, current, 'Xtra', 'fr')
        self.assertEqual(seed['search_id'], expected)

    def test_worker_passes_previous_links_and_keeps_current_serpapi_coverage(self):
        prior = self.add_search(age=60)
        current = self.add_search(status='searching', offers=[])
        temporary = result('serpapi')
        temporary['offers'] = [normalized('Monoprix', 'https://courses.monoprix.fr/products/xtra')]
        def country_agent(payload):
            if payload['task'] == 'country_retailers':
                return {'retailers': [{'retailer': 'Carrefour', 'website': 'https://www.carrefour.fr/'}]}
            return discovery()
        with patch('pilot_price_progress._temporary_price_search', return_value=temporary), \
             patch('pilot_kimi_country.call_kimi_country_agent', side_effect=country_agent) as agent, \
             patch('pilot_price_progress.summarize_price_offers', side_effect=lambda r, *_: {**r, 'message': 'Final'}):
            run_price_search(current, PriceSearch(brand='Xtra', country='fr'), 'fr', provider='kimi')
        payload = agent.call_args.args[0]
        self.assertEqual(payload['task'], 'retailer_search')
        self.assertEqual(payload['seed_urls'], [CARREFOUR.replace('lessive-liquide-total-4en1-x-tra-3178041363488', 'xtra')])
        self.assertNotIn('999.00', str(payload))
        with SessionLocal() as db:
            data = db.get(PilotPriceSearch, current)
            self.assertEqual(data.status, 'complete')
            from pilot_price_listings import summary_listings
            self.assertEqual({o['retailer'] for o in summary_listings(data.result)}, {'Carrefour', 'Monoprix'})
            self.assertEqual(data.result['diagnostics']['active_result_provider'], 'kimi+serpapi')


if __name__ == '__main__':
    unittest.main()
