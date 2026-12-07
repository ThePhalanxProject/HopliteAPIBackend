# HopliteFastAPI

## MVP consumption prediction and replenishment agent

The existing Arduino → `/measurements` → PostgreSQL flow remains unchanged.

The MVP now adds:

- `GET /consumption?device_id=...` — calculates consumption rate, days remaining and estimated run-out date from stored measurements.
- `GET /notifications?device_id=...` — returns generated replenishment notifications.
- A deterministic 7-day / 3-day notification rule.
- Optional Hostman Native API integration for the Hoplite AI agent. Configure the Hostman agent itself to use Kimi K3, then provide:
  - `HOSTMAN_AGENT_ACCESS_ID`
  - `HOSTMAN_AGENT_BEARER_TOKEN`

The backend performs the arithmetic and trigger decision. The AI agent only turns the structured result into a consumer-facing notification. If the Hostman variables are not configured, `/consumption` still works and no AI notification is generated.

### MVP assumptions

- One household / one device / one product.
- Existing `device_id` is preserved.
- The empty-product threshold is 50 g.
- A low-stock notification is eligible at 7 days or less.
- An urgent notification is eligible at 3 days or less.
- Duplicate notifications of the same type are suppressed.

The Docker deployment continues to start the existing FastAPI application with Uvicorn.

## Button-based pilot

Set `DATABASE_URL` to the deployment's PostgreSQL connection URL in the
runtime environment before starting the API. Startup creates the pilot tables.
The pilot data lives in its own tables, keyed to each participant.

Run `python -m pilot P01` with the same database configuration to create a
participant and assign a pack. The command prints the participant's bearer token
once. Deliver it privately and use HTTPS for all requests.

| Endpoint | Behavior |
| --- | --- |
| `POST /pilot/pack/start` | Starts the participant's 1.5 L pack. Repeating the request retains the original start time. |
| `GET /pilot/pack` | Returns the current balance, full doses left and forecast. |
| `POST /pilot/pack/usage` | Records one use. Send `{"request_id":"<UUID>"}` and reuse that UUID if retrying the same tap. |

Send `Authorization: Bearer <token>` with each request. Each tap deducts
65 mL, capped at the remaining balance. Pack responses use `current_volume_l`, `capacity_l`, `dose_ml`, and
`consumption_rate_l_day`. The API uses all accepted taps for the
pack and the actual elapsed time since activation, including time between
taps. The forecast is available after two uses and 48 hours of history. It
is recalculated when the client reads the pack. Once empty, the run-out
timestamp is the time of the last tap.

Pilot responses expose the forecast and dose count for Primio to display.
The pilot endpoints do not send notifications.

### Pilot Oracle and price search

#### Backend-only Kimi search experiment

The production default remains SerpApi, with **SMOKE-A** enabled as the built-in
Kimi test account. Its ordinary price requests use Kimi without an environment
opt-in. No Flutter/Primio code, request body,
bearer authentication, saved language preference, polling URL, price message
format or database schema changes are required for this experiment.

The same authenticated `POST /pilot/prices` accepts an optional query parameter:
`?provider=kimi` (or `?provider=kimi&progressive=true`). An explicit
`?provider=serpapi` runs only the existing provider for a comparison. A Kimi-primary
search publishes SerpApi offers first, then asks Kimi to fill uncovered major
retailers in that country. Both sources and their failures remain visible
in the test trace; temporary results are never labeled as final Kimi evidence.
Each completed test is saved as a separate user-owned `pilot_price_searches` row.

To opt additional accounts into testing from the installed application, set this
**backend** environment variable to their participant codes, for example:

```text
PILOT_KIMI_TEST_PARTICIPANTS=SMOKE-B
```

SMOKE-A and those additional accounts' subsequent price requests use Kimi; other
accounts continue using SerpApi. The app supplies the brand and country as before.
Set `PILOT_KIMI_TEST_PARTICIPANTS=off` to disable the default test cohort and return
ordinary requests to SerpApi. Explicit `?provider=serpapi` / `?provider=kimi`
comparison requests still override the cohort. Removing an additional code
returns that account to SerpApi; a missing/blank variable keeps SMOKE-A enabled.
Old saved searches are not rerun or relabeled when routing changes.

Each new search records `diagnostics.provider_routing` with the selected provider,
the explicit request override (if any), and the reason: `default_test_account`,
`environment_opt_in`, `explicit_request`, `experiment_disabled`, or
`default_serpapi`. Progressive searches store this while still `searching`, and
retain it in completed and failed results. Both providers still send their offers
to the existing Kimi summary task for their final standalone results; provisional
offers use the verified price formatter without another Kimi call. The routing
trace also records `execution_mode` (`progressive` or `synchronous`).
`message_source=kimi` alone does not establish
which search provider ran.

The experiment uses the existing Hostman native `/call` API. Enable **Web Search**
for the search agent in Hostman: AI Services → Agents → the agent → Management →
Web search → Modify → On → Save. Native API agent settings apply; the
OpenAI-compatible agent API does not support web search. The backend cannot turn
on this agent setting through a normal message, and it cannot independently
prove a tool was executed from the native API's message-only reply.

By default, the existing `HOSTMAN_AGENT_ACCESS_ID` and
`HOSTMAN_AGENT_BEARER_TOKEN` are reused. For a separate search agent, configure
`HOSTMAN_KIMI_SEARCH_ACCESS_ID` and `HOSTMAN_KIMI_SEARCH_BEARER_TOKEN` instead.
Keep its model set to Kimi, enable Web Search and permit the relevant
major-retailer domains. Kimi discovery never searches Amazon. Search requests
start new chats without a parent message ID. Stock and refill prompts retain
their existing code path.

Kimi receives the brand, country-only location, English/French search phrases,
the country retailer targets, request time and that account's stored retailer
preference scores. It searches only the country's configured major retailers
that lack a validated current SerpApi offer. Amazon and already covered chains
are explicitly excluded; non-target offers are rejected by the backend too.
Missing or rejected SerpApi candidates do not count as coverage.

