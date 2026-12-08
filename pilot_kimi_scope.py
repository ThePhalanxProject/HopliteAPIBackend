"""Limit complementary Kimi discovery to uncovered local retail chains."""
from copy import deepcopy

from sqlalchemy import select

from models import PilotPriceSearch
from pilot_amazon import offer_identity
from pilot_product_evidence import official_url

COUNTRY_DISCOVERY_POLICY = 'country_major_retailers_v1'


def country_search_context(country, current_offers=None, previous_search=None):
    """Kimi identifies local chains; current SerpApi coverage never excludes a chain."""
    seeds = []
    for offer in (previous_search or {}).get('offers', []):
        if isinstance(offer, dict) and isinstance(offer.get('url'), str):
            seeds.append({'retailer': str(offer.get('retailer') or '')[:100],
                          'product_url': offer['url'][:2048]})
    return {'discovery_policy': COUNTRY_DISCOVERY_POLICY, 'country': country,
            'previous_search': ({'search_id': previous_search['search_id'],
                                 'created_at': previous_search['created_at'],
                                 'seed_products': seeds[:32]} if previous_search else None)}


def latest_search_seed(db, user_id, search_id, brand, country):
    """Use only this account's latest matching completed search, without its prices."""
    from pilot_oracle import brand_words

    searches = db.scalars(select(PilotPriceSearch).where(
        PilotPriceSearch.user_id == user_id,
        PilotPriceSearch.id != search_id,
        PilotPriceSearch.status == 'complete',
        PilotPriceSearch.result['country'].as_string() == country,
    ).order_by(PilotPriceSearch.created_at.desc(), PilotPriceSearch.id.desc()))
    for search in searches:
        result = search.result or {}
        if (result.get('country') == country
                and ''.join(brand_words(str(result.get('reference_brand') or ''))) == ''.join(brand_words(brand))):
            return {'search_id': search.id, 'created_at': search.created_at.isoformat(),
                    'offers': [*result.get('offers', []), *result.get('serpapi_listings', []), *result.get('kimi_listings', [])]}
    return None


def focused_search_context(country, current_offers=None, previous_search=None):
    from pilot_oracle import RETAIL_CHAINS, retail_chain_name, retailer_domains

    covered, known_urls = set(), []
    for offer in current_offers or []:
        chain = retail_chain_name(offer.get('retailer'), country)
        link = offer.get('url')
        if isinstance(link, str):
            known_urls.append(link)
        if chain and official_url(link, retailer_domains(chain, country)):
            covered.add(chain)
    targets = [{'retailer': chain, 'official_domains': list(retailer_domains(chain, country))}
               for chain in RETAIL_CHAINS.get(country, ()) if chain not in covered]
    target_names = {t['retailer'] for t in targets}
    known_ids = {offer_identity(link) for link in known_urls}
    seeds, seen = [], set()
    for offer in (previous_search or {}).get('offers', []):
        chain = retail_chain_name(offer.get('retailer'), country)
        link = offer.get('url')
        if chain not in target_names or not official_url(link, retailer_domains(chain, country)):
            continue
        identity = offer_identity(link)
        if identity not in known_ids and identity not in seen:
            seen.add(identity)
            seeds.append({'retailer': chain, 'product_url': link})
    return {
        'retailer_targets': targets,
        'excluded_retailers': ['Amazon', *[c for c in RETAIL_CHAINS.get(country, ()) if c in covered]],
        'known_offer_urls': known_urls,
        'previous_search': ({'search_id': previous_search['search_id'],
                             'created_at': previous_search['created_at'],
                             'seed_products': seeds[:2 * len(targets)]} if previous_search else None),
    }


def merge_price_results(provisional, discovered, country, preferences=None):
    """Select across current, validated provider results; never reuse historic prices."""
    from pilot_oracle import choose_price_offers

    if discovered.get('discovery_policy') == COUNTRY_DISCOVERY_POLICY:
        from pilot_price_listings import summary_listings
        provisional = provisional or {}
        # Freeze the SerpApi display before adding Kimi. New Kimi choices may
        # fill empty outlet slots but cannot displace an existing SerpApi finding.
        return {**discovered, 'offers': deepcopy(provisional.get('offers', [])),
                'serpapi_listings': deepcopy(provisional.get('serpapi_listings', [])),
                'serpapi_listings_origin': provisional.get('serpapi_listings_origin', 'current_search'),
                'serpapi_preserved_listings': deepcopy(summary_listings(provisional)),
                'diagnostics': {**discovered.get('diagnostics', {}),
                                'serpapi_preserved': True}}

    offers, seen = [], set()
    selection = {'candidates': []}
    for provider, result in (('serpapi', provisional), ('kimi', discovered)):
        for original in (result or {}).get('offers', []):
            if not original.get('outlet_url'):
                continue
            offer = deepcopy(original)
            identity = offer_identity(offer['url'])
            entry = {'source': provider, 'retailer': offer['retailer'], 'url': offer['url'],
                     'title': offer['title'], 'decision': 'eligible', 'reason': None}
            selection['candidates'].append(entry)
            if identity in seen:
                entry.update(decision='rejected', reason='duplicate')
                continue
            seen.add(identity)
            offer.update(search_provider=provider, _trace_index=len(selection['candidates'])-1)
            offers.append(offer)
    # Keep the existing comparison currency when supplementing SerpApi, so a
    # Kimi response in another currency cannot displace the current results.
    currencies = [o['currency'] for o in (provisional or {}).get('offers', [])]
    comparison = max(currencies, key=currencies.count) if currencies else None
    offers = choose_price_offers(offers, country, preferences, selection, comparison_currency=comparison)
    return {**discovered, 'offers': offers,
            'serpapi_listings': (provisional or {}).get('serpapi_listings', []),
            'serpapi_listings_origin': (provisional or {}).get('serpapi_listings_origin', 'current_search'),
            'diagnostics': {**discovered.get('diagnostics', {}), 'combined_selection': selection}}


def result_provider(result):
    from pilot_price_listings import summary_listings
    sources = {p for o in summary_listings(result)
               for p in (o.get('search_providers') or [o.get('search_provider') or
                         ('kimi' if o.get('price_source') == 'kimi_web_search_reported' else None)])}
    sources.discard(None)
    return '+'.join(p for p in ('kimi', 'serpapi') if p in sources) or None
