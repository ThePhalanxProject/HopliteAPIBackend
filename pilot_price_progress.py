"""Progress snapshots for one pilot shopping search."""

import logging
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from time import monotonic
from queue import Empty, SimpleQueue

from sqlalchemy import update

from consumption import _to_utc
from database import SessionLocal
from models import PilotPriceSearch
from pilot_language import account_language
from pilot_preferences import preference_scores
from pilot_kimi_scope import COUNTRY_DISCOVERY_POLICY, latest_search_seed, country_search_context, merge_price_results, result_provider
from pilot_price_errors import price_failure_message, price_failure_result
from pilot_price_budget import PRICE_SEARCH_SECONDS, AgentCallAudit, price_agent_budget
from pilot_price_messages import final_price_payload
from pilot_price_listings import summary_listings, with_serpapi_listings, complete_listing_message, LISTING_POLICY_VERSION
from pilot_oracle import PriceSearch, search_price_offers, summarize_price_offers, price_display_order, shopping_message_with_urls, outlet_homepage, PRICE_ORDER_POLICY_VERSION, PILOT_LANGUAGE_POLICY_VERSION

logger = logging.getLogger(__name__)

KIMI_SEARCH_DEADLINE_SECONDS = PRICE_SEARCH_SECONDS


def kimi_waiting_message(language):
    return ("Je prépare d’autres résultats, encore un peu de patience."
            if language == "fr" else "I’m preparing more results—hang in there.")


def final_price_result(result, language, reason):
    """Finalize already available evidence without another paid agent request."""
    result = with_serpapi_listings(result)
    offers = [o for o in result.get('offers', []) if o.get('outlet_url')]
    displayed = summary_listings({**result, 'offers': offers})
    message, _ = shopping_message_with_urls(displayed, None, language)
    trace = {**(result.get('diagnostics') or {}), 'finalized_reason': reason,
             'deadline_seconds': PRICE_SEARCH_SECONDS}
    if reason == 'deadline_150_seconds':
        phase = 'summary' if result.get('summary_pending') else 'search'
        trace.update(deadline_phase=phase, kimi_status='summary_deadline' if phase == 'summary' else 'deadline_exceeded')
    code = next((q.get('error') for q in trace.get('queries', []) if isinstance(q, dict) and q.get('error')), None)
    payload = {**result, 'offers': offers, 'message': message or price_failure_message(language, 'kimi_timeout' if reason == 'deadline_150_seconds' else code),
               'message_source': 'fallback', 'language': language, 'diagnostics': trace,
               'temporary_results': False, 'summary_pending': False, 'search_phase': 'final',
               'language_policy_version': PILOT_LANGUAGE_POLICY_VERSION,
               'price_order_policy_version': PRICE_ORDER_POLICY_VERSION}
    payload.update(listing_policy_version=LISTING_POLICY_VERSION, summary_result_count=len(displayed))
    return ('complete', final_price_payload(payload, language)) if displayed else ('failed', payload)


def price_search_snapshot(search: PilotPriceSearch, now: datetime, *, language=None) -> dict:
    elapsed = (now - _to_utc(search.created_at)).total_seconds()
    result = search.result or {}
    status = search.status
    diagnostics = result.get("diagnostics") or {}
    primary = result.get("primary_provider") or (diagnostics.get("provider_routing") or {}).get("selected_provider") or diagnostics.get("provider")
    deadline = KIMI_SEARCH_DEADLINE_SECONDS if primary == "kimi" else 120
    if elapsed >= deadline and status in {"searching", "summarizing"}:
        status, result = final_price_result(result, language or result.get('language', 'en'),
                                            'deadline_150_seconds' if primary == 'kimi' else 'stale_search')

    if status in {"complete", "failed"}:
        stage = "final"
    elif elapsed >= 15:
        stage = "15_seconds"
    elif elapsed >= 5:
        stage = "5_seconds"
    else:
        stage = "initial"

    if status in {"searching", "summarizing"}:
        selected_language = language or result.get("language", "en")
        offers = summary_listings(result)
        if primary == "kimi" and result.get("temporary_results"):
            notice = kimi_waiting_message(selected_language)
        else:
            notice = ("Je prépare votre résumé." if selected_language == "fr" else "I’m preparing your summary.")
        if offers or primary == "kimi":
            bullets, _ = shopping_message_with_urls(offers, None, selected_language)
            result = {**result, "language": selected_language, 'summary_result_count': len(offers),
                      "message": notice + "\n\n" + bullets if offers else notice}

    if status == "failed":
        code = next((q.get("error") for q in (result.get("diagnostics") or {}).get("queries", [])
                     if isinstance(q, dict) and q.get("error")), None)
        selected_language = language or result.get("language", "en")
        result = {**result, "language": selected_language, "message": price_failure_message(selected_language, code),
                  "message_source": "unavailable"}
    if status == "complete":
        result = complete_listing_message(result, language or result.get("language", "en"))

    return {
        "search_id": search.id,
        "status_url": f"/pilot/prices/{search.id}",
        "stage": stage,
        "status": status,
        "offers": [],
        "message": None,
        "message_source": None,
        **result,
    }


