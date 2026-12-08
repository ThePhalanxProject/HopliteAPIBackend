#!/usr/bin/env python3
"""Run small Hostman Native API probes without importing the API or database."""
import argparse
from datetime import datetime, timezone
from getpass import getpass
import json
import os
import re
import sys
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


HOSTMAN_AGENT_URL = "https://agent.hostman.com/api/v1/cloud-ai/agents/{access_id}/call"
TIMEOUT_SECONDS = 120
MAX_RESPONSE_BYTES = 65536
PROMPTS = {
    "connection": (
        "Connection test only. Do not use web search or any other tools. "
        "Reply with exactly OK and nothing else."
    ),
    "search": (
        "Use web search to find ONE Xtra liquid laundry detergent offer at Carrefour France "
        "(carrefour.fr only, no other retailer). Return its product name, pack price in EUR "
        "and official Carrefour product URL in a short reply. An indicative price from a live "
        "search snippet is acceptable; label it indicative. If the page is blocked, do not "
        "retry loading or verifying it. Any Xtra liquid variant and pack size is suitable. "
        "Do not look for wash counts or calculate price per use. Stop after the first useful "
        "offer. If no price is visible, say unavailable. Never invent a price or URL."
    ),
    "structured-search": (
        "Use live web search to find ONE priced single bottle or refill pouch of Xtra liquid detergent "
        "at Carrefour France (carrefour.fr only). Any Xtra liquid variant/size is suitable. "
        "Skip multipacks/lots, powders/capsules, business-only and ex-VAT offers. "
        "An observed snippet price is acceptable as indicative; do not retry a blocked page. "
        "Prefer a priced single pack over an unpriced result. Do at most two searches, then stop. "
        "Return only JSON with this shape: "
        '{"web_search_performed":true,"retailer_checks":[{"retailer":"Carrefour","status":"found"}],'
        '"offers":[{"retailer":"Carrefour","product_title":"observed title",'
        '"product_url":"official product URL","pack_price":null,"currency":"EUR",'
        '"wash_count":null,"source_text":"live excerpt containing the observed pack price",'
        '"variant_match":"same_pack"}]}. '
        "Replace pack_price with the observed number. Leave wash_count null unless explicitly stated "
        "for that pack; do no per-use math. Never invent a price, count or URL. If no priced single pack "
        "is found, return offers:[] and status unavailable. Set web_search_performed true only if actually used."
    ),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_native(request, *, timeout):
    # Keep one HTTP attempt per probe and never forward a bearer header elsewhere.
    return build_opener(NoRedirect()).open(request, timeout=timeout)


def safe_text(value, secrets=(), limit=4000):
    """Redact credentials before bounding or printing any upstream text."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    text = re.sub(r"\bBearer\s+[^\s\"'<>]+", "Bearer [redacted]", text, flags=re.I)
    text = re.sub(r"\b(?:api[_ -]?key|password|token|authorization)\s*[:=]\s*[\"']?[^\s,;\"']+",
                  "credential=[redacted]", text, flags=re.I)
    # Avoid interpreting upstream terminal escape sequences or control characters.
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = "".join(c for c in text if c in "\n\t" or ord(c) >= 32 and ord(c) != 127)
    return text if len(text) <= limit else text[:limit] + " [truncated]"


def credentials(*, interactive=True):
    """Use exactly the search-agent overrides/fallbacks used by agent.py."""
    access_id = os.getenv("HOSTMAN_KIMI_SEARCH_ACCESS_ID") or os.getenv("HOSTMAN_AGENT_ACCESS_ID")
    token = os.getenv("HOSTMAN_KIMI_SEARCH_BEARER_TOKEN") or os.getenv("HOSTMAN_AGENT_BEARER_TOKEN")
    if not interactive and (not access_id or not token):
        raise ValueError("Hostman search-agent credentials are missing from this shell.")
    if not access_id:
        access_id = getpass("Hostman agent Access ID (hidden): ")
    if not token:
        token = getpass("Hostman agent bearer token (hidden): ")
    access_id, token = access_id.strip(), token.strip()
    if not access_id or not token:
        raise ValueError("Both Hostman credentials are required. No request was sent.")
    if any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError("Invalid bearer token characters. No request was sent.")
    return access_id, token


def probe(name, access_id, token):
    prompt = PROMPTS[name]
    request = Request(
        HOSTMAN_AGENT_URL.format(access_id=quote(access_id, safe="")),
        data=json.dumps({"message": prompt}).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    secrets = (access_id, token)
    result = {
        "test": name,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "prompt_characters": len(prompt),
        "read_timeout_seconds": TIMEOUT_SECONDS,
        "http_status": None,
        "http_success": False,
        "usage_reported": False,
    }
    started = monotonic()
    raw = None
    try:
        try:
            response = open_native(request, timeout=TIMEOUT_SECONDS)
        except HTTPError as exc:
            response = exc
        with response:
            result["http_status"] = response.status
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (TimeoutError, URLError, OSError) as exc:
        # Exception messages may contain the authenticated URL; never print them.
        result["error"] = "local_timeout" if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError) else "network_error"
    result["elapsed_seconds"] = round(monotonic() - started, 3)
    status = result["http_status"]
    result["http_success"] = isinstance(status, int) and 200 <= status < 300 and raw is not None
    if raw is not None:
        result["response_truncated"] = len(raw) > MAX_RESPONSE_BYTES
        text = raw[:MAX_RESPONSE_BYTES].decode("utf-8", errors="replace")
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            reply = data.get("message", data.get("response"))
            result["response_kind"] = "json"
            result["reply"] = safe_text(reply, secrets) if reply is not None else None
            if not result["http_success"]:
                result["error_response"] = safe_text(data, secrets)
            for key in ("finish_reason", "error_code", "response_id"):
                if key in data:
                    result[key] = safe_text(data[key], secrets, limit=500)
            usage = data.get("usage", data.get("token_usage"))
            result["usage_reported"] = usage is not None
            if usage is not None:
                result["reported_usage"] = safe_text(usage, secrets, limit=1500)
        else:
            result["response_kind"] = "text"
            result["reply"] = safe_text(text, secrets)
    if name == "connection":
        result["reply_matches_ok"] = (result.get("reply") or "").strip() == "OK"
    else:
        result["search_evidence"] = "agent_reply_only_not_independently_verified"
    if name == "structured-search":
        # Inspect the requested format only. Full production evidence, brand,
        # outlet, multipack and geography validation is deliberately not imported.
        reply = result.get("reply") or ""
        fenced = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", reply, re.S | re.I)
        try:
            parsed = json.loads(fenced.group(1) if fenced else reply)
        except ValueError:
            parsed = None
        valid = isinstance(parsed, dict) and isinstance(parsed.get("offers"), list) and isinstance(parsed.get("web_search_performed"), bool)
        result["offer_json_format"] = valid
        if valid:
            result["web_search_reported"] = parsed["web_search_performed"]
            result["returned_offer_count"] = len(parsed["offers"])
        result["production_validation_run"] = False
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", choices=("connection", "search", "structured-search", "both"), default="both")
    parser.add_argument("--no-prompt", action="store_true", help="Require existing environment variables.")
    args = parser.parse_args(argv)
    try:
        access_id, token = credentials(interactive=not args.no_prompt)
    except (ValueError, EOFError):
        print("Credentials are missing or invalid. No requests sent; use the Hostman agent Access ID and bearer token.", file=sys.stderr)
        return 2
    names = ("connection", "search") if args.test == "both" else (args.test,)
    success = True
    for name in names:
        print("Running " + name + ": one Native API call, no automatic retries.", flush=True)
        result = probe(name, access_id, token)
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        success = success and result["http_success"] and result.get("finish_reason") not in ("length", "content_filter", "error")
        if result["http_status"] in (400, 401, 402, 403, 404, 429):
            print("Stopped after the HTTP error; no further calls were sent.", flush=True)
            break
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
