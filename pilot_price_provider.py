"""Backend-controlled experiment; existing Primio requests keep their contract."""
from os import getenv

from fastapi import HTTPException


def price_search_provider(participant_code, requested=None):
    if requested is not None:
        provider = requested
    elif participant_code in {
        code.strip() for code in getenv("PILOT_KIMI_TEST_PARTICIPANTS", "").split(",") if code.strip()
    }:
        provider = "kimi"
    else:
        provider = "serpapi"
    if provider not in {"serpapi", "kimi"}:
        raise HTTPException(422, "Unsupported price search provider")
    return provider