Search prompt version 3 explicitly separates discovery from Oracle stock messages
and summarization. It accepts any same-brand liquid-detergent range, fragrance
or size; there is no exact product-name, SKU, barcode or 1.5 L requirement.
Live search snippets and official retailer listing URLs are sufficient: Kimi
does not have to open each product page or supply two separate evidence objects.
The compact offer format is `retailer`, `product_title`, `product_url`,
`pack_price`, `currency`, `wash_count` (nullable) and `source_text` (one short live
excerpt). Missing wash counts can be read from the returned title/excerpt; they
are never estimated from volume. Country and availability fields are optional,
but explicit contradictory country or unavailable-product claims still reject
the offer. Legacy two-quote evidence is still supported. Prices and washes must
remain consistent with the offered pack, and a missing wash count prevents a
price-per-use recommendation rather than prompting a fabricated count.

There is no global five-extra-offer cutoff: all eligible outlets are retained
within the one-Amazon/two-per-other-outlet caps. Combined results keep the current
SerpApi comparison currency, so Kimi additions cannot displace existing offers
by changing the comparison currency. `provisional_search.serpapi_display` records
the eligible/displayed counts and any omissions without an official outlet URL.

The Oracle summary also includes matching product listings from every returned
SerpApi outlet, including those without a usable pack price or wash count. These are stored separately as
`serpapi_listings`; the existing `offers` comparison array keeps its numeric fields
and outlet caps. Summary policy version 4 applies the same diversity limits in
the message: one Amazon listing and at most two per other outlet, including
incomplete listings. All matching search hits remain stored, but cannot flood
the message with repeated Amazon offers. Known comparisons appear first in
price-per-wash order, then listings that have a pack price but no usable wash
count. All priced listings appear before any unpriced listing, regardless of
whether SerpApi or Kimi found them. Only the unpriced remainder is arranged so
each remaining outlet appears once before its second listing. Missing wash-count
data therefore does not hide a retailer or demote a stated pack price below an
unpriced product.
Missing pack prices read `price unavailable` / `prix indisponible`; missing
prices per use read `unavailable` / `indisponible`. No values are invented.
Wrong-brand, obvious non-liquid, multipack, business-only, unavailable and
explicitly foreign-country listings stay excluded, and an official outlet URL
is still required. Raw search snippets are never copied into the Oracle message.

`summary_result_count` reports message coverage. The same compact selection is used
for provisional messages, final summaries, Kimi failures and deadline fallback.
Waiting snapshots for ordinary SerpApi-primary searches use the complete found
listing set as well as Kimi-primary searches; they are no longer left with only
the numeric comparison shortlist while the Oracle summary is pending.
Completed older searches can recover these listings from their stored SerpApi
candidate trace on the existing status GET, without another search/model call;
the corrected message and listing policy version are persisted per account.
Earlier Amazon-heavy and price-order messages are also reformatted
locally without paid calls.
Primio continues using the same message field and polling URL.

Listing policy version 4 accepts prices observed in live search snippets as
indicative, including when a retailer blocks product-page loading. Search/agent
prices receive `price_status: indicative` and the message suffix `(indicative)`
in English or `(indicatif)` in French. Prices independently parsed from the
retailer's product page use `price_status: retailer_page`; an agent's own claim
of verification cannot grant that status. Both pack and calculated per-use prices
carry the indicative label when appropriate.

Kimi can return a pack-price listing with no wash count. These are retained in
`kimi_listings` and the Oracle summary even when they cannot enter the numeric
`offers` comparison array. An uncertain product-variant match also keeps the
indicative pack price but prevents per-use calculations, even if a wash count
appears in the snippet. Never infer washes from litres. A missing wash count or
an uncertainty caveat does not discard an otherwise usable indicative pack price.
Prices still require an observed amount in a live source excerpt; missing,
contradictory, unit-only and prohibited business/conditional prices are not
invented or converted into ordinary pack prices.

Kimi additions can fill missing SerpApi prices for the same product URL. Existing
complete comparisons and direct product-page evidence take precedence over a
weaker duplicate. All stages retain the one-Amazon/two-per-other-outlet caps,
priced-first ordering and official links. Metadata and indicative status are
saved in the existing user-owned JSON result; Primio request changes and a
database migration are unnecessary. This acceptance change does not establish
that the separate Native API gateway timeout has been resolved.

The latest completed search for the same account, brand and country supplies
official product links as navigation hints for the remaining targets. Historical
prices, messages and account credentials are not sent as search evidence, and
historic offers are never copied into the new result. Kimi must obtain fresh
pack-price and wash-count evidence. `diagnostics.search_scope` records targets,
excluded retailers, known URLs and the seed search ID/links. If every major
chain is already covered, or no country list exists, paid Kimi discovery is
skipped (`no_uncovered_major_retailers`); final summarization can still run.
The entire Kimi-primary price job has a **150-second wall-clock budget**, measured
from search creation and shared by discovery and summary. The native search call
has a 120-second read ceiling, further reduced by its remaining budget. The
summary call uses only the remaining time. SerpApi runs first, with its existing
evidence checks and filters, so Kimi receives the actual current coverage.
All phases share the same 150-second limit, including this initial search.
Automatic full-search retries are disabled: one backend search attempt is made.
Repeated matching progressive refreshes reuse the same in-progress account/
brand/country/language search rather than starting duplicate paid agent work.

For `progressive=true`, temporary offers and a localized provisional message are
saved to the same search ID with `status: searching`, `temporary_results: true`
and `search_phase: waiting_for_kimi`. The existing 5/15-second stages remain in
use, and the snapshot stays nonfinal until Kimi finishes or the 150-second limit.
While discovery is active, the message is “I’m preparing more results—hang in there.” in English or
“Je prépare d’autres résultats, encore un peu de patience.” in French. Existing
temporary offers stay visible. As soon as Kimi discovery returns, its verified
additions are combined with current SerpApi offers with `status: summarizing`, `summary_pending: true`
and `search_phase: summarizing_kimi`; the subsequent summary no longer hides a
completed search. `timings_seconds` records discovery and summary separately.
The final summary then replaces the pending message. Combined results are
deduplicated and use the existing currency, major-chain coverage and outlet-cap
rules (one Amazon offer, at most two per other outlet), sorted globally by price
per wash. An empty Kimi result keeps the current SerpApi offers. A late worker
cannot overwrite a final result.

At 150 seconds the available offers become final, including already returned
Kimi offers if only the summary is delayed. No further paid summary is started.
`finalized_reason: deadline_150_seconds` and `deadline_phase` identify the cutoff.
Both worker execution and status polling enforce the same limit. Polling persists
the final state, and completed/failed rows cannot be overwritten by late workers.
Fetching an expired Kimi result in another language reformats its stored prices
without another paid agent request.