def save_progress(search_id: str, status: str, result: dict | None = None) -> None:
    values = {"status": status}
    if result is not None:
        if status == "complete":
            result = final_price_payload(result, result.get("language", "en"))
        values["result"] = result
    with SessionLocal.begin() as db:
        db.execute(update(PilotPriceSearch).where(
            PilotPriceSearch.id == search_id,
            PilotPriceSearch.status.in_(("searching", "summarizing")),
        ).values(**values))


def _temporary_price_search(query, language, scores):
    result = search_price_offers(query.brand, language, query.city, query.country,
                                 refresh=query.refresh, postal_code=query.postal_code, preferences=scores)
    # Do not delay temporary offers with additional homepage or Kimi lookups.
    resolved = [{**o, 'outlet_url': o.get('outlet_url') or outlet_homepage(
        o['retailer'], query.country, (o.get('url'),))} for o in result['offers']]
    offers = [o for o in sorted(resolved, key=price_display_order) if o.get("outlet_url")]
    displayed = summary_listings({**result, 'offers': offers})
    trace = {**result.get('diagnostics', {}), 'serpapi_display': {
        'eligible_offer_count': len(result['offers']), 'displayed_offer_count': len(offers),
        'found_listing_count': len(result.get('serpapi_listings', [])), 'summary_result_count': len(displayed),
        'omitted': [{'retailer': o.get('retailer'), 'url': o.get('url'),
                     'reason': 'official_outlet_url_unresolved'} for o in resolved if not o.get('outlet_url')],
    }}
    message, _ = shopping_message_with_urls(displayed, None, language)
    notice = kimi_waiting_message(language)
    return {**result, "offers": offers, "diagnostics": trace, "language": language,
            "message": notice + "\n\n" + message if displayed else notice,
            "message_source": "fallback", "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
            "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}


def _run_kimi_with_provisional(search_id, query, language, scores, routing, *, budget_seconds=PRICE_SEARCH_SECONDS, previous_search=None):
    """Publish unchanged SerpApi first, then append country-led broad Kimi discoveries."""
    started = monotonic()
    deadline = started + max(0, budget_seconds)
    audit = AgentCallAudit()
    provisional = None
    discovered = None
    errors = {}
    timings = {}
    context = None
    partials = SimpleQueue()
    latest = {"reference_brand": query.brand, "country": query.country, "language": language,
              "primary_provider": "kimi", "offers": [], "message": kimi_waiting_message(language),
              "message_source": "fallback", "temporary_results": True, "search_phase": "waiting_for_kimi"}
    pool = ThreadPoolExecutor(max_workers=2)

    def discover(context):
        with price_agent_budget(deadline, "search", audit):
            return search_price_offers(query.brand, language, query.city, query.country,
                                       refresh=query.refresh, postal_code=query.postal_code,
                                       preferences=scores, provider="kimi", search_context=context,
                                       on_partial=partials.put)

    def summarize(raw):
        with price_agent_budget(deadline, "summary", audit):
            return summarize_price_offers(raw, language, query.country)

    def stamped(raw, active=None, state="searching"):
        trace = ((raw.get("diagnostics") if discovered is not None else None) or (discovered or {}).get("diagnostics")
                 or getattr(errors.get("kimi"), "diagnostics", None) or {
                     "version": 2, "provider": "kimi",
                     "queries": [{"source": "Kimi", "engine": "hostman_agent_web_search", "status": state}],
                 })
        trace = {**trace, "provider": "kimi", "provider_routing": routing,
                 "active_result_provider": active, "kimi_status": state,
                 "kimi_attempt": 1, "max_search_attempts": 1,
                 "elapsed_seconds": round(monotonic() - started, 3),
                 "deadline_seconds": PRICE_SEARCH_SECONDS, "timings_seconds": dict(timings),
                 "kimi_calls": audit.snapshot(),
                 "billing_verification": "check_hostman_activity; missing_usage_is_unknown_not_zero"}
        if provisional is not None:
            trace["provisional_search"] = provisional.get("diagnostics", {})
        if context is not None:
            trace["search_scope"] = context
        if discovered is None and provisional is not None:
            trace["candidates"] = provisional.get("diagnostics", {}).get("candidates", [])
        if errors.get("kimi") is not None:
            trace["kimi_attempts"] = [{"attempt": 1, "diagnostics": getattr(errors["kimi"], "diagnostics", None)}]
        return {**raw, "primary_provider": "kimi", "diagnostics": trace}

    def finalize(reason):
        active = result_provider(latest) if discovered is not None else "serpapi" if provisional is not None else None
        state = "failed" if errors.get("kimi") else "summarizing" if discovered is not None else "searching"
        payload = stamped(latest, active, state)
        status, payload = final_price_result(payload, language, reason)
        save_progress(search_id, status, payload)

    def publish_partials():
        nonlocal discovered, latest
        while True:
            try:
                raw = partials.get_nowait()
            except Empty:
                break
            discovered = raw
            combined = merge_price_results(provisional, raw, query.country, scores)
            latest = {**combined, 'temporary_results': True, 'summary_pending': False,
                      'search_phase': 'searching_retailers'}
            save_progress(search_id, 'searching', stamped(latest, result_provider(latest), 'searching'))

    futures = {}
    try:
        if budget_seconds <= 0:
            finalize("deadline_150_seconds")
            return
        futures = {pool.submit(_temporary_price_search, query, language, scores): "serpapi"}
        while futures:
            publish_partials()
            remaining = deadline - monotonic()
            if remaining <= 0:
                finalize("deadline_150_seconds")
                return
            completed, _ = wait(futures, timeout=min(5, remaining), return_when=FIRST_COMPLETED)
            publish_partials()
            if not completed:
                current = "summarizing" if discovered is not None else "searching"
                save_progress(search_id, current, stamped(latest,
                    result_provider(latest) if discovered is not None else "serpapi" if provisional is not None else None, current))
                continue
            future = next(iter(completed))
            provider = futures.pop(future)
            if monotonic() >= deadline:
                finalize("deadline_150_seconds")
                return
            try:
                raw = future.result()
            except Exception as exc:
                logger.warning("Pilot price search %s %s phase failed (%s)", search_id, provider, type(exc).__name__)
                errors[provider] = exc
                timings[provider + "_finished_at_seconds"] = round(monotonic() - started, 3)
                if provider == "kimi_summary":
                    finalize("kimi_summary_unavailable")
                    return
                if provider == "kimi":
                    finalize("kimi_search_unavailable")
                    return
                if provider == "serpapi":
                    context = country_search_context(query.country, previous_search=previous_search)
                    timings["kimi_search_started_at_seconds"] = round(monotonic() - started, 3)
                    futures[pool.submit(discover, context)] = "kimi"
                continue
            if provider == "kimi":
                discovered = raw
                raw = merge_price_results(provisional, raw, query.country, scores)
                timings["kimi_search_seconds"] = round(monotonic() - started - timings["kimi_search_started_at_seconds"], 3)
                if raw.get('discovery_policy') == COUNTRY_DISCOVERY_POLICY:
                    # Product titles/quotes already came from Kimi's live lookups.
                    # Format them directly so a second model cannot omit or
                    # rename findings, and do not spend another summary call.
                    partial = any(q.get('status') in ('failed', 'deadline_exceeded')
                                  for q in (raw.get('diagnostics') or {}).get('queries', []))
                    latest = {**raw, 'summary_mode': 'returned_search_findings'}
                    payload = stamped(latest, result_provider(latest), 'partial' if partial else 'complete')
                    status, payload = final_price_result(payload, language, 'country_lookup_complete')
                    save_progress(search_id, status, payload)
                    return
                offers = [o for o in raw.get("offers", []) if o.get("outlet_url")]
                displayed = summary_listings(raw)
                bullets, _ = shopping_message_with_urls(displayed, None, language)
                notice = ("J’ai trouvé des offres et je prépare votre résumé."
                          if language == "fr" else "I’ve found offers and I’m preparing your summary.")
                latest = {**raw, "offers": offers, "message": notice + "\n\n" + bullets if displayed else notice,
                          "message_source": "fallback", "temporary_results": False, "summary_pending": True,
                          "search_phase": "summarizing_kimi", "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
                          "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}
                save_progress(search_id, "summarizing", stamped(latest, result_provider(latest), "summarizing"))
                if deadline - monotonic() <= 1:
                    finalize("deadline_150_seconds")
                    return
                timings["kimi_summary_started_at_seconds"] = round(monotonic() - started, 3)
                futures[pool.submit(summarize, raw)] = "kimi_summary"
                continue
            if provider == "kimi_summary":
                timings["kimi_summary_seconds"] = round(monotonic() - started - timings["kimi_summary_started_at_seconds"], 3)
                partial = any(q.get('status') in ('failed', 'deadline_exceeded')
                              for q in (raw.get('diagnostics') or {}).get('queries', []))
                final = stamped(raw, result_provider(raw), "partial" if partial else "complete")
                save_progress(search_id, "complete", {**final, "temporary_results": False,
                    "summary_pending": False, "search_phase": "complete"})
                return
            provisional = raw
            latest = {**raw, "temporary_results": True, "search_phase": "waiting_for_kimi"}
            if errors.get("kimi") is not None:
                finalize("kimi_search_unavailable")
                return
            context = country_search_context(query.country, raw.get("offers", []), previous_search)
            save_progress(search_id, "searching", stamped(latest, "serpapi", "searching"))
            timings["kimi_search_started_at_seconds"] = round(monotonic() - started, 3)
            futures[pool.submit(discover, context)] = "kimi"
        finalize("no_results")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def run_price_search(search_id: str, query: PriceSearch, language: str, *, provider="serpapi", routing=None) -> None:
    with SessionLocal() as db:
        search = db.get(PilotPriceSearch, search_id)
        if search is None:
            return
        scores = preference_scores(db, search.user_id, query.brand, query.country)
        previous_search = latest_search_seed(db, search.user_id, search_id, query.brand, query.country) if provider == "kimi" else None
        elapsed = (datetime.now(timezone.utc) - _to_utc(search.created_at)).total_seconds()
    if provider == "kimi":
        _run_kimi_with_provisional(search_id, query, language, scores, routing,
                                    budget_seconds=max(0, PRICE_SEARCH_SECONDS - elapsed), previous_search=previous_search)
        return
    try:
        provider_options = {"provider": provider} if provider != "serpapi" else {}
        result = search_price_offers(
            query.brand, language, query.city, query.country,
            refresh=query.refresh, postal_code=query.postal_code, preferences=scores, **provider_options,
        )
    except Exception as exc:
        logger.warning("Pilot price search %s failed (%s)", search_id, type(exc).__name__)
        trace = getattr(exc, "diagnostics", None)
        if routing is not None:
            trace = {**(trace or {}), "provider": provider, "provider_routing": routing}
        save_progress(search_id, "failed", price_failure_result(query.brand, query.country, language, trace))
        return

    if routing is not None:
        result = {**result, "diagnostics": {**result.get("diagnostics", {}), "provider_routing": routing}}
    if result["offers"] or result.get('serpapi_listings'):
        save_progress(search_id, "summarizing", result)
    try:
        result = summarize_price_offers(result, language, query.country)
    except Exception as exc:
        logger.warning("Pilot price summary %s failed (%s)", search_id, type(exc).__name__)
        result = {**result, "offers": [offer for offer in result["offers"] if offer.get("outlet_url")],
                  "message": None, "message_source": "unavailable"}
    save_progress(search_id, "complete", result)


def translate_price_search(search_id, language):
    """Translate a saved search without repeating its shopping request."""
    with SessionLocal() as db:
        search = db.get(PilotPriceSearch, search_id)
        if search is None or not search.result:
            return
        result = dict(search.result)
    try:
        translated = summarize_price_offers(result, language, result["country"])
    except Exception as exc:
        logger.warning("Price translation %s failed (%s)", search_id, type(exc).__name__)
        translated = {**result, "message": None, "message_source": "unavailable"}
    with SessionLocal.begin() as db:
        search = db.get(PilotPriceSearch, search_id, with_for_update=True)
        if search is not None and search.result.get("language") == language:
            search.result = translated
            search.status = "complete"

