from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import logging
import re
from decimal import Decimal
from math import isfinite
from os import getenv
from unicodedata import combining, normalize
from urllib.parse import urlsplit
from uuid import uuid4

import pycountry
import requests
from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

from agent import AgentError, PILOT_LANGUAGE_POLICY_VERSION, call_hoplite_agent
from pilot_price_messages import final_price_payload
from pilot_price_listings import collect_serpapi_listings, collect_search_listings, summary_listings, with_serpapi_listings, LISTING_POLICY_VERSION, NON_LIQUID, price_status
from pilot_product_evidence import SEARCH_TIMEOUT, WASH_COUNT, wash_evidence, official_url, retailer_site_results, fetch_product_details, lookup_indexed_product, provider_results, provider_failure
from pilot_amazon import AMAZON_MARKETPLACES, DIRECT_AMAZON_DOMAINS, country_location, detergent_query, amazon_domain, amazon_results, amazon_retailer, amazon_country_conflict, offer_identity

logger = logging.getLogger(__name__)
PRICE_ORDER_POLICY_VERSION = 1


class OracleMessage(BaseModel):
    language: str = "en"
    stock_status: str
    refill_alert_message: str | None = None
    message: str | None
    source: str


class PriceSearch(BaseModel):
    brand: str = Field(min_length=2, max_length=100, pattern=r"\S")
    city: str | None = Field(default=None, min_length=2, max_length=100)
    country: str = Field(pattern=r"^[a-z]{2}$")
    postal_code: str | None = Field(default=None, max_length=16, pattern=r"^[A-Za-z0-9][A-Za-z0-9 -]*$")
    language: str | None = Field(default=None, pattern=r"^(en|fr)$")
    refresh: bool = False

    @field_validator("brand", "city", "country", "postal_code", mode="before")
    @classmethod
    def clean_location_input(cls, value):
        if not isinstance(value, str):
            return value
        return value.strip()

    @field_validator("country", mode="before")
    @classmethod
    def lowercase_country(cls, value):
        return value.lower() if isinstance(value, str) else value


STOCK_STYLES = (
    "Lead with the stock outlook.",
    "Lead with the reward if earned, then give the stock outlook.",
    "Use a warm, conversational update.",
    "Use a concise Oracle-style observation with a practical next step if stock is low.",
)


def oracle_copy(payload, fallback, *, generate=True):
    if generate:
        try:
            response = call_hoplite_agent(payload, pilot_mode=True)
        except AgentError as exc:
            logger.warning("Pilot Oracle generation failed: %s", exc)
            return fallback, "fallback"
        if response is None:
            logger.warning("Pilot Oracle credentials are not configured")
            return fallback, "fallback"
        if response:
            message = response.get("message")
            if isinstance(message, str) and 0 < len(message.strip()) <= (12000 if payload.get("task") == "shopping_update" else 300):
                return message.strip(), "kimi"
        logger.warning("Pilot Oracle response had no usable message")
    return fallback, "fallback"


def stock_message_payload(
    pack, language, *, points_earned=0, cashback_unlocked_cents=0,
    event=None, usage_context=None,
):
    return {
        "task": "stock_update",
        "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
        "stock_status": pack.stock_status,
        "refill_reason": pack.refill_reason,
        "days_remaining": pack.days_remaining,
        "current_volume_l": pack.current_volume_l,
        "capacity_l": pack.capacity_l,
        "dose_ml": pack.dose_ml,
        "full_doses_remaining": pack.full_doses_remaining,
        "stock_remaining_percent": round(pack.current_volume_l / pack.capacity_l * 100, 1),
        "usage_context": usage_context,
        "event": event,
        "points_earned": points_earned,
        "total_points": pack.user_points,
        "cashback_points_per_euro": pack.cashback_points_per_euro,
        "cashback_progress_points": pack.cashback_progress_points,
        "cashback_earned_cents": pack.cashback_earned_cents,
        "cashback_unlocked_cents": cashback_unlocked_cents,
        "points_to_next_cashback": pack.points_to_next_cashback,
        "language": language,
        "style": STOCK_STYLES[pack.sample_count % len(STOCK_STYLES)],
        "variation_id": str(uuid4()),
    }


def stock_message(
    pack, language, *, points_earned=0, cashback_unlocked_cents=0, event=None,
    usage_context=None, generate=True
):
    payload = stock_message_payload(
        pack, language, points_earned=points_earned,
        cashback_unlocked_cents=cashback_unlocked_cents, event=event,
        usage_context=usage_context,
    )
    message, _ = oracle_copy(payload, None, generate=generate)
    source = "kimi" if message else "unavailable" if generate else "skipped"
    return OracleMessage(
        stock_status=pack.stock_status, message=message, source=source, language=language,
        refill_alert_message=pack.refill_alert_message,
    )


MULTIPACK = re.compile(r"\b(?:lot de|pack of|set of|bundle of|case of|multipack)\b|\b[2-9]\s*[x×](?=\s|\d|$)|\b(?:les?\s+)?[2-9]\s+(?:bidons|bouteilles|flacons|packs?|bottles|liquid detergents)\b", re.IGNORECASE)


