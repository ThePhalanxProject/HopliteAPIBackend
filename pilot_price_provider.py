"""All accounts use SerpApi-first/Kimi discovery; keep explicit provider overrides."""
from os import getenv

from fastapi import HTTPException


def price_search_routing(participant_code, requested=None):
    # Keep the existing explicit rollback setting. Participant lists no longer
    # gate access: old opt-in lists and a missing setting both mean all users.
    setting = getenv("PILOT_KIMI_TEST_PARTICIPANTS", "").strip()
    disabled = setting.casefold() == "off"
    if requested is not None:
        provider = requested
        reason = "explicit_request"
    elif disabled:
        provider = "serpapi"
        reason = "experiment_disabled"
    else:
        provider = "kimi"
        reason = "default_all_users"
    if provider not in {"serpapi", "kimi"}:
        raise HTTPException(422, "Unsupported price search provider")
    return provider, {"selected_provider": provider, "requested_provider": requested, "reason": reason}


def price_search_provider(participant_code, requested=None):
    return price_search_routing(participant_code, requested)[0]
