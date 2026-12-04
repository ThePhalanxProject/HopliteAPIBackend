"""Bounded official-site discovery and product-specific price/wash evidence."""
import json
import re
from html.parser import HTMLParser
from math import isfinite
from urllib.parse import unquote, urljoin, urlsplit

import requests
from fastapi import HTTPException

SEARCH_TIMEOUT = (5, 15)
UNIT_PRICE = re.compile(r'(?:/|\bpar |\bper )\s*(?:l(?:itre|iter)?s?|kg|kilos?|washes?|lavages?)\b', re.I)
WASH_COUNT = re.compile(r'\b(?:x\s*)?([1-9][0-9]{0,3})\s*(?:lavages?|lessives?|doses?|wash(?:es)?|loads?)\b', re.I)
WASH_LABEL = re.compile(r'\b(?:nombre de lavages|nombre de doses|number of washes|number of loads|wash count)\s*[:=\-]?\s*([1-9][0-9]{0,3})\b', re.I)



class ProviderResponseError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def provider_results(data, field):
    if not isinstance(data, dict):
        raise ProviderResponseError("invalid_response")
    if data.get("error"):
        text = str(data["error"]).casefold()
        if any(word in text for word in ("run out", "quota", "credits", "searches left", "search limit")):
            code = "quota_exhausted"
        elif any(word in text for word in ("rate", "too many", "concurrent", "throughput")):
            code = "rate_limited"
        elif any(word in text for word in ("api key", "unauthorized", "authentication", "invalid key")):
            code = "authentication"
        else:
            code = "provider_response_error"
        raise ProviderResponseError(code)
    rows = data.get(field, [])
    if not isinstance(rows, list):
        raise ProviderResponseError("invalid_response")
    return rows


def provider_failure(cause, message):
    # Never include exception strings: requests errors may embed the API key URL.
    error = HTTPException(502, message)
    response = getattr(cause, "response", None)
    status = getattr(response, "status_code", None)
    error.provider_status = status if isinstance(status, int) else None
    if isinstance(cause, ProviderResponseError):
        error.provider_error = cause.code
    elif isinstance(cause, requests.Timeout):
        error.provider_error = "timeout"
    elif error.provider_status == 429:
        error.provider_error = "rate_limited"
    elif error.provider_status in (401, 403):
        error.provider_error = "authentication_or_access_denied"
    elif error.provider_status is not None:
        error.provider_error = "upstream_http_error"
    elif isinstance(cause, requests.RequestException):
        error.provider_error = "network_error"
    else:
        error.provider_error = "invalid_response"
    return error


def wash_evidence(row):
    counts, sources = set(), []
    for source, value in [('title', row.get('title')), ('product_details', row.get('_product_details')),
                          ('search_details', row.get('snippet')), ('search_details', row.get('description')),
                          ('search_details', row.get('extensions'))]:
        text = ' '.join(map(str, value)) if isinstance(value, list) else value if isinstance(value, str) else ''
        found = {int(n) for n in WASH_COUNT.findall(text) + WASH_LABEL.findall(text)}
        counts.update(found)
        if found:
            sources.append(source)
    return counts, sources[0] if sources else None


def official_url(link, domains):
    if not isinstance(link, str):
        return False
    try:
        u = urlsplit(link)
        host = (u.hostname or '').lower()
        return (u.scheme == 'https' and not u.username and not u.password and u.port in (None, 443)
                and any(host == d or host.endswith('.' + d) for d in domains))
    except ValueError:
        return False


def exact_price(value, currency=None):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip().replace('\u202f', '').replace('\xa0', '')
    # Never turn a range, unit price, or "from" price into an exact pack price.
    match = re.fullmatch(r'(?:([A-Z]{3}|€|US\$|\$|£)\s*)?([0-9]+(?:[.,][0-9]{1,2})?)(?:\s*([A-Z]{3}|€|US\$|\$|£))?', text)
    if not match:
        return None
    code = currency or match[1] or match[3]
    if not isinstance(code, str):
        return None
    code = {'€': 'EUR', '$': 'USD', 'US$': 'USD', '£': 'GBP'}.get(code, code)
    if not re.fullmatch(r'[A-Z]{3}', code):
        return None
    amount = float(match[2].replace(',', '.'))
    if not code or not isfinite(amount) or amount <= 0:
        return None
    return {'price': f'{code} {amount:.2f}', 'extracted_price': amount}


