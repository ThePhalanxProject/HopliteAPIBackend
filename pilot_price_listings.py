"""Keep found SerpApi products visible even when comparison data is incomplete."""
from decimal import Decimal
from math import isfinite
import re

from pilot_amazon import offer_identity
from pilot_product_evidence import exact_price, wash_evidence

LISTING_POLICY_VERSION = 4
NON_LIQUID = re.compile(r'\b(?:capsules?|pods|poudre|powder|tablets?|tablettes?|pastilles?)\b', re.I)
TRACE_LISTING_REASONS = {None, 'missing_or_invalid_pack_price', 'missing_wash_count',
                         'ambiguous_wash_count', 'outlet_limit', 'result_limit', 'duplicate',
                         'missing_currency', 'comparison_currency'}


def price_status(item):
    """An agent assertion is not independent product-page verification."""
    source = item.get('price_source', item.get('_price_source'))
    return 'retailer_page' if source == 'official_product_details' else 'indicative'


def collect_search_listings(rows, brand, country, *, provider='serpapi'):
    from pilot_oracle import (MULTIPACK, matches_brand, brand_words, consumer_offer,
                              conflicts_with_country, amazon_country_conflict, outlet_homepage)

    listings, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = row.get('title')
        if (not isinstance(title, str) or not matches_brand(row, title, brand_words(brand))
                or row.get('_out_of_stock') or row.get('_product_mismatch') or row.get('second_hand_condition')
                or any(MULTIPACK.search(str(row.get(f) or '')) for f in ('title', '_product_title', '_indexed_title'))
                or NON_LIQUID.search(title)
                or conflicts_with_country(row, country) or amazon_country_conflict(row, country)):
            continue
        consumer = consumer_offer(row)
        if not consumer:
            continue
        retailer, link = consumer
        homepage = outlet_homepage(retailer, country, (row.get('link'), row.get('product_link')))
        if not homepage:
            continue
        identity = offer_identity(link)
        if identity in seen:
            continue
        seen.add(identity)
        price = exact_price(row.get('price'))
        amount = price['extracted_price'] if price else None
        currency = price['price'].split()[0] if price else None
        currency = {'EUR': '€', 'GBP': '£', 'USD': 'US$'}.get(currency, currency)
        counts, evidence_source = wash_evidence(row)
        washes = next(iter(counts)) if len(counts) == 1 else None
        uncertain = row.get('_variant_uncertain') is True
        per_wash = float(round(Decimal(str(amount))/washes, 4)) if amount and washes and not uncertain else None
        listings.append({'title': title, 'retailer': retailer, 'url': link, 'outlet_url': homepage,
                         'listed_price': price['price'] if price else None, 'currency': currency,
                         'wash_count': washes, 'price_per_wash': per_wash,
                         'wash_count_source': evidence_source, 'search_provider': provider,
                         'price_source': row.get('_price_source', 'shopping_result'),
                         'price_status': price_status(row),
                         'variant_match': 'uncertain' if uncertain else 'same_pack',
                         'comparison_available': per_wash is not None})
    return listings


def collect_serpapi_listings(rows, brand, country):
    return collect_search_listings(rows, brand, country, provider='serpapi')


def listing_identity(listing):
    identity = offer_identity(listing.get('url'))
    if listing.get('url_kind') == 'outlet_homepage':
        # Two products with only the same outlet homepage remain two findings.
        identity += ':' + ' '.join(str(listing.get('title') or '').casefold().split())
    return identity


def _country_summary_listings(result):
    """Reserve every SerpApi display slot; broad Kimi hits fill remaining slots."""
    from pilot_oracle import offer_outlet_key
    preserved = result.get('serpapi_preserved_listings')
    if preserved is None:
        preserved = summary_listings({**result, 'discovery_policy': None, 'kimi_listings': []})
    selected, by_identity, counts = [], {}, {}
    for original in preserved:
        listing = {**original, 'search_provider': original.get('search_provider') or 'serpapi'}
        identity = listing_identity(listing)
        if identity in by_identity:
            continue
        by_identity[identity] = listing
        selected.append(listing)
        outlet = offer_outlet_key(listing, result.get('country', ''))
        counts[outlet] = counts.get(outlet, 0) + 1
    for original in sorted(result.get('kimi_listings', []), key=lambda o: o.get('listed_price') is None):
        if not original.get('outlet_url'):
            continue
        listing = dict(original)
        identity = listing_identity(listing)
        previous = by_identity.get(identity)
        if previous is not None:
            if previous.get('listed_price') is None and listing.get('listed_price') is not None:
                previous.update(listed_price=listing['listed_price'], currency=listing.get('currency'),
                                price_source='kimi_web_search_reported', price_status='indicative')
                if previous.get('wash_count') is None:
                    previous['wash_count'] = listing.get('wash_count')
                # Compute from the retained pack/count together, never graft a
                # Kimi per-use price onto a different existing SerpApi price.
                count, pack = previous.get('wash_count'), exact_price(previous['listed_price'])
                if previous.get('price_per_wash') is None and pack and isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    previous['price_per_wash'] = float(round(Decimal(str(pack['extracted_price'])) / count, 4))
                previous['search_providers'] = ['serpapi', 'kimi']
            continue
        outlet = offer_outlet_key(listing, result.get('country', ''))
        limit = 1 if outlet == 'amazon' else 2
        if counts.get(outlet, 0) >= limit:
            continue
        counts[outlet] = counts.get(outlet, 0) + 1
        by_identity[identity] = listing
        selected.append(listing)
    # Keep the existing priced-first/per-use ordering. Formats and missing
    # prices do not exclude Kimi findings from this separate display path.
    return sorted(selected, key=_listing_sort_key)