Completed price messages start with `My final refined search is the below:`
in English, or `Voici le résultat final de ma recherche affinée:` in French,
regardless of whether the offers came from Kimi or SerpApi. This includes
available offers finalized at the deadline. Pending messages and technical
failures do not claim final results. Existing completed messages receive the
heading when fetched, without a new search or summary call.

`diagnostics.provider` identifies the requested primary provider (`kimi`), while
`active_result_provider` identifies the current offers (`serpapi`, `kimi`, or
`kimi+serpapi` for a combined result). Each combined offer has `search_provider`;
`combined_selection.candidates` records the final inclusion/exclusion decisions.
The provisional provider's trace is nested under `provisional_search`. If Kimi
ultimately errors, available SerpApi offers are retained with an explanatory
message and a complete fallback result, and `kimi_status: failed` records the
failure. If both providers fail, a nonempty English/French error message is
returned with `status: failed`. Historical failed snapshots also receive a
localized message instead of null.

Kimi failures now distinguish `kimi_timeout`, `kimi_not_configured`,
`kimi_authentication`, `kimi_rate_limited`, `kimi_upstream_http_error`,
`kimi_network_error`, `kimi_invalid_http_json`, `kimi_non_json_response` and
`kimi_response_incomplete`. Hostman's `token_limit_exceeded` is classified as
`kimi_token_limit_exceeded`; HTTP 402 / insufficient balance is otherwise
`kimi_payment_required`. These account restrictions do not retry the search;
current SerpApi offers are retained. The search prompt cannot raise an agent's
token allowance: configure that in Hostman Management → Set limits.
The query trace records `prompt_version` and `response_kind` (`offers`,
`message_only`, `text_only`, or `unrecognized_json`) to distinguish an actual
structured offer response from a stock/summary reply. `search_agent_kind`
identifies dedicated versus shared-Oracle agent configuration without exposing
its ID or credentials. The query trace also records a safe upstream HTTP status,
finish reason when relevant, and elapsed seconds. Hostman can wrap several agent
and provider errors in HTTP 400; the trace therefore also retains its documented
`error_code` as `upstream_code`, `details.provider_status` as `provider_status`,
and a short, redacted error message as `upstream_detail`. A valid provider request
UUID is kept as `upstream_request_id` for support correlation. Full response bodies,
request URLs, credentials, echoed prompts and validation input objects are not
stored. The inner provider status is retained when Hostman wraps it in HTTP 400;
no HTTP error automatically restarts a full Kimi search. Kimi test failures return the ordinary
result fields with a visible localized message and `status: failed`; the search
row remains failed even though the compatible response body is HTTP 200.

Synchronous clients keep their final-response contract. They wait for completion;
intermediate updates are observable through existing progressive status polling.
A client that does not poll cannot display two separate results from one ordinary
HTTP response. No request/body changes are needed for existing progressive clients.

#### Checking token consumption

`diagnostics.kimi_calls` records each backend native-agent call's phase (`search`
or `summary`), UTC start time, elapsed seconds, response status/ID when available,
and provider-supplied usage counters **only if actually returned**. No prompts,
credentials or guessed token counts are stored. `prompt_characters` is a character
count, not a token or cost estimate. Missing usage is marked `usage_reported: false`,
meaning unknown rather than zero. While running, call metadata is refreshed in
the stored search approximately every five seconds; status GETs make no extra
provider requests.

The Hostman native response does not reliably expose billed usage. Inspect
AI Services → Activity for the agent, time period, Requests, Tokens and Spend:
https://hostman.com/docs/ai-services/usage-statistics/
Input, output and reasoning tokens may be charged even when the app gets no
usable result. A local timeout does not establish that the remote generation
stopped or that usage was refunded. Native-agent request counts also do not
describe all model/tool calls internal to Hostman's agent. Actual charges must be
checked in Hostman's usage report; backend logs alone cannot quantify token loss.

The backend checks official retailer domains, monetary/wash-count consistency
in source excerpts, brand, explicit non-liquid product types, consumer exclusions
and country. It accepts different same-brand variants and official listing URLs.
It then
uses the same price-per-wash calculation, major-outlet inclusion policy, Amazon
limit of one, other-outlet limit of two and global cheapest-first order. Existing
Kimi summary formatting and official outlet links are reused.

**This is an opt-in comparison, not a claim of verified live prices.** Native
Hostman replies expose the agent's answer, not an independently verifiable web
tool trace. `web_search_performed=true` and source excerpts are self-reported by
the agent. The backend checks consistency; it does not independently fetch and
verify those excerpts. The diagnostic `evidence_origin` explicitly records
`agent_reported_not_independently_verified`. If Kimi reports no live search, the
request fails with trace code `live_search_not_reported`. Review actual outlet
pages before enabling this provider for more participants.

Existing `POST /pilot/prices/preferences` events are reused as before: a click
scores one and a selection scores two, deduplicated per search/offer. Preferences
remain separate per account, brand and country and are supplied on future Kimi
requests. This change does not add client interaction events; new preferences
can accumulate only if the installed app already sends that endpoint.

Inspect recent provider tests:

```sql
SELECT s.id, u.participant_code, s.created_at, s.status,
       s.result::jsonb #>> '{diagnostics,provider}' AS provider,
       s.result::jsonb #> '{diagnostics,queries}' AS queries,
       s.result::jsonb #> '{diagnostics,retailer_checks}' AS retailer_checks,
       s.result::jsonb #> '{diagnostics,evidence_lookups}' AS evidence
FROM pilot_price_searches s
JOIN pilot_users u ON u.id = s.user_id
ORDER BY s.created_at DESC
LIMIT 5;
```

References:
https://hostman.com/docs/ai-services/ai-agents/manage-agents/web-search/
https://hostman.com/docs/ai-services/ai-agents/api-usage/native-api/
https://hostman.com/docs/ai-services/ai-agents/api-usage/openai-compatible-api/

To inspect the latest Hostman rejection without exposing credentials:

```sql
SELECT created_at,
       result::jsonb #>> '{diagnostics,queries,0,error}' AS error,
       result::jsonb #>> '{diagnostics,queries,0,upstream_code}' AS hostman_code,
       result::jsonb #>> '{diagnostics,queries,0,provider_status}' AS provider_status,
       result::jsonb #>> '{diagnostics,queries,0,upstream_detail}' AS reason
FROM pilot_price_searches
WHERE result::jsonb #>> '{diagnostics,provider}' = 'kimi'
ORDER BY created_at DESC
LIMIT 1;
```

An accepted usage tap earns 5 points. `POST /pilot/pack/refill` takes
`{"request_id":"<UUID>"}` and restores an activated, partially used or empty
pack to 1.5 L. A refill earns 10 points and starts a new forecast cycle.
Prior simulated events remain in the account history, with their stored counts
interpreted as millilitres. Existing taps count at 5 points
under the new rules. Retry the same event with its original request ID.
Refill attempts on a full or unstarted pack return 409. A newly accepted refill
returns `refill_recorded: true`. A usage or replay response returns false.
`last_refill_at` is available on pack reads and event responses, and remains
null until the first refill. `full_doses_remaining` is the server-calculated
integer wash count for the current stock.

Every 100 cumulative points earns €1 of cashback. The API tracks earned
cashback without issuing payments or redemptions. Pack responses include
`user_points`, `cashback_earned_cents`, and `points_to_next_cashback`.
Usage and refill responses also include `points_earned`,
`cashback_unlocked_cents`, and `oracle`. A retry earns zero additional
points and cashback. Oracle generates a message with the outcome and reward
progress in the participant's saved language. If Kimi is unavailable, the
structured stock and reward fields are still returned with a null message.

The authenticated `POST /pilot/prices` endpoint takes the brand and shopping
country from Primio, for example
`{"brand":"Ariel","country":"fr"}`.
Country is a two-letter country code. The participant's saved message language
applies to every authenticated request. The search covers any
pack size of the selected liquid laundry detergent brand. Eligible offers need an explicit wash count in the title, indexed product
details, or verified official product details. Counts are never inferred from litres. Ranking uses
listed item price per wash, excluding delivery. Mixed currencies are not compared.

Set `SERPAPI_API_KEY` for shopping. The API localizes shopping results using only
the country. Legacy city and postcode values are accepted but ignored.
Consumer offers can come from any seller and can link to Google Shopping.
Listings marked wholesale, business-only, or ex-tax, and known wholesalers,
are filtered before ranking. Unmarked offers may still need checkout checks
for consumer access, VAT, and availability.

Each pilot participant can save their Oracle message language using
`PUT /pilot/preferences/message-language` with `{"language":"fr"}` or
`{"language":"en"}`. The corresponding GET returns the saved setting,
defaulting to English. Stock, tap, and shopping messages use the saved
setting for every authenticated request.

### Pilot app sign-in

Use an existing pilot token once as an invitation in Primio's sign-up screen.
Enrollment adds email/password sign-in to the same pilot participant and pack.
Subsequent logins create a seven-day bearer session accepted by the existing
pilot endpoints. Logout revokes that session when the backend is reachable.
Existing pilot tokens continue to work for API testing. Local-only Primio user
accounts must enroll to get a backend session.

### Refill recommendations in Primio

Pack status and usage/refill responses include `stock_status` and
`refill_needed`. The flag is true for a forecast of seven days or less,
fewer than three full washes, or empty stock. Once triggered, the flag remains
true for the current pack cycle, even when the forecast changes. A successful
refill starts a new cycle and clears the flag. Show `refill_alert_message`
beside Oracle while the flag is true. It is also present in Oracle responses
and stays available when the agent is offline.

When the flag is true, Primio can automatically send the user's selected
brand and shopping location to `POST /pilot/prices` with the same bearer
token. Display the returned `message` next to Oracle and the linked
`offers` beneath it. To avoid repeating searches, remember successful
searches by participant ID and the pack's current `started_at` timestamp.
An empty offer list is a successful search with no eligible offers.

The **Refresh prices** button calls the same authenticated `POST /pilot/prices`
endpoint with `"refresh": true` alongside brand, city, and country. This bypasses
SerpApi's cache for the search. Automatic searches can omit the field.

### Progressive price results in Primio

Add `?progressive=true` to the authenticated `POST /pilot/prices` request.
The response returns `search_id` and `status_url` immediately. Send the same
bearer token with a GET to `status_url` at approximately 5 and 15 seconds.
After the second check, poll every 2 seconds until `stage` is `final`. A check
can return `final` early if the search and summary have already finished.

At each check, display any returned `offers`. While `status` is `searching`,
show that prices are being checked. While it is `summarizing`, keep the offers
visible and show that Oracle is preparing the summary. On `complete`, display
`message` beside Oracle when available. Keep the offers if the message is
unavailable. On `failed`, show a retry action. Each GET reads the same search
and makes no external requests. Snapshots are available for one hour.

### Fast usage taps

For immediate stock and points, call `POST /pilot/pack/usage?defer_oracle=true`
with the usual request UUID. The response includes `oracle_url` and commits
the usage before any Kimi call. Update the UI from that response, then make a
separate authenticated POST to `oracle_url` with no body and display its
`message` when ready. The message uses the original tap's context, and a
successfully generated message is reused if requested again. Keep the refill
alert driven by the current pack response. Requests that omit `defer_oracle`
continue to receive the Oracle message inline.

### Fast refill taps

Call `POST /pilot/pack/refill?defer_oracle=true` with the usual refill request
UUID. Update the UI immediately from the returned stock, refill flag and points.
Then make an authenticated POST to the returned `oracle_url` with no body and
show its `message` beside Oracle when ready. If the message request fails,
retry that URL. If the refill request itself must be retried, reuse its UUID.


### Learning offer preferences in Primio

After opening an offer link, send authenticated `POST /pilot/prices/preferences`:

```json
{
  "request_id": "<new UUID for this interaction>",
  "search_id": "<search_id returned by the price request>",
  "offer_url": "<exact url from the selected offer>",
  "action": "click"
}
```

Use `"select"` when the user explicitly chooses an offer. Reuse request_id on
retries. A successful request returns 204. Link navigation should proceed even
if preference recording fails. Only offers from the signed-in user's saved
search are accepted. For Markdown links, match the tapped URL to offers[].url.