def shopping_results(query, location, country, language, key, *, refresh=False):
    params = {
        "engine": "google_shopping", "q": query, "location": country_location(country),
        "gl": country, "hl": language, "api_key": key,
    }
    if refresh:
        params["no_cache"] = "true"
    try:
        response = requests.get(
            "https://serpapi.com/search.json",
            params=params,
            timeout=SEARCH_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        return provider_results(data, "shopping_results")
    except (requests.RequestException, ValueError, AttributeError) as exc:
        raise provider_failure(exc, "Shopping search is temporarily unavailable") from None


def brand_words(value: str) -> list[str]:
    folded = normalize("NFKD", value.casefold())
    return re.findall(r"[^\W_]+", "".join(char for char in folded if not combining(char)))


def matches_brand(row: dict, title: str, requested: list[str]) -> bool:
    if not requested:
        return False
    requested_key = "".join(requested)
    listed_brand = row.get("brand")
    if isinstance(listed_brand, str) and listed_brand.strip():
        return "".join(brand_words(listed_brand)) == requested_key

    words = brand_words(title)
    if set(words) & {"alternative", "compatible", "equivalent", "replacement", "substitute"}:
        return False
    # Retailer punctuation and spacing can split a brand: Xtra == X-TRA == X TRA.
    # Join whole adjacent tokens, preserving boundaries against Dashcam / Extra.
    for index in range(len(words)):
        candidate = ""
        for word in words[index:]:
            candidate += word
            if candidate == requested_key:
                return True
            if len(candidate) >= len(requested_key):
                break
    return False



BUSINESS_ONLY = re.compile(
    r"\b(?:b2b|wholesal(?:e|er|ers)|grossist(?:e|es)|"
    r"réservé aux professionnels|professionals only|trade only|"
    r"hors taxes|(?:prix )?h\.?\s?t\.?|"
    r"(?:ex(?:cl(?:uding)?)?\.?[-\s]+vat|without vat|before tax|"
    r"ex\.?[-\s]+tax|vat not included|iva esclusa|htva))\b",
    re.IGNORECASE,
)
BUSINESS_SELLERS = {"kechiq", "kechiq srl", "damiano profumi"}
BUSINESS_DOMAINS = ("damianoprofumi.it",)


def consumer_offer(row):
    source = row.get("source")
    if isinstance(source, str):
        seller = " ".join(brand_words(source))
        if seller in BUSINESS_SELLERS:
            return None
    else:
        source = None

    metadata = " ".join(
        str(row.get(field) or "")
        for field in ("source", "title", "price", "snippet", "extensions", "tag", "badge", "details_and_offers", "seller", "seller_name", "offers", "_product_details", "_indexed_details")
    )
    if BUSINESS_ONLY.search(metadata) or "amazon business" in metadata.casefold():
        return None

    links = [row.get("link"), row.get("product_link")]
    # Prefer a retailer URL over a Google product page when either is supplied.
    links.sort(key=lambda link: bool(
        isinstance(link, str) and re.match(r"https://(?:[^/]+\.)?google\.[^/]+/", link)
    ))
    for link in links:
        if not isinstance(link, str):
            continue
        try:
            url = urlsplit(link)
        except ValueError:
            continue
        host = url.hostname or ""
        if url.scheme != "https" or not host or url.username or url.password:
            continue
        if any(host == domain or host.endswith("." + domain) for domain in BUSINESS_DOMAINS):
            return None
        return source, link
    return None


FULFILLMENT_DESTINATION = re.compile(
    r"(?:available for |free |standard |express )?"
    r"(?:delivery (?:available |only )?(?:to|in|across)|(?:ships|shipping) (?:to|in|across)|"
    r"livraison (?:gratuite )?(?:disponible )?(?:a|en|vers)|"
    r"(?:in store |store )?(?:pickup|pick up) (?:available )?(?:at|in|from)|"
    r"retrait (?:en magasin )?(?:disponible )?a) (?P<destination>.+)"
)
GENERIC_DESTINATION = re.compile(
    r"(?:(?:your|a|un|votre|domicile|local|nearby|store|magasin|home|nationwide|today|tomorrow|most addresses|nearest store|next [0-9])\b|"
    r"(?:as little as|up to|moins de|sous)\b|"
    r"\d+(?: (?:to |a )?\d+)? (?:business |working |ouvrables? )?(?:days?|jours?|hours?|heures?|minutes?)\b)"
)
DESTINATION_SUFFIX = re.compile(
    r"^(?:the )| (?:only|seulement|uniquement)$| (?:by|within|between|sous|entre|pour) .+$"
)



COUNTRY_ALIASES = {
    "fr": {"France métropolitaine", "mainland France"},
    "gb": {"UK", "Great Britain", "Royaume-Uni"},
    "us": {"États-Unis"}, "de": {"Allemagne"}, "es": {"Espagne"},
    "it": {"Italie"}, "be": {"Belgique"}, "ch": {"Suisse"},
    "ae": {"UAE", "Émirats arabes unis"},
    "sa": {"KSA", "Arabie saoudite"},
}


def country_names(record):
    return {getattr(record, field) for field in ("name", "official_name", "common_name")
            if getattr(record, field, None)} | COUNTRY_ALIASES.get(record.alpha_2.lower(), set())


@lru_cache(maxsize=256)
def country_destination_patterns(country):
    local, foreign = set(), set()
    for record in pycountry.countries:
        names = {" ".join(brand_words(name)) for name in country_names(record)}
        (local if record.alpha_2.lower() == country else foreign).update(names)
    def pattern(names):
        return re.compile(r"\b(?:" + "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True)) + r")\b")
    return pattern(local or {country}), pattern(foreign - local)


def conflicts_with_country(row, country):
    """Reject explicit foreign-country destinations; city/postcode claims do not narrow search."""
    local, foreign = country_destination_patterns(country)
    for field in ("delivery", "shipping", "details_and_offers", "extensions"):
        values = row.get(field)
        values = [values] if isinstance(values, str) else values
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, str):
                continue
            match = FULFILLMENT_DESTINATION.fullmatch(" ".join(brand_words(value)))
            if match is None:
                continue
            destination = DESTINATION_SUFFIX.sub("", match["destination"])
            if local.search(destination):
                continue
            # Country codes qualify when they are the complete destination.
            record = (pycountry.countries.get(alpha_2=destination.upper()) if len(destination) == 2
                      else pycountry.countries.get(alpha_3=destination.upper()) if len(destination) == 3 else None)
            if foreign.search(destination) or (record is not None and record.alpha_2.lower() != country):
                return True
    return False


