"""Backend-controlled experiment; existing Primio requests keep their contract."""
from os import getenv

from fastapi import HTTPException


DEFAULT_KIMI_TEST_PARTICIPANTS = frozenset({"SMOKE-A"})


def price_search_routing(participant_code, requested=None):
    setting = getenv("PILOT_KIMI_TEST_PARTICIPANTS", "").strip()
    disabled = setting.casefold() == "off"
    opted_in = set() if disabled else DEFAULT_KIMI_TEST_PARTICIPANTS | {
        code.strip() for code in setting.split(",") if code.strip()
    }
    if requested is not None:
        provider = requested
        reason = "explicit_request"
    elif participant_code in opted_in:
        provider = "kimi"
        reason = "default_test_account" if participant_code in DEFAULT_KIMI_TEST_PARTICIPANTS else "environment_opt_in"
    else:
        provider = "serpapi"
        reason = "experiment_disabled" if disabled else "default_serpapi"
    if provider not in {"serpapi", "kimi"}:
        raise HTTPException(422, "Unsupported price search provider")
    return provider, {"selected_provider": provider, "requested_provider": requested, "reason": reason}


def price_search_provider(participant_code, requested=None):
    return price_search_routing(participant_code, requested)[0]