Preferences are scoped to the participant, brand and country. A click adds one
signal, a selection two; clicking and selecting the same offer in one search
counts as two total. Each signal gives a 5% ranking advantage, capped at 15%.
Major retailers retain their inclusion priority. Displayed prices ascend across
all retailers, using the actual prices. Saved
preferences persist when old search snapshots expire and are cleared by the
password-protected account reset. Both synchronous and progressive searches
apply the scores and include preference_score in each returned offer.


### Cashback progress across refills

Use `cashback_progress_points` and `cashback_points_per_euro` for the reward
progress indicator in all pack, usage and refill responses. These count reward
progress across pack refills. A refill adds 10 points to the account.
When an event returns positive `cashback_unlocked_cents`, show the earned
reward before displaying progress toward the next euro. Reaching each 100
points earns €1 and surplus points carry forward. Reuse the event request UUID
on retries. A full account reset clears the current reward progress and current-cycle earned
cashback. Permanent milestone and reset history is preserved as described below.


### Survey version 3 in Primio

On each entry to the Surveys tab, GET `/pilot/surveys/questions` with the signed-in
user's bearer token. The response has `version: 3`, `question_count: 6`, `language`,
`questions`, `can_submit`, `survey_id`, and `survey_url`.
Render each item separately in `position` order using its `text` and `answer_type`.
Each question has a unique `id`. Keep separate answer state keyed by that ID;
never bind two Yes/No controls to the same boolean. Each Yes/No item supplies
localized `options` labels with JSON boolean values. Both `false` and `true`
are valid answers; an unselected answer must stay distinct from `false`.
The saved account language controls English/French text.

| Position | Answer ID | Question (English) | Type |
| --- | --- | --- | --- |
| 1 | `enjoyed_application` | Did you enjoy the application? | Yes/No |
| 2 | `price_comparison_beneficial` | Did you find the price comparison beneficial? | Yes/No |
| 3 | `would_buy_automatic_device` | Would you like to buy a device that reads directly the amount of the product without you pressing the I used it button? | Yes/No |
| 4 | `would_pay_for_device` | Would you be prepared to pay between 20€ to 30€ for this device? | Yes/No |
| 5 | `share_anonymous_usage_and_demographic_data` | Do you agree to share your usage and demographic data anonymously? | Yes/No |
| 6 | `comments` | Any other comments or feedbacks you want to tell us? | Text, max 2000 characters |

If `can_submit` is true, POST these six fields to the returned `survey_url`:

```json
{
  "enjoyed_application": true,
  "price_comparison_beneficial": false,
  "would_buy_automatic_device": true,
  "would_pay_for_device": false,
  "share_anonymous_usage_and_demographic_data": true,
  "comments": "Please add more products."
}
```

All six fields are required. The first five accept strict JSON booleans. Comments
must contain nonblank text of at most 2000 characters. Questions 3 and 4 are
independent: interest in a device does not imply acceptance of its price.
Question 5 explicitly covers usage AND demographic data; earlier usage-only
answers are never reused as consent for this revised question.

After a recorded refill or the third distinct usage following enrollment or account reset, the pack
response and GET `/pilot/pack` expose `survey_required`, `survey_id`, and
`survey_url`. Usage retries reuse the invitation. After submission, later usage
and refills do not activate another survey. Refresh the questions endpoint to
show completion. An identical submission retry returns the saved answers;
changing a completed survey returns 409. Another user's survey returns 404.

GET `/pilot/surveys?limit=100&offset=0` returns the signed-in user's history.
GET `/pilot/surveys/{survey_id}` returns an individual invitation or saved response.
Previously submitted version-1 and version-2 responses retain their original
question text, meanings, and answers. Pending invitations expose version 3.
Use `/pilot/surveys/questions` for the current question list, rather than deriving
it from historical answers. Updating the question definitions does not reopen
completed surveys. The password-protected POST `/pilot/auth/reset` starts a new
cycle; a new refill or three subsequent usages enable a new survey. All previous answers
remain in history, and posting to a survey from an earlier cycle returns 409.

### Survey database inspection

New version-3 submissions store ALL SIX answers in `pilot_survey_answers`, linked
through `survey_id` to `pilot_refill_surveys` and its user. The original four
answer columns and the version-2 extra-answer table remain for historical data;
new questions are not mapped onto old answers. Application startup automatically
creates the new table, with no alteration or removal of existing columns.
Account activity resets preserve this table with survey history.
The questions themselves are defined by version in `pilot_surveys.py`.

To see the six current answer columns in psql:

```sql
\d pilot_survey_answers
```

To retrieve a participant's version-3 answers (change the participant code):

```sql
SELECT u.participant_code, l.email, s.id AS survey_id, s.version,
       s.submitted_at, a.enjoyed_application, a.price_comparison_beneficial,
       a.would_buy_automatic_device, a.would_pay_for_device,
       a.share_anonymous_usage_and_demographic_data, a.comments
FROM pilot_refill_surveys s
JOIN pilot_users u ON u.id = s.user_id
LEFT JOIN pilot_logins l ON l.user_id = u.id
JOIN pilot_survey_answers a ON a.survey_id = s.id
WHERE u.participant_code = 'SMOKE-B'
ORDER BY s.refilled_at;
```

For regression checks, install `httpx` alongside the application dependencies
and run `python -m unittest discover -s tests -v`. Tests use a temporary SQLite
database and do not connect to the deployed database.


### Display order and country retailer configuration

The complete selected list is sorted by actual price per wash, lowest first,
across major retailers, Amazon and other sellers. Retailer coverage, learned
preferences and the two-per-outlet/one-Amazon caps still control selection;
they do not override the visible price order. The final Oracle summary uses
that same order. Price-order policy version 1 refreshes old saved messages on
their next GET, reusing existing offers rather than repeating provider searches.

Major-retailer lists are manually maintained in `RETAIL_CHAINS` in
`pilot_oracle.py`. Primio's two-letter `country` selects the corresponding list.
These are configured market targets, not a live ranking of retailer size.
They do not automatically change with popularity, city or postcode. Kimi does
not choose retailers. France currently includes E.Leclerc, Carrefour,
Intermarché, Auchan, Super U, Lidl and Monoprix; Amazon is handled separately.

### Retailer discovery corrections and price-search tracing