def location_evidence(city: str, country: str, postal_code: str | None) -> re.Pattern:
    country_record = pycountry.countries.get(alpha_2=country.upper())
    country_names = {country}
    if country_record is not None:
        country_names.update((country_record.name, country_record.alpha_3))
        if official_name := getattr(country_record, "official_name", None):
            country_names.add(official_name)
    country_names.update({
        "fr": {"France métropolitaine", "mainland France"},
        "gb": {"UK", "Great Britain", "Royaume-Uni"},
        "us": {"États-Unis"},
        "de": {"Allemagne"},
        "es": {"Espagne"},
        "it": {"Italie"},
        "be": {"Belgique"},
        "ch": {"Suisse"},
    }.get(country, ()))

    city_name = re.escape(" ".join(brand_words(city)))
    postcode = "".join(brand_words(postal_code or ""))
    # A postcode narrows an explicit postcode claim. City-only claims still qualify.
    postcode_pattern = r" ?".join(re.escape(char) for char in postcode) if postcode else r"\d{4,6}"
    locality = rf"(?:(?:{postcode_pattern}) )?{city_name}(?: (?:{postcode_pattern}))?"
    countries = "|".join(re.escape(" ".join(brand_words(name))) for name in sorted(country_names))
    return re.compile(rf"(?:{locality}(?: (?:{countries}))?|{countries})")


def conflicts_with_location(row: dict, evidence: re.Pattern) -> bool:
    # Only fulfillment details can provide a destination. Seller names, domains,
    # currency and generic shipping claims are not geographic evidence.
    seller = row.get("source")
    seller_name = " ".join(brand_words(seller)) if isinstance(seller, str) else ""
    for field in ("delivery", "shipping", "details_and_offers", "extensions"):
        values = row.get(field)
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, str):
                continue
            detail = " ".join(brand_words(value))
            match = FULFILLMENT_DESTINATION.fullmatch(detail)
            if match is None:
                continue
            destination = DESTINATION_SUFFIX.sub("", match["destination"])
            if (
                evidence.fullmatch(destination)
                or GENERIC_DESTINATION.match(destination)
                or destination == seller_name
            ):
                continue
            return True
    return False


RETAIL_CHAINS = {
    "ae": ("Carrefour", "LuLu Hypermarket", "Spinneys", "Union Coop", "Nesto Hypermarket"),
    "be": ("Colruyt", "Delhaize", "Carrefour"),
    "de": ("Edeka", "REWE", "Kaufland", "Lidl", "Aldi"),
    "eg": ("Carrefour", "Spinneys", "Hyper One", "Kazyon"),
    "es": ("Mercadona", "Carrefour", "Lidl", "Dia", "Alcampo"),
    "fr": ("E.Leclerc", "Carrefour", "Intermarché", "Auchan", "Super U", "Lidl", "Monoprix"),
    "gb": ("Tesco", "Sainsbury's", "Asda", "Morrisons", "Waitrose"),
    "it": ("Conad", "Coop", "Esselunga", "Lidl", "Eurospin"),
    "sa": ("Panda", "Al Othaim Markets", "LuLu Hypermarket", "Danube", "BinDawood", "Tamimi Markets"),
    "us": ("Walmart", "Kroger", "Albertsons", "Safeway", "Aldi"),
    "za": ("Shoprite", "Checkers", "Pick n Pay", "Woolworths", "SPAR"),
}


def retail_chain_name(retailer: str | None, country: str):
    seller = " ".join(brand_words(retailer or ""))
    for chain in RETAIL_CHAINS.get(country, ()):
        name = " ".join(brand_words(chain))
        if seller == name or seller.startswith(name + " "):
            return chain
    # Official aliases (for example Leclerc / E.Leclerc and Courses U / Super U)
    # represent the same configured chain even when the seller label differs.
    homepage = outlet_homepage(retailer, country, ())
    if homepage:
        for chain in RETAIL_CHAINS.get(country, ()):
            if homepage == outlet_homepage(chain, country, ()):
                return chain
    return None


