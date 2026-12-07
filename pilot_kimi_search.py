"""Experimental Kimi web discovery, normalized into the existing price contract.

Source excerpts are agent-reported, not independently fetched/verified. The test
trace preserves that distinction; an agent assertion is not a trusted tool log.
"""
import re
from os import getenv
from datetime import datetime, timezone
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException

from agent import AgentError, KIMI_SEARCH_PROMPT_VERSION, call_kimi_search_agent
from pilot_product_evidence import exact_price, official_url, same_product, text_prices, wash_evidence
from pilot_kimi_scope import focused_search_context
from pilot_price_listings import NON_LIQUID


def kimi_product_rows(brand, language, country, *, preferences=None, search_context=None):
    # Import at call time so both providers can share the same validation module.
    from pilot_amazon import country_location
    from pilot_amazon import offer_identity
    from pilot_oracle import outlet_homepage, retailer_domains, retail_chain_name

    context = focused_search_context(country) if search_context is None else search_context
    targets = context['retailer_targets']
    target_names = {t['retailer'] for t in targets}
    known_ids = {offer_identity(url) for url in context.get('known_offer_urls', [])}
    queries = [f"{brand} liquid detergent", f"{brand} lessive liquide"]
    now = datetime.now(timezone.utc).isoformat()
    request = {
        "reference_brand": brand, "country": country, "location": country_location(country),
        "language": language, "requested_at": now, "queries": queries,
        **context,
        "preference_scores": preferences or {},
    }
    query = {"source": "Kimi", "engine": "hostman_agent_web_search", "query": queries,
             "status": "searching", "prompt_version": KIMI_SEARCH_PROMPT_VERSION}
    diagnostics = {"version": 2, "provider": "kimi", "experimental": True, "country": country,
                   "requested_at": now, "queries": [query], "candidates": [],
                   "search_scope": context,
                   "search_agent_kind": "dedicated" if getenv('HOSTMAN_KIMI_SEARCH_ACCESS_ID') else "shared_oracle",
                   "evidence_origin": "agent_reported_not_independently_verified"}

    if not targets:
        query.update(status="skipped", reason="no_uncovered_major_retailers", elapsed_seconds=0)
        diagnostics['discovery_skipped'] = True
        return [], diagnostics

    def fail(status, code, message):
        query.update(status="failed", error=code)
        exc = HTTPException(status, message)
        exc.diagnostics = diagnostics
        raise exc

    start = monotonic()
    try:
        result = call_kimi_search_agent(request)
    except AgentError as exc:
        query["elapsed_seconds"] = round(monotonic() - start, 3)
        code = getattr(exc, "code", "kimi_agent_unavailable")
        query["upstream_status"] = getattr(exc, "upstream_status", None)
        query["finish_reason"] = getattr(exc, "finish_reason", None)
        for field in ("upstream_code", "provider_status", "upstream_detail", "upstream_request_id", "response_kind"):
            value = getattr(exc, field, None)
            if value is not None:
                query[field] = value
        fail(502, code, "Kimi web search is unavailable; check the search agent configuration")
    query["elapsed_seconds"] = round(monotonic() - start, 3)
    query['response_kind'] = ('offers' if isinstance(result, dict) and isinstance(result.get('offers'), list)
                              else 'message_only' if isinstance(result, dict) and 'message' in result
                              else 'unrecognized_json')
    if not isinstance(result, dict) or result.get("web_search_performed") is not True:
        fail(503, "live_search_not_reported", "Kimi did not report a live web search; enable Web Search for the agent")
    diagnostics["live_search_reported"] = True
    checks = result.get("retailer_checks", [])
    diagnostics["retailer_checks"] = [
        {"retailer": str(c.get("retailer") or "")[:100], "status": c.get("status")}
        for c in checks[:30] if isinstance(c, dict) and isinstance(c.get("status"), str)
        and c["status"] in {"found", "not_found", "unavailable"}
    ] if isinstance(checks, list) else []
    offers = result.get("offers")
    if not isinstance(offers, list) or len(offers) > max(24, 2 * len(targets)):
        fail(502, "invalid_kimi_response", "Kimi returned an invalid offer list")
    query["raw_count"] = len(offers)
    rows = []
    for offer in offers:
        reason = None
        if not isinstance(offer, dict):
            diagnostics["candidates"].append({"source": "Kimi", "decision": "rejected", "reason": "invalid_result"})
            continue
        title, retailer, link = (offer.get(f) for f in ("product_title", "retailer", "product_url"))
        evidence_price, evidence_wash = offer.get("price_evidence"), offer.get("wash_evidence")
        amount, currency, count = offer.get("pack_price"), offer.get("currency"), offer.get("wash_count")
        price = exact_price(amount, currency) if isinstance(currency, str) else None
        if not isinstance(title, str) or not isinstance(retailer, str) or not title.strip() or not retailer.strip():
            reason = "missing_title_or_retailer"
        if reason is None and retail_chain_name(retailer, country) not in target_names:
            reason = "outside_requested_retailers"
        if reason is None and isinstance(link, str) and offer_identity(link) in known_ids:
            reason = "already_found_by_serpapi"
        homepage = outlet_homepage(retailer, country, (link,)) if reason is None else None
        domains = (retailer_domains(retailer, country) or (urlsplit(homepage).hostname,)) if homepage else ()
        if reason is None and (not domains or not official_url(link, domains)):
            reason = "outside_official_domain"
        if reason is None and 'country' in offer and (not isinstance(offer['country'], str) or offer['country'].lower() != country):
            reason = "country_conflict"
        if reason is None and not price:
            reason = "missing_or_invalid_pack_price"
        if isinstance(count, str) and count.isdigit():
            count = int(count)
        source_text = offer.get('source_text')
        unified_source = isinstance(source_text, str) and 0 < len(source_text.strip()) <= 3000
        uncertain = offer.get('variant_match') == 'uncertain' or bool(isinstance(source_text, str) and re.search(
            r'\b(?:may|might|could|possibly|peut|pourrait)\b.{0,100}\bvariant(?:e)?s?\b|'
            r'\bvariant(?:e)?s?\b.{0,50}\b(?:uncertain|incertain|different|différent)', source_text, re.I))
        if unified_source and count is None:
            found_counts, _ = wash_evidence({'title': title, 'snippet': source_text})
            if len(found_counts) == 1:
                count = found_counts.pop()
        if reason is None and not (count is None and unified_source) and (isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 9999):
            reason = "missing_wash_count"
        quotes = []
        if reason is None and unified_source:
            # One live search excerpt can carry both facts. No page fetch,
            # duplicate evidence objects or exact product-title match is needed.
            quotes = [source_text.strip(), source_text.strip()]
        elif reason is None:
            for evidence in (evidence_price, evidence_wash):
                if (not isinstance(evidence, dict) or not isinstance(evidence.get("quote"), str)
                        or not 1 <= len(evidence["quote"]) <= 1500
                        or not same_product(evidence.get("url"), link, domains)):
                    reason = "missing_same_product_evidence"
                    break
                quotes.append(evidence["quote"])
        if reason is None:
            parsed_prices, _ = text_prices(quotes[0])
            parsed_counts, _ = wash_evidence({"title": title if unified_source else None, "snippet": quotes[1]})
            if len(parsed_prices) != 1 or price["price"] not in parsed_prices:
                reason = "price_evidence_mismatch"
            elif count is not None and not uncertain and parsed_counts != {count}:
                reason = "wash_evidence_mismatch"
        if reason is None and NON_LIQUID.search(title + ' ' + ' '.join(quotes)):
            reason = "not_liquid_detergent"
        if reason is not None:
            diagnostics["candidates"].append({
                "source": "Kimi", "retailer": str(retailer or "")[:100], "title": str(title or "")[:500],
                "url": str(link or "")[:2048], "decision": "rejected", "reason": reason,
            })
            continue
        rows.append({
            "title": title, "source": retailer, "link": link, "product_link": link,
            **price, "snippet": " ".join(quotes), "_search_source": "Kimi",
            '_variant_uncertain': uncertain,
            "_price_source": "kimi_web_search_reported", "_out_of_stock": (
                offer.get("availability") == "out_of_stock"
                or bool(re.search(r"\b(?:out of stock|produit indisponible|currently unavailable)\b", " ".join(quotes), re.I))),
        })
        diagnostics.setdefault("evidence_lookups", []).append({
            "retailer": retailer, "url": link, "status": "agent_reported", "received_at": now,
            "price_quote": quotes[0], "wash_quote": quotes[1],
            "evidence_format": "search_excerpt" if unified_source else "legacy_two_quotes",
            "evidence_urls": [link] if unified_source else [evidence_price["url"], evidence_wash["url"]],
        })
    query.update(status="complete", candidate_count=len(rows))
    return rows, diagnostics