France's list includes Monoprix, alongside E.Leclerc, Carrefour, Intermarché,
Auchan, Super U and Lidl. Every French target has a configured official website.
These targets use SerpApi's Google organic search with a `site:` restriction
(for example `Dash lessive liquide site:carrefour.fr` and `site:monoprix.fr`),
then validate that returned URLs belong to that retailer's domain. E.Leclerc
targets include both `e.leclerc` and `leclercdrive.fr`, grouped as one outlet. Only the
actual official-domain result is attributed to the retailer. Product URLs are
preferred over category pages. Wrong-brand pages are skipped before the
three-product-candidate limit per retailer, and their reasons are recorded in
`diagnostics.queries[].discarded_links`.
Markets without configured official domains retain the keyword Shopping
fallback, identified explicitly in the trace as `google_shopping_keyword_fallback`.
The general Shopping and dedicated Amazon lookups remain in parallel.

Brand matching accepts the complete brand anywhere in the title, including
retailer punctuation/spacing variants: `Xtra`, `X-TRA`, `X–TRA` and `X TRA` map
to the same brand in titles, explicit brand metadata and fetched product checks.
Only whole adjacent tokens are joined; `Extra`, `Xtramax`, `Dashcam` and other
brands remain different. Descriptive French words may precede the brand. Explicit contradictory brand metadata,
substrings such as Dashcam, and alternative/compatible product wording still fail.
Wash counts support `44 lavages`, `x44 Lavages`, and explicit product properties
such as `Nombre de lavages: 44`. Indexed snippets/descriptions/extensions and
product-specific official-page JSON-LD/technical labels may supply evidence.
Conflicting counts are rejected; volume is never converted into an assumed count.

Indexed evidence distinguishes each monetary amount: a pack price is retained
even when the same result also shows a price per litre. An unambiguous exact pack
price in an official product snippet or rich result is usable; a unit-only price,
price range, coupon threshold or loyalty-only price is not promoted to a pack price.

For candidates missing a price or wash count, the backend tries at most eight
additional official-domain Google lookups, shared across duplicate product URLs
and allocated fairly across retailers. These requests run in parallel with a
three-second connect/eight-second read timeout. Only indexed results matching
the same product reference (such as the GTIN) or exact product URL may fill missing
fields. Variant/SKU query parameters must match; tracking parameters are ignored.
Different pack references are never combined. Existing prices are preserved when
only a wash count is missing, and conflicting evidence remains ambiguous.
Country-only scope and all brand, consumer, multipack and availability rules apply.
Candidates already carrying both fields make no additional evidence requests.

If indexed evidence is still incomplete, the backend may fetch the configured
official product page. It reads product-specific JSON-LD or product metadata,
excluding unrelated recommendation products and price ranges. Page redirects
must stay within that retailer's configured official domains. At most sixteen
unique detail URLs are fetched with eight workers and a five-second connect/
eight-second read timeout. A blocked page no longer prevents inclusion when
same-product indexed evidence already supplies both fields. Missing or ambiguous
fields remain omissions, and prices requiring a store selection are not invented.
Indexed prices can lag a retailer's current store price; the outlet checkout
remains authoritative. Price and wash evidence sources accompany selected offers.

Results include a machine-readable `diagnostics` object, persisted in
`pilot_price_searches.result`. It contains exact queries, source status, raw and
candidate counts, rejected off-domain links, and candidate decisions/reasons.
Reasons distinguish brand mismatch, business-only offers, multipacks, country
conflicts, missing pack prices, missing/ambiguous wash counts, duplicates,
comparison currency, outlet/result limits and unresolved official homepages.
Detail status records blocked HTTP pages, timeouts and unavailable product data.
`diagnostics.evidence_lookups` records the targeted query, matched product reference,
evidence URLs, retrieval time, price candidates and wash counts, or a safe failure
code. Each candidate also includes its indexed lookup status and evidence URLs.
Provider query errors additionally distinguish `timeout`, `rate_limited`,
`quota_exhausted`, `authentication`, `authentication_or_access_denied`,
`network_error`, `upstream_http_error` and invalid/provider responses. When known,
`upstream_status` records the upstream HTTP status independently of API HTTP 502.
API keys and raw provider error URLs are never stored. Failed searches retain
query diagnostics in both synchronous and progressive modes. Kimi receives only
the selected offers; Primio should continue displaying only its message.
New traces are available after a fresh price request, without a schema migration.

To inspect the latest search's provider queries in PostgreSQL:

```sql
WITH latest AS (
    SELECT result FROM pilot_price_searches ORDER BY created_at DESC LIMIT 1
)
SELECT q->>'source' AS source, q->>'query' AS query,
       q->>'status' AS status, q->>'raw_count' AS raw_count,
       q->>'candidate_count' AS candidate_count
FROM latest
CROSS JOIN LATERAL jsonb_array_elements(
    COALESCE(result::jsonb #> '{diagnostics,queries}', '[]'::jsonb)
) q;
```

To see each candidate's rejection reason in that search:

```sql
WITH latest AS (
    SELECT result FROM pilot_price_searches ORDER BY created_at DESC LIMIT 1
)
SELECT c->>'retailer' AS retailer, c->>'title' AS title,
       c->>'decision' AS decision, c->>'reason' AS reason,
       c->>'detail_status' AS detail_status, c->>'wash_counts' AS wash_counts
FROM latest
CROSS JOIN LATERAL jsonb_array_elements(
    COALESCE(result::jsonb #> '{diagnostics,candidates}', '[]'::jsonb)
) c;
```

To inspect exact-product indexed recovery in the latest search:

```sql
WITH latest AS (
    SELECT result FROM pilot_price_searches ORDER BY created_at DESC LIMIT 1
)
SELECT e->>'retailer' AS retailer, e->>'status' AS status,
       e->>'product_reference' AS product_reference, e->>'query' AS query,
       e->'price_candidates' AS prices, e->'wash_counts' AS washes,
       e->'evidence_urls' AS evidence_urls, e->>'error' AS error
FROM latest
CROSS JOIN LATERAL jsonb_array_elements(
    COALESCE(result::jsonb #> '{diagnostics,evidence_lookups}', '[]'::jsonb)
) e;
```

Implementation references:
https://serpapi.com/organic-results
https://serpapi.com/shopping-results

### Account language in Primio

The supported account languages are `en` and `fr`. On language selection,
send authenticated PUT `/pilot/preferences/message-language` with
`{"language":"fr"}` or `{"language":"en"}`, then refresh the visible screens.
GET the same endpoint on app restart. The saved account preference controls
Oracle messages, alerts, price summaries, survey questions and pilot API
error messages. Legacy request-specific language values do not override it.

