# Hostman Native API connection and single-retailer probes

Run the standalone script from the backend's Hostman terminal when available:

```bash
python3 tools/kimi_native_diagnostic.py
```

It uses Python's standard library only. It does not import the API, connect to
PostgreSQL, alter the agent's prompt/settings, change price routing, or write a
search result into an account. No deployment is needed.

The script sends up to two agent calls, with no automatic retries:

1. A request to reply `OK` without web search.
2. One Xtra liquid detergent offer from Carrefour France, accepting a labelled
   indicative snippet price. It asks for no wash counts or price-per-use math,
   and does not enforce the production offer JSON schema.

Each call uses the production Native API endpoint, Bearer header and JSON
`message` field. No `parent_message_id` is sent: these are independent
conversations, as in production. The short search prompt is intentionally
smaller than the multi-retailer production request. The 120-second local socket
timeout does not override an upstream gateway that returns HTTP 504 at 60 seconds.
An authentication, billing, missing-agent, bad-request or rate-limit HTTP error
stops the script before any subsequent call. A 504 is recorded as an HTTP error;
a local socket timeout is recorded separately without an HTTP status.

## Credentials

The resolution order matches `agent.py`, independently for each value:

- `HOSTMAN_KIMI_SEARCH_ACCESS_ID`, falling back to `HOSTMAN_AGENT_ACCESS_ID`.
- `HOSTMAN_KIMI_SEARCH_BEARER_TOKEN`, falling back to
  `HOSTMAN_AGENT_BEARER_TOKEN`.

If the shell lacks these variables, the script prompts for missing values using
hidden terminal input. Copy the exact effective agent Access ID and bearer token
from the backend configuration, not the participant's SMOKE token or database
URL. Enter credentials only in the terminal; do not paste them into chat.

The script does not read `.env` files or set variables for the application. An
SSH session to the self-managed PostgreSQL server does not automatically inherit
the deployed Hostman backend's variables. If running there, enter the same agent
credentials manually at the hidden prompts. This tests that server's outgoing
connection, not the deployed container's network. Prefer the actual backend
terminal to test the same runtime location.

Use `--no-prompt` in a configured noninteractive shell to fail before any call
when credentials are missing. To run just one selected probe:

```bash
python3 tools/kimi_native_diagnostic.py --test connection
python3 tools/kimi_native_diagnostic.py --test search
```

## Interpret the output

Each result includes UTC start time, HTTP status, elapsed seconds, response text,
any finish reason/error code/request ID, and usage data if returned. Credentials
are redacted. A successful connection should have `reply_matches_ok: true`.
HTTP 200 alone does not prove a useful search or actual tool execution: inspect
the search reply for an offer and source. An agent's search claim is not
independently verified by this diagnostic. Missing usage data means unknown
billing, not zero consumption. Calls can consume the agent's allowance.

- Both short calls succeed: the full production task remains a separate timing
  problem; next compare a compact structured one-retailer call before batching.
- `OK` succeeds but the short search returns 504: investigate Native API tool
  execution with Hostman using the timestamps and request ID, when present.
- Both return 504: the evidence is not specific to price extraction; investigate
  the agent/model/API path and settings.
- 401/403: check the effective agent/token configuration.
- 402 or `token_limit_exceeded`: inspect the exact returned billing/limit reason.

Share the printed diagnostic results, not credentials. The latest stored
production result remains a separate record; these probes will not appear in
`pilot_price_searches`.

## Compact structured search after the first two probes

When the short chat and free-text search succeed, test the backend's offer JSON
format on just one retailer before changing production discovery:

```bash
python3 tools/kimi_native_diagnostic.py --test structured-search
```

This sends exactly one additional Native API call; it does not repeat either
earlier probe. It asks for one priced single bottle or refill pouch, excludes
multipacks, accepts indicative live snippet prices, and asks the agent to stop
after at most two searches. The tool-call bound is a prompt instruction, not a
server-enforced tool limit. A missing wash count stays null. No unobserved price
is filled in to force a result.

The requested JSON keys match the production unified-source offer format.
`offer_json_format`, `web_search_reported` and `returned_offer_count` inspect the
reply's shape; they do not establish that the agent actually searched or that
the offer passed the backend's full validation. `production_validation_run`
remains false, and the complete bounded reply is printed for review. A 200
with an empty offer array is distinct from a timeout, but is not a priced offer.

A successful free-text probe alone does not prove that the structured request
will work, that a single bottle has a visible price, or that the larger
multi-retailer task will finish in time. Keep production unchanged while
collecting this narrower result.