def major_retailer(retailer: str | None, country: str) -> bool:
    return amazon_retailer(retailer, country) or retail_chain_name(retailer, country) is not None


def shopping_query(brand: str, language: str, country: str) -> str:
    return detergent_query(brand, language)


OFFICIAL_RETAILER_SITES = {
    "fr": {
        "carrefour": "https://www.carrefour.fr/",
        "e leclerc": "https://www.e.leclerc/",
        "leclerc": "https://www.e.leclerc/",
        "leclercdrive": "https://www.e.leclerc/",
        "intermarche": "https://www.intermarche.com/",
        "auchan": "https://www.auchan.fr/",
        "super u": "https://www.coursesu.com/",
        "hyper u": "https://www.coursesu.com/",
        "courses u": "https://www.coursesu.com/",
        "lidl": "https://www.lidl.fr/",
        "monoprix": "https://courses.monoprix.fr/",
    },
}


def outlet_homepage(retailer, country, links):
    seller = " ".join(brand_words(retailer or ""))
    if not seller:
        return None
    if amazon_retailer(retailer, country) and country in AMAZON_MARKETPLACES:
        return f"https://www.{AMAZON_MARKETPLACES[country]}/"
    for name, homepage in OFFICIAL_RETAILER_SITES.get(country, {}).items():
        if seller == name or seller.startswith(name + " "):
            return homepage
    seller_key = "".join(brand_words(retailer))
    for link in links:
        if not isinstance(link, str):
            continue
        try:
            parsed = urlsplit(link)
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError:
            continue
        if parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443):
            continue
        if re.search(r"(?:^|\\.)(?:google\\.[a-z.]+|bing\\.com|serpapi\\.com)$", host):
            continue
        # A matching merchant domain supplies evidence for sellers outside the registry.
        domain_key = "".join(brand_words(host.replace("www.", "")))
        if seller_key and seller_key in domain_key:
            return f"https://{host}/"
    return None


def offer_outlet_key(offer, country):
    """Group aliases of an outlet so label variations cannot bypass its cap."""
    retailer = offer.get("retailer")
    links = (offer.get("outlet_url"), offer.get("url"))
    if amazon_retailer(retailer, country) or any(amazon_domain(link) for link in links):
        return "amazon"
    chain = retail_chain_name(retailer, country)
    if chain:
        return "chain:" + " ".join(brand_words(chain))
    homepage = offer.get("outlet_url") or outlet_homepage(retailer, country, links)
    if homepage:
        host = (urlsplit(homepage).hostname or "").casefold().removeprefix("www.")
        return "site:" + host
    return "seller:" + " ".join(brand_words(retailer or ""))