Enrollment and login optionally accept `language`; a successful request saves
an explicit choice, and both return the saved `language`. If login omits it,
the account's saved choice is retained. Send `Accept-Language: fr` or `en`
for unauthenticated errors and login validation. Authenticated errors use the
saved preference and include the `Content-Language` response header.

Pack and Oracle responses include `language`. Survey text uses the saved
choice even when an invitation was created in the other language. Saved Oracle
messages are regenerated in the chosen language when fetched. A completed price
snapshot in the other language is translated in the background on the next GET;
continue polling its status URL. This reuses the saved offers.

Primio must apply its own English/French locale to tabs, buttons, dialogs and
locally generated messages, and display the human-readable API text directly.
The saved preference is retained by account activity resets.


### Database-only cashback milestone and account reset history

The backend permanently records every 100-point threshold (100, 200, 300, and
so on within an account activity cycle), and every successfully processed
account reset. Each milestone stores the user, cycle number, threshold,
100 cashback cents, original timestamp, recording timestamp, source request UUID,
source event type, and whether it was reconstructed from retained activity.
Each reset stores the user, reset number, timestamp, optional request UUID,
and points before reset. A refill preserves the points cycle. An account reset
clears current points and starts another cycle; both history tables survive.

This history is for database inspection only. It is not returned in pack,
usage, refill, start, reset or Oracle responses. There is no account-history
API endpoint and no history fields in the public response schemas. Primio
requires no changes and must not send separate tracking events. Existing
current-cycle rewards and reward messages retain their previous behavior.

Tables are `pilot_cashback_milestones` and `pilot_account_resets`; application
startup creates them without altering existing columns. Their counts can be
calculated directly in SQL. Neither table references resettable activity rows.
Writes use the source activity's transaction and pack lock. Usage/refill retries
and polling do not duplicate milestones; failed requests leave no history rows.
The existing reset request also supports an optional UUID `request_id`. Reusing
it for retries of one reset prevents duplicate resets, while each distinct reset
uses a new UUID. Password-only requests remain supported; without an ID the
server cannot distinguish retries from deliberate additional resets.
Incorrect passwords and failed transactions do not count.

Reset counting starts when the tracking feature is deployed. Earlier resets
cannot be reconstructed reliably from the existing schema. A pack read, new
event, or reset recovers milestones from any usage/refill records still stored
in the current cycle, preserving the original event timestamps and setting
`reconstructed` to true. Activity deleted by an earlier reset cannot be recovered.
A reset saves recoverable milestones before erasing the source activity. This
does not restore old points or issue extra cashback notifications.

To inspect the totals per participant in psql:

```sql
SELECT u.participant_code, l.email,
       COALESCE(m.milestone_count, 0) AS cashback_milestone_count,
       COALESCE(m.cashback_cents, 0) AS lifetime_cashback_earned_cents,
       COALESCE(r.reset_count, 0) AS account_reset_count
FROM pilot_users u
LEFT JOIN pilot_logins l ON l.user_id = u.id
LEFT JOIN (
    SELECT user_id, COUNT(*) AS milestone_count, SUM(cashback_cents) AS cashback_cents
    FROM pilot_cashback_milestones GROUP BY user_id
) m ON m.user_id = u.id
LEFT JOIN (
    SELECT user_id, COUNT(*) AS reset_count
    FROM pilot_account_resets GROUP BY user_id
) r ON r.user_id = u.id
ORDER BY u.participant_code;
```

For event timestamps and points immediately before each reset:

```sql
SELECT u.participant_code, m.*
FROM pilot_cashback_milestones m
JOIN pilot_users u ON u.id = m.user_id
WHERE u.participant_code = 'SMOKE-B'
ORDER BY m.reached_at;

SELECT u.participant_code, r.*
FROM pilot_account_resets r
JOIN pilot_users u ON u.id = r.user_id
WHERE u.participant_code = 'SMOKE-B'
ORDER BY r.reset_number;
```

### Amazon lookup and Oracle language

Every new price search and explicit price refresh uses the configured major
retailer list for the supplied country. The Kimi retailer-discovery step has
been removed. The backend runs the general Shopping lookup, a dedicated Amazon
lookup and one targeted Shopping query per configured country retailer in
parallel, with at most ten workers and a 15-second provider read timeout (five-second connect timeout).
For France, targets remain E.Leclerc, Carrefour, Intermarché, Auchan, Super U
Lidl and Monoprix. Each retailer adds one discovery lookup; France attempts nine
initial discovery requests. Up to eight additional exact-product evidence lookups
may run only for incomplete candidates, as described above.
Failed sources do not discard successful ones; the product search fails only
when every source fails.

Geographic scope is country-only. Shopping queries use the supplied country
code and its country name as the provider location. Amazon uses the country's
marketplace and shipping country, with no delivery city or ZIP/postcode. Official
outlet lookups also use only the country. No price-search provider receives the
app's city or postcode. Legacy `city` and `postal_code` request fields are still
accepted but ignored for price searches; `city` is now optional, so Primio may
send just brand and country. Responses identify the country in `location`.
Country-only matching allows other cities and postcodes, generic claims and
missing destination claims. Explicit foreign-country fulfillment restrictions
and nonlocal Amazon marketplaces are still excluded. Retailer names/domains
alone are not treated as geographic evidence for non-Amazon offers.

Search text starts with Primio's brand followed by `liquid detergent` in English
or `lessive liquide` in French, according to the saved account language. General
queries use exactly this text; targeted retailer queries append the quoted
retailer name (for example `Dash lessive liquide "Carrefour"`). Amazon queries
use the same base text and retain their local marketplace/site restriction.
All lookups use the existing SERPAPI_API_KEY. Kimi is called after the search to
summarize the selected offers, with country-level location only. No additional
Primio fields are required; refresh prices to replace older saved searches.

Selection reserves the best eligible offer from each available local major
retailer and Amazon, using the existing price-per-use/preference selection.
It then includes all additional eligible offers within the outlet caps. After selection, ALL
included offers are displayed together in ascending actual price per wash,
regardless of retailer. Preferences never make the displayed prices appear out
of order; they only affect inclusion. Kimi preserves this supplied order. The list may exceed
five results so an available chain is not displaced by another retailer's second
offer. Amazon remains capped at one offer and each other outlet at two, with
known outlet aliases grouped together. Only actual eligible results are included:
a targeted search cannot guarantee a retailer stocks the requested brand.

