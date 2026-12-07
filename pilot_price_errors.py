"""User-facing price failures retain the ordinary result fields and language."""
from pilot_amazon import country_location


def price_failure_message(language, code=None):
    messages = {
        "kimi_token_limit_exceeded": (
            "The price search service is temporarily unavailable.",
            "Le service de recherche des prix est temporairement indisponible.",
        ),
        "kimi_payment_required": (
            "The price search service is temporarily unavailable.",
            "Le service de recherche des prix est temporairement indisponible.",
        ),
        "kimi_timeout": (
            "Kimi’s price search timed out. Please try again.",
            "La recherche des prix par Kimi a pris trop de temps. Veuillez réessayer.",
        ),
        "kimi_rate_limited": (
            "The price search service is busy. Please try again shortly.",
            "Le service de recherche des prix est très sollicité. Veuillez réessayer dans un instant.",
        ),
        "kimi_non_json_response": (
            "Kimi did not return usable price results. Please try again.",
            "Kimi n’a pas renvoyé de résultats de prix exploitables. Veuillez réessayer.",
        ),
        "kimi_invalid_http_json": (
            "Kimi did not return usable price results. Please try again.",
            "Kimi n’a pas renvoyé de résultats de prix exploitables. Veuillez réessayer.",
        ),
        "kimi_response_incomplete": (
            "Kimi’s price search did not finish. Please try again.",
            "La recherche des prix par Kimi ne s’est pas terminée. Veuillez réessayer.",
        ),
        "live_search_not_reported": (
            "Kimi did not confirm a live price search. Please try again.",
            "Kimi n’a pas confirmé de recherche de prix en ligne. Veuillez réessayer.",
        ),
    }
    default = (
        "The price search is temporarily unavailable. Please try again later.",
        "La recherche des prix est temporairement indisponible. Veuillez réessayer plus tard.",
    )
    return messages.get(code, default)[1 if language == "fr" else 0]


def price_failure_result(brand, country, language, diagnostics=None):
    trace = diagnostics or {}
    queries = trace.get("queries") or []
    code = next((q.get("error") for q in queries if isinstance(q, dict) and q.get("error")), None)
    return {
        "reference_brand": brand, "country": country, "location": country_location(country),
        "language": language, "offers": [], "message": price_failure_message(language, code),
        "message_source": "unavailable", "diagnostics": trace,
    }