def find_official_outlet(retailer, country, language, location):
    """Search for a missing homepage and let Kimi select a returned source."""
    if not retailer:
        return None
    location = country_location(country)
    key = getenv("SERPAPI_API_KEY")
    if not key:
        return None
    record = pycountry.countries.get(alpha_2=country.upper())
    country_name = record.name if record else country
    try:
        response = requests.get(
            "https://serpapi.com/search.json",
            params={
                "engine": "google", "q": f"{retailer} {country_name} official online store",
                "gl": country, "hl": language, "location": country_location(country), "api_key": key,
            },
            timeout=SEARCH_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        rows = data.get("organic_results", [])
        if data.get("error") or not isinstance(rows, list):
            return None
        candidates = []
        for row in rows[:8]:
            if not isinstance(row, dict):
                continue
            link = row.get("link")
            if not isinstance(link, str):
                continue
            try:
                parsed = urlsplit(link)
                host = parsed.hostname or ""
                port = parsed.port
            except ValueError:
                continue
            if parsed.scheme != "https" or not host or parsed.username or parsed.password or port not in (None, 443):
                continue
            if re.search(r"(?:^|\.)(?:google\.[a-z.]+|bing\.com|serpapi\.com|facebook\.com|instagram\.com|wikipedia\.org)$", host):
                continue
            candidates.append({
                "id": str(len(candidates)),
                "title": str(row.get("title") or "")[:200],
                "snippet": str(row.get("snippet") or "")[:600],
                "homepage": f"https://{host}/",
            })
        if not candidates:
            return None
        answer = call_hoplite_agent({
            "task": "outlet_homepage_lookup", "retailer": retailer,
            "country": country_name, "location": location, "candidates": candidates,
        }, pilot_mode=True)
        selected = answer.get("message") if isinstance(answer, dict) else None
        return next((candidate["homepage"] for candidate in candidates
                     if candidate["id"] == selected), None)
    except (requests.RequestException, ValueError, AttributeError, AgentError):
        logger.warning("Official outlet lookup failed for %s in %s", retailer, country)
        return None


def resolve_outlet_sites(offers, country, language, location):
    resolved = []
    for offer in offers:
        homepage = offer.get("outlet_url") or outlet_homepage(
            offer["retailer"], country, (offer["url"],),
        )
        resolved.append({**offer, "outlet_url": homepage})
    missing = {offer["retailer"] for offer in resolved
               if not offer["outlet_url"] and offer["retailer"]}
    # Resolve each seller once, concurrently, while retaining the original ranking.
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {seller: executor.submit(
            find_official_outlet, seller, country, language, location,
        ) for seller in missing}
        found = {seller: future.result() for seller, future in futures.items()}
    return [
        {**offer, "outlet_url": offer["outlet_url"] or found.get(offer["retailer"])}
        for offer in resolved
        if offer["outlet_url"] or found.get(offer["retailer"])
    ]


def retailer_domains(retailer, country):
    homepage = outlet_homepage(retailer, country, ())
    if not homepage:
        return ()
    host = (urlsplit(homepage).hostname or "").removeprefix("www.")
    if host == "courses.monoprix.fr":
        return ("monoprix.fr",)
    if host == "e.leclerc":
        return ("e.leclerc", "leclercdrive.fr")
    return (host,)


def combined_shopping_results(brand, language, location, country, key, *, refresh=False, postal_code=None, diagnostics=None):
    location = country_location(country)
    rows, errors = [], []
    query = shopping_query(brand, language, country)
    requested = brand_words(brand)
    def candidate_filter(row):
        return isinstance(row.get("title"), str) and matches_brand(row, row["title"], requested)
    with ThreadPoolExecutor(max_workers=min(10, len(RETAIL_CHAINS.get(country, ())) + 2)) as executor:
        jobs = []
        def submit(name, engine, text, function, *args, **kwargs):
            record = {"source": name, "engine": engine, "query": text, "status": "searching"}
            if diagnostics is not None:
                diagnostics.setdefault("queries", []).append(record)
            if function is retailer_site_results:
                kwargs["diagnostics"] = record
            jobs.append((name, record, executor.submit(function, *args, **kwargs)))
        submit("shopping", "google_shopping", query, shopping_results,
               query, location, country, language, key, refresh=refresh)
        amazon_market = AMAZON_MARKETPLACES.get(country)
        amazon_engine = "amazon" if amazon_market in DIRECT_AMAZON_DOMAINS else "google_shopping"
        amazon_query = query if amazon_engine == "amazon" else f"{query} {('site:' + amazon_market) if amazon_market else 'Amazon'}"
        submit("Amazon", amazon_engine, amazon_query, amazon_results,
               brand, language, location, country, key, refresh=refresh)
        for chain in RETAIL_CHAINS.get(country, ()):
            domains = retailer_domains(chain, country)
            if domains:
                site_terms = " OR ".join(f"site:{domain}" for domain in domains)
                site_query = f"{query} ({site_terms})" if len(domains) > 1 else f"{query} {site_terms}"
                submit(chain, "google", site_query, retailer_site_results,
                       site_query, chain, domains, location, country, language, key, refresh=refresh,
                       candidate_filter=candidate_filter)
            else:
                chain_query = f'{query} "{chain}"'
                submit(chain, "google_shopping_keyword_fallback", chain_query, shopping_results,
                       chain_query, location, country, language, key, refresh=refresh)
        for name, record, future in jobs:
            try:
                source_rows = future.result()
                record.update(status="complete", candidate_count=len(source_rows))
                record.setdefault("raw_count", len(source_rows))
                rows.extend({**row, "_search_source": name} if isinstance(row, dict) else row
                            for row in source_rows)
            except HTTPException as exc:
                errors.append(exc)
                record.update(status="failed", error=getattr(exc, "provider_error", "provider_unavailable"),
                              http_status=exc.status_code, upstream_status=getattr(exc, "provider_status", None))
                logger.warning("%s lookup unavailable for country %s", name, country)
    if len(errors) == len(jobs):
        errors[0].diagnostics = diagnostics
        raise errors[0]
    return rows


def enrich_product_rows(rows, requested, country, *, language="en", key=None, refresh=False, diagnostics=None):
    # Only configured official domains are fetched; redirects stay on those domains.
    domains = tuple({domain for chain in RETAIL_CHAINS.get(country, ())
                     for domain in retailer_domains(chain, country)})
    pending = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            continue
        if not matches_brand(row, row["title"], requested) or MULTIPACK.search(row["title"]) or consumer_offer(row) is None:
            continue
        counts, _ = wash_evidence(row)
        amount = row.get("extracted_price")
        has_price = isinstance(amount, (int, float)) and not isinstance(amount, bool) and isfinite(amount) and amount > 0
        if counts and has_price:
            continue
        link = next((row.get(field) for field in ("link", "product_link")
                     if official_url(row.get(field), domains)), None)
        if not link:
            row["_detail_status"] = "no_official_product_url"
            continue
        pending.setdefault(row.get("source") or "unknown", {}).setdefault(link, []).append(row)
    # Round-robin across retailers prevents the first merchant consuming the budget.
    queues = [list(group.items()) for group in pending.values()]
    chosen = {}
    while any(queues) and len(chosen) < 16:
        for queue in queues:
            if queue and len(chosen) < 16:
                link, related = queue.pop(0)
                chosen.setdefault(link, []).extend(related)
    def needs_data(row):
        amount = row.get("extracted_price")
        has_price = isinstance(amount, (int, float)) and not isinstance(amount, bool) and isfinite(amount) and amount > 0
        return not has_price, not bool(wash_evidence(row)[0])
    def owner_domains(link):
        return tuple(d for d in domains if official_url(link, (d,)))
    def indexed_candidate(candidate):
        return (isinstance(candidate.get("title"), str)
                and matches_brand(candidate, candidate["title"], requested)
                and not conflicts_with_country(candidate, country))
    if key and chosen:
        # Query each exact product once, fairly across retailer targets, before
        # depending on page access. Keep the existing price if only the count is missing.
        with ThreadPoolExecutor(max_workers=8) as executor:
            lookups = {}
            for link in list(chosen)[:8]:
                row = chosen[link][0]
                need_price, need_washes = needs_data(row)
                lookups[link] = executor.submit(
                    lookup_indexed_product, link, owner_domains(link), row["title"], country, language, key,
                    need_price=need_price, need_washes=need_washes, location=country_location(country),
                    candidate_filter=indexed_candidate, refresh=refresh,
                )
            for link, future in lookups.items():
                evidence = future.result()
                if diagnostics is not None:
                    diagnostics.setdefault("evidence_lookups", []).append({
                        "retailer": chosen[link][0].get("source"), "url": link,
                        **evidence.get("_indexed_lookup", {}),
                    })
                for row in chosen[link]:
                    need_price, _ = needs_data(row)
                    row.update({k: v for k, v in evidence.items() if k not in ("price", "extracted_price", "_price_source")})
                    if need_price and evidence.get("price"):
                        row.update({k: evidence[k] for k in ("price", "extracted_price", "_price_source")})
                    if not any(needs_data(row)):
                        row["_detail_status"] = "indexed_evidence_complete"
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {link: executor.submit(fetch_product_details, link, owner_domains(link)) for link in chosen
                   if any(any(needs_data(row)) for row in chosen[link])
                   and not all(row.get("_out_of_stock") for row in chosen[link])}
        for link, future in futures.items():
            detail = future.result()
            for row in chosen[link]:
                check = {"title": detail.get("_product_title", row["title"])}
                if detail.get("_product_brand"):
                    check["brand"] = detail["_product_brand"]
                if detail.get("_detail_status") == "verified_product" and not matches_brand(check, check["title"], requested):
                    row["_detail_status"] = "product_brand_mismatch"
                    row["_product_mismatch"] = True
                else:
                    row.update(detail)
    for queue in queues:
        for _, related in queue:
            for row in related:
                row["_detail_status"] = "detail_budget_exceeded"
    return rows


def consumer_rejection_reason(row):
    seller = " ".join(brand_words(str(row.get("source") or "")))
    metadata = " ".join(str(row.get(f) or "") for f in (
        "source", "title", "price", "snippet", "extensions", "tag", "badge", "details_and_offers", "seller", "seller_name", "offers", "_product_details", "_indexed_details"))
    if seller in BUSINESS_SELLERS:
        return "blocked_seller"
    if BUSINESS_ONLY.search(metadata) or "amazon business" in metadata.casefold():
        return "business_only"
    return "invalid_or_blocked_product_link"


def price_display_order(offer):
    return (Decimal(str(offer["price_per_wash"])),
            (offer.get("retailer") or "").casefold(), offer.get("title") or "")


def search_price_offers(brand, language, location, country, *, refresh=False, postal_code=None, preferences=None, provider="serpapi", search_context=None, on_partial=None):
    if provider == "kimi":
        if (search_context or {}).get('discovery_policy') == 'country_major_retailers_v1':
            from pilot_kimi_country import country_price_search
            return country_price_search(brand, language, country, search_context=search_context,
                                        preferences=preferences, on_partial=on_partial)
        from pilot_kimi_search import kimi_product_rows
        rows, diagnostics = kimi_product_rows(brand, language, country, preferences=preferences, search_context=search_context)
        result = select_price_offers(rows, brand, language, country, preferences=preferences, diagnostics=diagnostics)
        listings = collect_search_listings(rows, brand, country, provider='kimi')
        diagnostics['indicative_listing_count'] = sum(o.get('listed_price') is not None for o in listings)
        diagnostics['queries'][0].update(listing_count=len(listings), comparison_count=len(result['offers']))
        return {**result, 'kimi_listings': listings}
    if provider != "serpapi":
        raise HTTPException(422, "Unsupported price search provider")
    key = getenv("SERPAPI_API_KEY")
    if not key:
        raise HTTPException(503, "Shopping search is not configured")
    location = country_location(country)
    diagnostics = {"version": 2, "provider": "serpapi", "country": country, "queries": [], "candidates": []}
    rows = combined_shopping_results(
        brand, language, location, country, key, refresh=refresh, diagnostics=diagnostics,
    )
    requested_brand = brand_words(brand)
    rows = enrich_product_rows(rows, requested_brand, country, language=language, key=key,
                               refresh=refresh, diagnostics=diagnostics)
    result = select_price_offers(rows, brand, language, country, preferences=preferences, diagnostics=diagnostics)
    return {**result, 'serpapi_listings': collect_serpapi_listings(rows, brand, country),
            'serpapi_listings_origin': 'current_search'}


def choose_price_offers(offers, country, preferences, diagnostics, *, comparison_currency=None):
    """Apply currency, coverage, diversity and ordering to validated offers."""
    # Price ranking is meaningful only within a common currency.
    currency = comparison_currency or max((o["currency"] for o in offers), key=lambda c: sum(o["currency"] == c for o in offers), default=None)
    def rank(offer):
        return (
            not major_retailer(offer["retailer"], country),
            Decimal(str(offer["price_per_wash"])) / (1 + Decimal(str(min(
                (preferences or {}).get(" ".join(brand_words(offer["retailer"] or "")), 0) * 0.05, 0.15
            )))),
            offer["price_per_wash"],
        )
    eligible = offers
    ranked = sorted((o for o in offers if o["currency"] == currency), key=rank)
    # First reserve the best eligible offer from Amazon and every local major
    # outlet. A fixed five-result limit would hide chains in larger markets.
    offers = []
    outlet_counts = {}
    for offer in ranked:
        outlet = offer_outlet_key(offer, country)
        if outlet_counts.get(outlet) or not (
            outlet == "amazon" or major_retailer(offer["retailer"], country)
        ):
            continue
        offers.append(offer)
        outlet_counts[outlet] = 1
    # Keep every remaining eligible offer within the per-outlet caps.
    # A global five-extra cutoff can hide otherwise valid SerpApi outlets.
    for offer in ranked:
        if offer in offers:
            continue
        outlet = offer_outlet_key(offer, country)
        limit = 1 if outlet == "amazon" else 2
        if outlet_counts.get(outlet, 0) >= limit:
            continue
        offers.append(offer)
        outlet_counts[outlet] = outlet_counts.get(outlet, 0) + 1
    # Coverage/preferences determine inclusion; displayed prices always ascend globally.
    offers.sort(key=price_display_order)
    diagnostics["comparison_currency"] = currency
    selected = {o["_trace_index"] for o in offers}
    for offer in eligible:
        entry = diagnostics["candidates"][offer["_trace_index"]]
        if offer["_trace_index"] in selected:
            entry.update(decision="selected", reason=None)
        elif offer["currency"] != currency:
            entry.update(decision="rejected", reason="comparison_currency")
        else:
            entry.update(decision="rejected", reason="outlet_limit")
    for offer in offers:
        offer.pop("_trace_index", None)
        offer["price_per_wash"] = float(round(offer["price_per_wash"], 4))
        offer["preference_score"] = (preferences or {}).get(" ".join(brand_words(offer["retailer"] or "")), 0)
    return offers


def select_price_offers(rows, brand, language, country, *, preferences=None, diagnostics=None):
    """Apply the same consumer rules and price ordering to either search provider."""
    location = country_location(country)
    requested_brand = brand_words(brand)
    diagnostics = diagnostics if diagnostics is not None else {"version": 2, "queries": [], "candidates": []}

    offers = []
    seen_links = set()
    for row in rows:
        entry = {"decision": "rejected"}
        diagnostics["candidates"].append(entry)
        if not isinstance(row, dict):
            entry["reason"] = "invalid_result"
            continue
        entry.update(source=row.get("_search_source"), retailer=row.get("source"),
                     title=str(row.get("title") or "")[:500], url=str(row.get("link") or row.get("product_link") or "")[:2048],
                     detail_status=row.get("_detail_status"),
                     indexed_lookup_status=row.get("_indexed_lookup", {}).get("status"),
                     indexed_evidence_urls=row.get("_indexed_lookup", {}).get("evidence_urls", []))
        amount, price, title = row.get("extracted_price"), row.get("price"), row.get("title")
        consumer = consumer_offer(row)
        reason = None
        if row.get("second_hand_condition"):
            reason = "second_hand"
        elif row.get("_product_mismatch"):
            reason = "product_brand_mismatch"
        elif row.get("_out_of_stock"):
            reason = "out_of_stock"
        elif not isinstance(title, str):
            reason = "missing_title"
        elif NON_LIQUID.search(title):
            reason = "not_liquid_detergent"
        elif (MULTIPACK.search(title) or MULTIPACK.search(str(row.get("_product_title") or ""))
              or MULTIPACK.search(str(row.get("_indexed_title") or ""))):
            reason = "multipack"
        elif not matches_brand(row, title, requested_brand):
            reason = "brand_mismatch"
        elif consumer is None:
            reason = consumer_rejection_reason(row)
        elif conflicts_with_country(row, country) or amazon_country_conflict(row, country):
            reason = "country_conflict"
        elif row.get('_variant_uncertain'):
            reason = 'variant_uncertain'
        elif (not isinstance(amount, (int, float)) or isinstance(amount, bool)
              or not isfinite(amount) or amount <= 0 or not isinstance(price, str)):
            reason = "missing_or_invalid_pack_price"
        counts, evidence_source = wash_evidence(row)
        entry.update(wash_counts=sorted(counts), listed_price=price, price_source=row.get("_price_source"))
        if reason is None and len(counts) != 1:
            reason = "missing_wash_count" if not counts else "ambiguous_wash_count"
        if reason:
            entry["reason"] = reason
            continue
        retailer, link = consumer
        entry["url"] = link
        identity = offer_identity(link)
        if identity in seen_links:
            entry["reason"] = "duplicate"
            continue
        currency = re.sub(r"[\d.,\s]", "", price)
        currency = {"EUR": "€", "GBP": "£", "USD": "US$"}.get(currency, currency)
        if not currency:
            entry["reason"] = "missing_currency"
            continue
        washes = counts.pop()
        seen_links.add(identity)
        entry.update(decision="eligible", reason=None, wash_count=washes, wash_count_source=evidence_source)
        offers.append({
            "title": title, "retailer": retailer, "listed_price": price,
            "wash_count": washes, "currency": currency, "url": link,
            "price_per_wash": Decimal(str(amount)) / washes,
            "wash_count_source": evidence_source, "evidence_url": link,
            "price_source": row.get("_price_source", "shopping_result"),
            'price_status': price_status(row), 'variant_match': 'same_pack',
            "outlet_url": outlet_homepage(retailer, country, (row.get("link"), row.get("product_link"))),
            "_trace_index": len(diagnostics["candidates"]) - 1,
        })

    offers = choose_price_offers(offers, country, preferences, diagnostics)
    result = {"location": location, "reference_brand": brand, "reference_volume_l": 1.5, "country": country, "language": language, "offers": offers, "diagnostics": diagnostics,
              "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}
    return result


def shopping_message_with_urls(offers, message, language):
    """Assemble every bullet with prices and URLs from the verified search."""
    lines = [line.strip() for line in (message or "").splitlines() if line.strip()]
    valid_names = (
        len(lines) == len(offers)
        and all(line.startswith("- ") and len(line.split(" | ")) == 4 for line in lines)
    )
    per_use = "Par utilisation" if language == "fr" else "Per use"
    bullets = []
    for index, offer in enumerate(offers):
        name = (offer['title'] if offer.get('discovery_policy') == 'country_major_retailers_v1'
                else lines[index][2:].split(" | ")[0] if valid_names else offer["title"])
        name = " ".join(name.split())[:200]
        # Product and outlet labels are text; only prices use bold markup.
        name = re.sub(r"[\\`*{}\[\]<>|]", "", name)
        if offer.get('brand_match') == 'closest':
            name += ' (marque alternative)' if language == 'fr' else ' (alternative brand)'
        outlet = re.sub(r"[\\`*{}\[\]<>|]", "", " ".join((offer["retailer"] or "").split()))
        unavailable = 'indisponible' if language == 'fr' else 'unavailable'
        pack_price = (re.sub(r"([0-9][0-9.,]*)", r"**\1**", offer['listed_price']) if offer.get('listed_price')
                      else 'prix indisponible' if language == 'fr' else 'price unavailable')
        price_per_use = (f'{offer["currency"]}**{offer["price_per_wash"]:.4f}**'
                         if offer.get('price_per_wash') is not None else unavailable)
        indicative = 'indicatif' if language == 'fr' else 'indicative'
        if offer.get('listed_price') and price_status(offer) == 'indicative':
            pack_price += ' ('+indicative+')'
            if offer.get('price_per_wash') is not None:
                price_per_use += ' ('+indicative+')'
        outlet_text = f"**{outlet}** " if outlet else ""
        link_text = offer["outlet_url"]
        bullets.append(
            f'- {name} | Pack: {pack_price} | {per_use}: {price_per_use} | '
            f'{outlet_text}{link_text}'
        )
    return "\n".join(bullets), valid_names


def summarize_price_offers(result, language, country):
    result = with_serpapi_listings(result)
    brand = result["reference_brand"]
    location = country_location(country)
    offers = resolve_outlet_sites(sorted(result["offers"], key=price_display_order), country, language, location)
    if "diagnostics" in result:
        retained = {o["url"] for o in offers}
        trace = {**result["diagnostics"], "candidates": [dict(c) for c in result["diagnostics"]["candidates"]]}
        for candidate in trace["candidates"]:
            if candidate["decision"] == "selected" and candidate["url"] not in retained:
                candidate.update(decision="rejected", reason="official_outlet_url_unresolved")
        result = {**result, "diagnostics": trace}
    result = {**result, "offers": offers, "language": language, "location": location,
              "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
              "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}
    displayed = summary_listings(result)
    if not displayed:
        message = (
            f"Je n’ai trouvé aucune offre {brand} correspondant à votre recherche à {location} ({country.upper()})."
            if language == "fr"
            else f"I couldn’t find any {brand} offers matching your search in {location} ({country.upper()})."
        )
        return final_price_payload({**result, "message": message, "message_source": "fallback"}, language)

    message, source = oracle_copy(
        {
            "task": "shopping_update",
            "offers": [
                {
                    "product_title": " ".join(offer["title"].split()),
                    "pack_price": offer["listed_price"],
                    "price_per_use": offer["price_per_wash"],
                    "currency": offer["currency"],
                    'price_status': price_status(offer),
                    "outlet": offer["retailer"],
                    "url": offer["outlet_url"],
                }
                for offer in displayed
            ],
            "country": country,
            "location": location,
            "reference_brand": brand,
            "language": language,
        },
        None,
    )
    message, used_kimi_names = shopping_message_with_urls(displayed, message, language)
    return final_price_payload({
        **result, "message": message,
        'listing_policy_version': LISTING_POLICY_VERSION, 'summary_result_count': len(displayed),
        "message_source": source if used_kimi_names else "fallback",
    }, language)


def pilot_prices(brand, language, location, country, *, refresh=False, postal_code=None, preferences=None, provider="serpapi"):
    options = {"provider": provider} if provider != "serpapi" else {}
    result = search_price_offers(
        brand, language, location, country, refresh=refresh, preferences=preferences, **options,
    )
    return summarize_price_offers(result, language, country)