def _listing_sort_key(item):
    price = item.get('price_per_wash')
    known = isinstance(price, (float, int, Decimal)) and not isinstance(price, bool) and isfinite(price)
    pack = exact_price(item.get('listed_price'))
    tier = 0 if known and pack else 1 if pack else 2
    value = Decimal(str(price)) if tier == 0 else Decimal(str(pack['extracted_price'])) if pack else Decimal(0)
    return (tier, item.get('currency') or '', value,
            str(item.get('retailer') or '').casefold(), str(item.get('title') or ''))


def with_serpapi_listings(result):
    """Restore older saved searches from their trace without another provider call."""
    if 'serpapi_listings' in result:
        return result
    trace = result.get('diagnostics') or {}
    source = trace.get('provisional_search')
    if source is None and trace.get('provider') == 'serpapi':
        source = trace
    if not isinstance(source, dict):
        return result
    rows = []
    for candidate in source.get('candidates', []):
        if not isinstance(candidate, dict) or candidate.get('reason') not in TRACE_LISTING_REASONS:
            continue
        counts = candidate.get('wash_counts') or []
        count = candidate.get('wash_count')
        if not counts and isinstance(count, int) and not isinstance(count, bool):
            counts = [count]
        rows.append({'source': candidate.get('retailer'), 'title': candidate.get('title'),
                     'link': candidate.get('url'), 'price': candidate.get('listed_price'),
                     'snippet': ' '.join(str(n)+' washes' for n in counts if isinstance(n, int) and not isinstance(n, bool)),
                     '_price_source': candidate.get('price_source', 'stored_serpapi_trace')})
    listings = collect_serpapi_listings(rows, str(result.get('reference_brand') or ''), result.get('country', ''))
    return {**result, 'serpapi_listings': listings, 'serpapi_listings_origin': 'stored_trace'}


def summary_listings(result):
    """Recommendations retain their schema; the summary also shows unrankable hits."""
    from pilot_oracle import MULTIPACK, offer_outlet_key
    result = with_serpapi_listings(result)
    if result.get('discovery_policy') == 'country_major_retailers_v1':
        return _country_summary_listings(result)
    listings, seen = [], set()
    # Prefer the validated comparison if it describes the same product URL.
    for listing in [*result.get('offers', []), *result.get('serpapi_listings', []), *result.get('kimi_listings', [])]:
        listing = {**listing, 'price_status': price_status(listing)}
        title = str(listing.get('title') or '')
        if not listing.get('outlet_url') or MULTIPACK.search(title) or NON_LIQUID.search(title):
            continue
        identity = offer_identity(listing.get('url'))
        if identity in seen:
            previous = next(o for o in listings if offer_identity(o.get('url')) == identity)
            def quality(item):
                return (item.get('price_per_wash') is not None, bool(exact_price(item.get('listed_price'))),
                        price_status(item) == 'retailer_page')
            if quality(listing) > quality(previous):
                listings[listings.index(previous)] = listing
            continue
        seen.add(identity)
        listings.append(listing)
    displayed, counts = [], {}
    for listing in sorted(listings, key=_listing_sort_key):
        outlet = offer_outlet_key(listing, result.get('country', ''))
        limit = 1 if outlet == 'amazon' else 2
        if counts.get(outlet, 0) >= limit:
            continue
        counts[outlet] = counts.get(outlet, 0) + 1
        displayed.append(listing)
    # All listings with a pack price come before those without one. A pack
    # price is still useful when no wash count allows a per-wash comparison.
    priced = [o for o in displayed if exact_price(o.get('listed_price'))]
    covered = {offer_outlet_key(o, result.get('country', '')) for o in priced}
    first, repeated = [], []
    for listing in displayed:
        if exact_price(listing.get('listed_price')):
            continue
        outlet = offer_outlet_key(listing, result.get('country', ''))
        if outlet in covered:
            repeated.append(listing)
        else:
            covered.add(outlet)
            first.append(listing)
    return priced + first + repeated


def complete_listing_message(result, language):
    from pilot_oracle import shopping_message_with_urls
    from pilot_price_messages import final_price_payload

    result = with_serpapi_listings(result)
    if result.get('listing_policy_version') == LISTING_POLICY_VERSION:
        return final_price_payload(result, language)
    listings = summary_listings(result)
    if listings:
        message, _ = shopping_message_with_urls(listings, None, language)
        result = {**result, 'message': message, 'message_source': 'fallback',
                  'listing_policy_version': LISTING_POLICY_VERSION, 'summary_result_count': len(listings)}
    return final_price_payload(result, language)