Offers require the same brand, an explicit wash count, a positive listed
consumer price, a shared comparison currency and compatible geographic evidence.
B2B, Amazon Business, ex-VAT, multipack, used and explicitly conflicting-location
offers are excluded. Results found in multiple searches are deduplicated by
product URL/Amazon ASIN. Targeted results retain the provider's actual seller;
they are never relabeled as the retailer named in the query. Official outlet
homepages are resolved before Kimi summarizes the selected offers. A seller
without a resolvable official URL is omitted, following the existing link rule.
The selection policy applies to synchronous and progressive search results.

For all consumer-facing Kimi responses, the saved user language is authoritative:
fr means French, en means English. Prompt instructions explicitly override the
country, retailer text, search snippets and style. Brand names, outlet names and
URLs remain unchanged. Existing stock/usage/refill messages and price summaries
created before this language policy are regenerated on their next fetch; their
old text is withheld while refreshing. Saved price offers are reused for this
language refresh rather than repeating the Amazon or Shopping lookup.
Primio continues to use the existing language preference endpoint and price
endpoints; no new request fields are needed.

Implementation references:
https://serpapi.com/amazon-search-api
https://serpapi.com/amazon-domains
https://serpapi.com/amazon-organic-results


### Refill or three-use survey gate and database-only completion flags

A survey becomes submittable after any accepted refill OR three distinct recorded
usage events in the current account-reset cycle, whichever happens first.
Before either event, GET `/pilot/surveys/questions` returns `can_submit: false`,
`survey_id: null` and `survey_url: null`; the six questions remain available for
preview. Pack responses keep `survey_required: false` until eligibility is met.
A refill response immediately includes the pending survey flag, ID and URL,
even with fewer than three uses. Its survey details expose `trigger: "refill"`
and the actual refill request ID and timestamp. Third-use invitations expose
`trigger: "usage"`. Retries reuse the invitation; rejected refills do not unlock it.
Pending invitations from older releases use the same eligibility check, including
direct POST attempts, which return localized HTTP 409 when not yet eligible.

Only one survey can be submitted per account-reset cycle. Later refills do not
reopen a completed survey. An account reset allows a new survey after another
refill or three new uses; all earlier answers remain in history. Identical
submission retries return the saved answers without adding rewards again.

Primio should use `can_submit` and `survey_required` from the backend. Any local
explanation should say "after a refill or three uses". There are no new
survey-completion fields in API responses and no survey-status API endpoint.

The database view `pilot_user_survey_flags` gives administrators:

- `survey_completed`: true when a survey has been submitted in the current
  reset cycle. It becomes false after reset until the new survey is submitted.
- `survey_ever_completed`: true if any historical survey has been submitted;
  account activity resets do not clear this history.
- `last_survey_submitted_at`: latest submission timestamp across history.
- User ID, participant code and registered email for lookup.

These flags are derived by the database from existing submitted timestamps.
There are no duplicate mutable flags to refresh or backfill. Pending surveys do
not count as completed, and versions 1, 2 and 3 all count once submitted.
The view is created at API startup after the tables, using
`sql/pilot_user_survey_flags.sql`. It can also be applied directly with psql
without deploying API code. The refill-or-three-use API gate requires the code release.
No survey answers, points, token values or account-reset history are changed.
Existing accounts with three to six uses and no completed survey in the current
reset cycle become eligible on their next pack-status or questions request;
no database backfill or Primio request changes are required.

```sql
SELECT participant_code, email, survey_completed, survey_ever_completed,
       last_survey_submitted_at
FROM pilot_user_survey_flags
ORDER BY participant_code;
```

To inspect only one participant, add `WHERE participant_code = 'SMOKE-E'`
before the ORDER BY clause.

### Database-only per-user euro rewards account

Each participant has one `pilot_reward_accounts` row, keyed by `user_id`.
`balance_cents` is the persistent earned euro balance in integer cents.
`pilot_reward_credits` records each addition, its source and its timestamps:

- Each new 100-point milestone adds 100 cents (€1). Refills continue point
  progress and may cross a milestone; they do not reset it.
- Each valid, completed survey adds 500 cents (€5). The refill-or-three-use submission
  gate and one-submission-per-reset rule still apply.
- Survey/usage/refill retries do not duplicate credits. Unique source keys,
  user/account row locks, and a single source/credit/balance transaction protect
  against double awards and partial writes.

A user completing one survey and one 100-point milestone has a 600-cent (€6)
account balance. Activity resets clear current usage/points as before, while
preserving earned euros, credit history, milestone history and prior survey
answers. A newly eligible survey after reset is a new valid submission and can
earn its own €5 bonus. These records track rewards earned, not payments or
withdrawals; no payment or redemption integration is added.

The balance and credit history are database-only. No new account-balance API
fields, endpoint, Primio screen or Oracle payload fields are added. Existing
current-cycle cashback response fields retain their previous points-only meaning.

Startup automatically creates the two new tables and initializes existing users.
It recovers any retained 100-point milestones and credits all recorded submitted
surveys (including historical versions), once each. Previously recorded milestone
amounts retain their original value. Repeated startup/backfill never awards the
same source twice. Activity erased before permanent milestone tracking existed
cannot be recovered. New provisioning, enrollment and first locked pack access
ensure a zero-balance account also exists for new or older-tool participants.
No existing columns are altered. Deployment/restart is needed to apply startup
initialization to the server database.

To see per-user balances in psql:

```sql
SELECT u.participant_code, l.email, a.balance_cents,
       a.balance_cents / 100.0 AS balance_eur, a.updated_at
FROM pilot_reward_accounts a
JOIN pilot_users u ON u.id = a.user_id
LEFT JOIN pilot_logins l ON l.user_id = u.id
ORDER BY u.participant_code;
```

To inspect the additions for one account:

```sql
SELECT u.participant_code, c.reward_type, c.amount_cents / 100.0 AS credited_eur,
       c.earned_at, c.credited_at, c.milestone_id, c.survey_id
FROM pilot_reward_credits c
JOIN pilot_users u ON u.id = c.user_id
WHERE u.participant_code = 'SMOKE-E'
ORDER BY c.id;
```

