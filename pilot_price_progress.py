"""Progress snapshots for one pilot shopping search."""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from sqlalchemy import update

from consumption import _to_utc
from database import SessionLocal
from models import PilotPriceSearch
from pilot_language import account_language
from pilot_preferences import preference_scores
from pilot_price_errors import price_failure_message, price_failure_result
from pilot_oracle import PriceSearch, search_price_offers, summarize_price_offers, price_display_order, shopping_message_with_urls, PRICE_ORDER_POLICY_VERSION, PILOT_LANGUAGE_POLICY_VERSION

logger = logging.getLogger(__name__)


def price_search_snapshot(search: PilotPriceSearch, now: datetime, *, language=None) -> dict:
    elapsed = (now - _to_utc(search.created_at)).total_seconds()
    result = search.result or {}
    status = search.status
    diagnostics = result.get("diagnostics") or {}
    primary = result.get("primary_provider") or (diagnostics.get("provider_routing") or {}).get("selected_provider") or diagnostics.get("provider")
    deadline = 600 if primary == "kimi" else 120
    if elapsed >= deadline and status in {"searching", "summarizing"}:
        result = {**result, "offers": [offer for offer in result.get("offers", []) if offer.get("outlet_url")]}
        status = "complete" if result["offers"] else "failed"
        if status == "complete":
            result = {**result, "message_source": "unavailable"}
            if primary == "kimi":
                notice = ("La recherche complète n’a pas abouti. Voici les offres disponibles."
                          if (language or result.get("language")) == "fr"
                          else "The full search could not finish. These are the available offers.")
                message = (result.get("message") or "").split("\n\n", 1)[-1]
                result = {**result, "temporary_results": False, "search_phase": "timeout_fallback",
                          "message": notice + ("\n\n" + message if message else "")}

    if status in {"complete", "failed"}:
        stage = "final"
    elif elapsed >= 15:
        stage = "15_seconds"
    elif elapsed >= 5:
        stage = "5_seconds"
    else:
        stage = "initial"

    if status == "failed":
        code = next((q.get("error") for q in (result.get("diagnostics") or {}).get("queries", [])
                     if isinstance(q, dict) and q.get("error")), None)
        selected_language = language or result.get("language", "en")
        result = {**result, "language": selected_language, "message": price_failure_message(selected_language, code),
                  "message_source": "unavailable"}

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
        values["result"] = result
    with SessionLocal.begin() as db:
        db.execute(update(PilotPriceSearch).where(
            PilotPriceSearch.id == search_id
        ).values(**values))


def _temporary_price_search(query, language, scores):
    result = search_price_offers(query.brand, language, query.city, query.country,
                                 refresh=query.refresh, postal_code=query.postal_code, preferences=scores)
    # Do not delay temporary offers with additional homepage or Kimi lookups.
    offers = [o for o in sorted(result["offers"], key=price_display_order) if o.get("outlet_url")]
    message, _ = shopping_message_with_urls(offers, None, language)
    notice = ("Résultats provisoires. La recherche complète est en cours."
              if language == "fr" else "Temporary results. The full search is still running.")
    return {**result, "offers": offers, "language": language,
            "message": notice + "\n\n" + message if offers else notice,
            "message_source": "fallback", "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
            "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}


def _run_kimi_with_provisional(search_id, query, language, scores, routing):
    """One coordinator owns writes, so a late temporary result cannot overwrite Kimi."""
    provisional = None
    kimi_error = None
    temporary_error = None
    pool = ThreadPoolExecutor(max_workers=2)

    def kimi_search():
        result = search_price_offers(query.brand, language, query.city, query.country,
                                     refresh=query.refresh, postal_code=query.postal_code,
                                     preferences=scores, provider="kimi")
        try:
            return summarize_price_offers(result, language, query.country)
        except Exception as exc:
            logger.warning("Pilot Kimi summary %s failed (%s)", search_id, type(exc).__name__)
            offers = [o for o in result["offers"] if o.get("outlet_url")]
            message, _ = shopping_message_with_urls(offers, None, language)
            return {**result, "offers": offers, "message": message or price_failure_message(language),
                    "message_source": "fallback", "language_policy_version": PILOT_LANGUAGE_POLICY_VERSION,
                    "price_order_policy_version": PRICE_ORDER_POLICY_VERSION}

    futures = {pool.submit(kimi_search): "kimi",
               pool.submit(_temporary_price_search, query, language, scores): "serpapi"}

    def temporary_result(final=False):
        trace = getattr(kimi_error, "diagnostics", None) or {
            "version": 2, "provider": "kimi", "queries": [
                {"source": "Kimi", "engine": "hostman_agent_web_search", "status": "searching"}],
        }
        trace = {**trace, "provider": "kimi", "provider_routing": routing,
                 "active_result_provider": "serpapi", "kimi_status": "failed" if final else "searching",
                 "provisional_search": provisional.get("diagnostics", {}),
                 "candidates": provisional.get("diagnostics", {}).get("candidates", [])}
        message = provisional["message"]
        if final:
            notice = ("La recherche complète n’a pas abouti. Voici les offres disponibles."
                      if language == "fr" else "The full search could not finish. These are the available offers.")
            message = notice + "\n\n" + message.split("\n\n", 1)[-1] if provisional["offers"] else notice
        return {**provisional, "message": message, "primary_provider": "kimi", "diagnostics": trace,
                "temporary_results": not final, "search_phase": "fallback" if final else "waiting_for_kimi"}

    try:
        for future in as_completed(futures):
            provider = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                logger.warning("Pilot price search %s %s phase failed (%s)", search_id, provider, type(exc).__name__)
                if provider == "kimi":
                    kimi_error = exc
                    if provisional is not None and provisional.get("offers"):
                        save_progress(search_id, "complete", temporary_result(final=True))
                        return
                else:
                    temporary_error = exc
                continue
            if provider == "kimi":
                trace = {**result.get("diagnostics", {}), "provider_routing": routing,
                         "active_result_provider": "kimi", "kimi_status": "complete"}
                if provisional is not None:
                    trace["provisional_search"] = provisional.get("diagnostics", {})
                elif temporary_error is not None:
                    trace["provisional_search"] = getattr(temporary_error, "diagnostics", None)
                save_progress(search_id, "complete", {**result, "diagnostics": trace,
                    "primary_provider": "kimi", "temporary_results": False, "search_phase": "complete"})
                return
            provisional = result
            if kimi_error is not None:
                if provisional.get("offers"):
                    save_progress(search_id, "complete", temporary_result(final=True))
                    return
            else:
                save_progress(search_id, "searching", temporary_result())
        # Neither provider produced usable results; retain a visible localized error.
        trace = {**(getattr(kimi_error, "diagnostics", None) or {}), "provider": "kimi",
                 "provider_routing": routing, "kimi_status": "failed",
                 "provisional_search": (provisional or {}).get("diagnostics") or getattr(temporary_error, "diagnostics", None)}
        save_progress(search_id, "failed", {**price_failure_result(query.brand, query.country, language, trace),
                                           "primary_provider": "kimi", "temporary_results": False})
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def run_price_search(search_id: str, query: PriceSearch, language: str, *, provider="serpapi", routing=None) -> None:
    with SessionLocal() as db:
        search = db.get(PilotPriceSearch, search_id)
        if search is None:
            return
        scores = preference_scores(db, search.user_id, query.brand, query.country)
    if provider == "kimi":
        _run_kimi_with_provisional(search_id, query, language, scores, routing)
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
    if result["offers"]:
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

