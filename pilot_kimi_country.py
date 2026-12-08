"""Country-led, broad Kimi discovery, isolated from SerpApi's shopping rules."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from copy import deepcopy
from decimal import Decimal
import ipaddress
import re
from threading import Event
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException

from agent import AgentError, KimiSearchError, KIMI_COUNTRY_PROMPT_VERSION, call_kimi_country_agent
from pilot_amazon import country_location
from pilot_kimi_scope import COUNTRY_DISCOVERY_POLICY
from pilot_price_budget import (AgentCallAudit, PRICE_SEARCH_SECONDS, current_price_agent_budget,
                                price_agent_budget, PriceSearchDeadlineExceeded)
from pilot_product_evidence import exact_price

MAX_RETAILERS = 8
RETAILER_WORKERS = 4


def safe_retailer_url(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        return None
    value = value.strip()
    if '://' not in value:
        value = 'https://' + value
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or '').encode('idna').decode('ascii').lower()
        port = parsed.port
    except (ValueError, UnicodeError):
        return None
    if (parsed.scheme not in ('http', 'https') or parsed.username or parsed.password
            or port not in (None, 80, 443) or '.' not in host
            or not re.fullmatch(r'[a-z0-9.-]+', host)
            or host.endswith(('.local', '.localhost', '.internal'))):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if re.search(r'(?:^|\.)(?:google\.[a-z.]+|bing\.com|serpapi\.com|facebook\.com|instagram\.com)$', host):
        return None
    return parsed._replace(netloc=host, fragment='').geturl()


def _host(link):
    return (urlsplit(link).hostname or '').lower().removeprefix('www.')


def retailer_targets(data, country):
    """Kimi supplies the country list; a registry can validate known sites, not add chains."""
    from pilot_amazon import amazon_domain
    from pilot_oracle import retailer_domains, retail_chain_name, brand_words

    if not isinstance(data, dict) or not isinstance(data.get('retailers'), list):
        raise ValueError('invalid_retailer_plan')
    targets, seen, seen_names = [], set(), set()
    for row in data['retailers'][:32]:
        if not isinstance(row, dict):
            continue
        name, site = row.get('retailer'), safe_retailer_url(row.get('website'))
        if not isinstance(name, str) or not name.strip() or not site:
            continue
        name = name.strip()[:100]
        canonical = retail_chain_name(name, country) or name
        name_key = ' '.join(brand_words(canonical))
        host = _host(site)
        if re.search(r'\bamazon\b', name, re.I) or amazon_domain(site) or host in seen or name_key in seen_names:
            continue
        known = retailer_domains(name, country)
        if known and not any(host == d or host.endswith('.' + d) for d in known):
            continue
        seen.add(host)
        seen_names.add(name_key)
        targets.append({'retailer': canonical,
                        'website': urlsplit(site)._replace(path='/', query='').geturl(),
                        'official_domains': list(known) if known else [host]})
        if len(targets) == MAX_RETAILERS:
            break
    return targets


def _listing(raw, target, brand, country):
    """Keep incomplete/alternative-format findings; nullable data never gates a listing."""
    from pilot_oracle import brand_words

    if not isinstance(raw, dict):
        return None, 'invalid_result'
    title = raw.get('product_title')
    if not isinstance(title, str) or not title.strip():
        return None, 'missing_product_title'
    if isinstance(raw.get('country'), str) and raw['country'].lower() != country:
        return None, 'country_conflict'
    link = safe_retailer_url(raw.get('product_url'))
    if link and not any(_host(link) == d.removeprefix('www.') or _host(link).endswith('.' + d.removeprefix('www.'))
                        for d in target['official_domains']):
        link = None
    link_kind = 'product' if link else 'outlet_homepage'
    link = link or target['website']
    amount, currency = raw.get('pack_price'), raw.get('currency')
    currency = currency.strip().upper() if isinstance(currency, str) else currency
    price = exact_price(amount, currency) if isinstance(currency, str) else exact_price(amount)
    count = raw.get('wash_count')
    if isinstance(count, str) and count.isdigit():
        count = int(count)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 99999:
        count = None
    matched = raw.get('matched_brand')
    matched = matched.strip()[:100] if isinstance(matched, str) and matched.strip() else None
    closest = raw.get('brand_match') == 'closest' or bool(matched and brand_words(matched) != brand_words(brand))
    excerpt = raw.get('source_text')
    return {
        'title': ' '.join(title.split())[:500], 'retailer': target['retailer'],
        'url': link, 'url_kind': link_kind, 'outlet_url': target['website'],
        'listed_price': price['price'] if price else None,
        'currency': ({'EUR': '€', 'GBP': '£', 'USD': 'US$'}.get(price['price'].split()[0], price['price'].split()[0]) if price else None),
        'wash_count': count,
        'price_per_wash': float(round(Decimal(str(price['extracted_price'])) / count, 4)) if price and count else None,
        'comparison_available': bool(price and count), 'wash_count_source': 'agent_reported' if count else None,
        'matched_brand': matched, 'brand_match': 'closest' if closest else raw.get('brand_match', 'unknown'),
        'search_provider': 'kimi', 'price_source': 'kimi_web_search_reported', 'price_status': 'indicative',
        'discovery_policy': COUNTRY_DISCOVERY_POLICY,
        'source_text': excerpt.strip()[:3000] if isinstance(excerpt, str) else None,
    }, None


def country_price_search(brand, language, country, *, search_context=None, preferences=None, on_partial=None):
    """One dynamic plan, then short independent outlet lookups with partial publication."""
    from pilot_price_listings import listing_identity

    context = search_context or {}
    enclosing = current_price_agent_budget()
    deadline, audit = (enclosing[0], enclosing[2]) if enclosing else (monotonic() + PRICE_SEARCH_SECONDS, AgentCallAudit())
    started = monotonic()
    trace = {'version': 3, 'provider': 'kimi', 'country': country, 'candidates': [], 'queries': [],
             'prompt_version': KIMI_COUNTRY_PROMPT_VERSION, 'retailer_discovery': 'kimi',
             'evidence_origin': 'agent_reported_not_independently_verified',
             'max_retailers': MAX_RETAILERS, 'max_concurrent_retailers': RETAILER_WORKERS,
             'search_scope': context}
    listings = []

    def payload():
        return deepcopy({'reference_brand': brand, 'country': country, 'location': country_location(country),
                         'language': language, 'offers': [], 'kimi_listings': listings,
                         'discovery_policy': COUNTRY_DISCOVERY_POLICY,
                         'diagnostics': {**trace, 'elapsed_seconds': round(monotonic()-started, 3)}})

    def publish():
        if on_partial is not None:
            on_partial(payload())

    def call(data, phase):
        with price_agent_budget(deadline, phase, audit):
            return call_kimi_country_agent(data)

    def record_error(query, exc):
        query.update(status='failed', error=getattr(exc, 'code', 'kimi_timeout' if isinstance(exc, TimeoutError) else 'kimi_agent_unavailable'))
        for field in ('upstream_status', 'upstream_code', 'provider_status', 'upstream_detail', 'upstream_request_id', 'response_kind'):
            value = getattr(exc, field, None)
            if value is not None:
                query[field] = value

    plan = {'source': 'Kimi', 'phase': 'retailer_discovery', 'engine': 'hostman_agent_web_search',
            'status': 'searching', 'prompt_version': KIMI_COUNTRY_PROMPT_VERSION}
    trace['queries'].append(plan)
    plan_started = monotonic()
    try:
        data = call({'task': 'country_retailers', 'country': country, 'country_name': country_location(country)}, 'retailer_discovery')
        targets = retailer_targets(data, country)
    except (AgentError, ValueError, PriceSearchDeadlineExceeded) as exc:
        record_error(plan, exc)
        plan['elapsed_seconds'] = round(monotonic()-plan_started, 3)
        trace['retailer_plan_status'] = 'failed'
        error = HTTPException(502, 'Kimi could not identify the country retailers')
        error.diagnostics = deepcopy(trace)
        raise error from None
    plan.update(status='complete', raw_count=len(data.get('retailers', [])), candidate_count=len(targets),
                elapsed_seconds=round(monotonic()-plan_started, 3))
    trace.update(retailer_plan_status='complete', retailer_targets=targets, search_phase='retailer_search')
    publish()
    pool = ThreadPoolExecutor(max_workers=RETAILER_WORKERS)
    queries, futures = {}, {}
    stop_calls = Event()

    def lookup(target, query):
        if stop_calls.is_set():
            raise KimiSearchError('kimi_search_cancelled')
        if monotonic() >= deadline:
            raise PriceSearchDeadlineExceeded()
        query_started = monotonic()
        seeds = [s['product_url'] for s in (context.get('previous_search') or {}).get('seed_products', [])
                 if isinstance(s, dict) and isinstance(s.get('product_url'), str)
                 and safe_retailer_url(s['product_url'])
                 and any(_host(s['product_url']) == d.removeprefix('www.') or _host(s['product_url']).endswith('.'+d.removeprefix('www.'))
                         for d in target['official_domains'])][:2]
        try:
            response = call({'task': 'retailer_search', 'country': country, 'country_name': country_location(country),
                             'language': language, 'brand': brand, 'retailer': target['retailer'],
                             'website': target['website'], 'seed_urls': seeds,
                             'preference_scores': preferences or {}}, 'retailer:' + target['retailer'])
            return response, round(monotonic()-query_started, 3)
        except Exception as exc:
            if (getattr(exc, 'code', None) in {'kimi_authentication', 'kimi_payment_required',
                    'kimi_token_limit_exceeded', 'kimi_rate_limited'}
                    or getattr(exc, 'upstream_status', None) in (400, 401, 402, 403, 429)):
                stop_calls.set()
            return exc, round(monotonic()-query_started, 3)

    try:
        for target in targets:
            query = {'source': target['retailer'], 'phase': 'retailer_search', 'engine': 'hostman_agent_web_search',
                     'status': 'searching', 'prompt_version': KIMI_COUNTRY_PROMPT_VERSION}
            trace['queries'].append(query)
            future = pool.submit(copy_context().run, lookup, target, query)
            futures[future] = target
            queries[future] = query
        while futures and monotonic() < deadline:
            done, _ = wait(futures, timeout=min(1, max(0, deadline-monotonic())), return_when=FIRST_COMPLETED)
            for future in done:
                target = futures.pop(future)
                query = queries[future]
                try:
                    response, elapsed = future.result()
                except Exception as exc:
                    response, elapsed = exc, 0
                query['elapsed_seconds'] = elapsed
                if isinstance(response, Exception):
                    record_error(query, response)
                    publish()
                    continue
                offers = response.get('offers') if isinstance(response, dict) else None
                if not isinstance(response, dict) or response.get('web_search_performed') is not True or not isinstance(offers, list):
                    query.update(status='failed', error='live_search_not_reported' if isinstance(response, dict) and response.get('web_search_performed') is not True else 'invalid_kimi_response')
                    publish()
                    continue
                query.update(status='complete', raw_count=len(offers), live_search_reported=True)
                found, seen = [], set()
                for raw in offers[:24]:
                    listing, reason = _listing(raw, target, brand, country)
                    if listing is not None:
                        identity = listing_identity(listing)
                        if identity in seen:
                            reason = 'duplicate'
                        else:
                            seen.add(identity)
                            found.append(listing)
                    trace['candidates'].append({'source': 'Kimi', 'retailer': target['retailer'],
                        'title': str(raw.get('product_title') or '')[:500] if isinstance(raw, dict) else '',
                        'decision': 'rejected' if reason else 'found', 'reason': reason})
                # The agent is asked for two; enforce the cap even if it over-returns.
                found.sort(key=lambda o: o['listed_price'] is None)
                listings.extend(found[:2])
                query['candidate_count'] = len(found[:2])
                publish()
        for future, target in futures.items():
            future.cancel()
            queries[future].update(status='deadline_exceeded', error='kimi_timeout')
        trace['search_phase'] = 'complete' if not futures else 'partial_deadline'
        trace['completed_retailers'] = sum(q.get('status') == 'complete' for q in trace['queries'][1:])
        publish()
        if targets and not listings and all(q.get('status') in ('failed', 'deadline_exceeded') for q in trace['queries'][1:]):
            error = HTTPException(502, 'Kimi retailer searches are unavailable')
            error.diagnostics = deepcopy(trace)
            raise error
        return payload()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