def retailer_site_results(query, retailer, domains, location, country, language, key, *, refresh=False, diagnostics=None, candidate_filter=None):
    params = {'engine': 'google', 'q': query, 'location': location, 'gl': country, 'hl': language, 'api_key': key, 'num': 10}
    if refresh:
        params['no_cache'] = 'true'
    try:
        response = requests.get('https://serpapi.com/search.json', params=params, timeout=SEARCH_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        rows = provider_results(data, 'organic_results')
    except (requests.RequestException, ValueError, AttributeError) as exc:
        raise provider_failure(exc, 'Retailer site search is temporarily unavailable') from None
    if diagnostics is not None:
        diagnostics['raw_count'] = len(rows)
        diagnostics['discarded_links'] = []
    result = []
    rows = sorted(rows, key=lambda row: not bool(re.search(r"/(?:p|products?|produits?|fp)/|/pr-", str(row.get("link", ""))))) if all(isinstance(r, dict) for r in rows) else rows
    for row in rows:
        if not isinstance(row, dict):
            continue
        link = row.get('link')
        if not official_url(link, domains):
            if diagnostics is not None:
                diagnostics['discarded_links'].append({'url': str(link or '')[:2048], 'reason': 'outside_official_domain'})
            continue
        if candidate_filter is not None and not candidate_filter(row):
            if diagnostics is not None:
                diagnostics['discarded_links'].append({'url': str(link)[:2048],
                    'title': str(row.get('title') or '')[:500], 'reason': 'brand_mismatch'})
            continue
        candidate = {**row, 'source': retailer, 'product_link': link, '_official_domains': list(domains)}
        prices = []
        rich = row.get('rich_snippet')
        if isinstance(rich, dict):
            for block in rich.values():
                detected = block.get('detected_extensions') if isinstance(block, dict) else None
                if (isinstance(detected, dict) and not any(k in detected for k in ('price_from', 'price_to'))
                        and not UNIT_PRICE.search(json.dumps(block, ensure_ascii=False))
                        and (p := exact_price(detected.get('price'), detected.get('currency')))):
                    prices.append(p)
        if prices and len({(p['price'], p['extracted_price']) for p in prices}) == 1:
            candidate.update(prices[0])
            candidate['_price_source'] = 'official_search_details'
        result.append(candidate)
        # A maximum of three candidate product pages per retailer bounds work.
        if len(result) == 3:
            break
    return result


class ProductHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ld, self.meta, self.h1, self.labels, self.visible = [], {}, [], [], []
        self.hidden = 0
        self.script = None
        self.in_h1 = False
        self.label_depth = 0
        self.label_text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('script', 'style'):
            self.hidden += 1
        if tag == 'script' and attrs.get('type', '').lower() == 'application/ld+json':
            self.script = []
        if tag == 'meta':
            key = attrs.get('property') or attrs.get('name') or attrs.get('itemprop')
            if key:
                self.meta[key.lower()] = attrs.get('content', '')
        if tag == 'h1':
            self.in_h1 = True
        if tag in ('tr', 'dl'):
            self.label_depth += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.hidden:
            self.hidden -= 1
        if tag == 'script' and self.script is not None:
            try:
                self.ld.append(json.loads(''.join(self.script)))
            except (ValueError, TypeError):
                pass
            self.script = None
        if tag == 'h1':
            self.in_h1 = False
        if tag in ('tr', 'dl') and self.label_depth:
            self.label_depth -= 1
            if not self.label_depth:
                text = ' '.join(self.label_text)
                if WASH_LABEL.search(text):
                    self.labels.append(text)
                self.label_text = []

    def handle_data(self, data):
        if not self.hidden:
            self.visible.append(data)
        if self.script is not None:
            self.script.append(data)
        elif self.in_h1:
            self.h1.append(data)
        if self.label_depth and self.script is None:
            self.label_text.append(data)


def products_in(value):
    if isinstance(value, list):
        for item in value:
            yield from products_in(item)
    elif isinstance(value, dict):
        kind = value.get('@type', [])
        if kind == 'Product' or isinstance(kind, list) and 'Product' in kind:
            yield value
        for key in ('@graph', 'mainEntity'):
            if key in value:
                yield from products_in(value[key])


def parse_product_html(text, url):
    parser = ProductHTML()
    parser.feed(text)
    products = list(products_in(parser.ld))
    path = unquote(urlsplit(url).path).rstrip('/')
    matching = [p for p in products if any(
        isinstance(p.get(k), str) and unquote(urlsplit(p[k]).path).rstrip('/') == path for k in ('url', '@id'))]
    single = products[0] if len(products) == 1 else None
    if single is not None and any(single.get(k) for k in ('url', '@id')) and not matching:
        single = None
    product = matching[0] if len(matching) == 1 else single
    if product is None and not products and parser.meta.get('og:type') == 'product' and parser.h1:
        product = {'name': ' '.join(parser.h1)}
    if product is None:
        return {'_detail_status': 'ambiguous_product' if products else 'product_details_unavailable'}
    labels = [match.group(0) for match in WASH_LABEL.finditer(' '.join(parser.visible))]
    details = [str(product.get('name') or ''), re.sub(r'<[^>]+>', ' ', str(product.get('description') or '')), *parser.labels, *labels]
    properties = product.get('additionalProperty', [])
    properties = [properties] if isinstance(properties, dict) else properties
    if isinstance(properties, list):
        details.extend(f"{p.get('name', '')}: {p.get('value', '')}" for p in properties if isinstance(p, dict))
    out = {'_detail_status': 'verified_product', '_product_details': ' '.join(details)}
    if isinstance(product.get('name'), str):
        out['_product_title'] = product['name']
    brand = product.get('brand')
    if isinstance(brand, dict):
        brand = brand.get('name')
    if isinstance(brand, str):
        out['_product_brand'] = brand
    offers = product.get('offers', [])
    offers = [offers] if isinstance(offers, dict) else offers
    prices = []
    if isinstance(offers, list):
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            if str(offer.get('availability', '')).rstrip('/').endswith(('OutOfStock', 'Discontinued')):
                out['_out_of_stock'] = True
                continue
            if offer.get('@type') == 'AggregateOffer' or offer.get('validForMemberTier'):
                continue
            if price := exact_price(offer.get('price'), offer.get('priceCurrency')):
                prices.append(price)
    if not offers and (price := exact_price(parser.meta.get('product:price:amount'), parser.meta.get('product:price:currency'))):
        prices.append(price)
    if prices and len({p['price'] for p in prices}) == 1:
        out.update(prices[0])
        out['_price_source'] = 'official_product_details'
    return out


def fetch_product_details(url, domains):
    current = url
    try:
        for _ in range(4):
            if not official_url(current, domains):
                return {'_detail_status': 'redirect_outside_official_domain'}
            response = requests.get(current, timeout=(5, 8), allow_redirects=False,
                                    headers={'User-Agent': 'HopliteProductComparison/1.0'})
            if 300 <= response.status_code < 400:
                current = urljoin(current, response.headers.get('Location', ''))
                continue
            if response.status_code != 200:
                return {'_detail_status': f'http_{response.status_code}'}
            if len(response.content) > 2_000_000:
                return {'_detail_status': 'page_too_large'}
            return parse_product_html(response.text, current)
        return {'_detail_status': 'too_many_redirects'}
    except requests.Timeout:
        return {'_detail_status': 'timeout'}
    except (requests.RequestException, ValueError, TypeError):
        return {'_detail_status': 'product_details_unavailable'}
