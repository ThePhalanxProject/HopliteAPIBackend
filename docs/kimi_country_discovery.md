# Country-led Kimi discovery alongside unchanged SerpApi results

Primio keeps sending its existing brand/country request and using its existing
price-search status URL. No Flutter change, new API endpoint or database
migration is required. Every existing and newly registered account now defaults
to the SerpApi-first, Kimi-enriched strategy. No participant opt-in is required;
stored user records and tokens do not need backfilling. Routing diagnostics
record `reason: default_all_users`.

Explicit `provider=kimi` / `provider=serpapi` requests still override the default.
The legacy `PILOT_KIMI_TEST_PARTICIPANTS=off` setting remains a global SerpApi-only
rollback switch, including for previously enabled SMOKE-A. Any other legacy
participant-list value, or a missing/blank variable, uses the all-user default.
Existing saved results are not rerun or relabelled; the new default applies to
subsequent searches. Kimi failures still retain the current SerpApi findings.

## Search flow

1. Run SerpApi with its current queries, country chain registry, exact-brand,
   liquid-product, multipack, consumer-access, location, price-evidence,
   wash-count, ordering and diversity rules. Publish its existing eligible
   comparisons and incomplete listings as temporary Oracle text.
2. Ask Kimi to identify up to eight major consumer retailers for the country
   supplied by Primio and give their official local websites. This is a separate
   short planning request, not the static chain list used by SerpApi. Amazon
   remains handled by SerpApi. Known-site data can validate a named retailer's
   domain but cannot add retailers to Kimi's plan.
3. Send a short independent request for each selected retailer, with at most
   four retailer requests running concurrently. Ask for the supplied brand or
   the closest brand/spelling available, and at most two findings per outlet.
   Do not exclude a chain just because SerpApi already found something there.
4. Publish Kimi findings as each outlet completes, then format the final combined
   message directly from the returned findings. No extra summary model call is
   made by this broad workflow. Retain all SerpApi findings previously displayed.
   One outlet failure does not erase another outlet's completed findings.

Kimi's broad rules apply only to this new country-led path:

- Any format, size, range, multipack, capsule, powder, liquid or refill can be
  returned. Exact product-name and brand matching are not prerequisites.
- Missing pack prices, currencies, wash counts and source excerpts do not
  discard a product. An observed parseable pack price is displayed as indicative;
  missing prices remain unavailable. Neither the model nor backend should invent
  missing facts. No wash count is inferred from volume.
- A close brand is labelled `alternative brand` / `marque alternative` in the
  Oracle message. The product title actually returned by discovery is preserved,
   without an additional model step that could replace it.
- Wash counts are optional. A numerical per-use value can be calculated only
  when the agent supplies both a valid pack price/currency and an explicit count.
  This optional calculation never gates display of the listing.
- Missing or off-domain product links fall back to the identified official
  retailer homepage. The full official homepage is clickable in the Oracle
  message. Two products with only that same homepage remain distinct listings.
- Explicitly contradictory country fields are rejected. Product URLs never
  become network-fetch targets: there is no hidden page-verification or SerpApi
  request in Kimi's broad path.

The legacy strict Kimi validation helper remains available to internal callers
that supply its old context. The Primio Kimi worker now supplies
`discovery_policy: country_major_retailers_v1` and uses the broad country-led
implementation instead. This does not change any SerpApi rule.

## Combining results without replacing SerpApi

`offers` retains SerpApi's numeric comparison schema and values. Broad findings
are stored separately in `kimi_listings`, including those that cannot enter a
numeric comparison. `serpapi_listings` retains the full existing SerpApi listing
data. Before merging, `serpapi_preserved_listings` freezes its actual displayed
selection. Those items reserve their outlet slots and cannot be displaced by a
cheaper, better-populated or differently formatted Kimi finding.

The combined message keeps the current maximum of two products per outlet and
the existing Amazon maximum of one. Kimi can fill the unused slots. If SerpApi
already occupies both slots for an outlet, its two items stay displayed and
additional Kimi findings stay stored in `kimi_listings`. This reconciles the
outlet limit with the requirement to retain SerpApi's displayed findings.

The same product URL is deduplicated. Kimi may fill missing display data while
leaving the original SerpApi arrays unchanged; it cannot overwrite an existing
SerpApi price. Such enrichment records both providers and labels the supplied
price indicative. Price-per-use comparisons, pack-price-only listings and
unpriced findings retain the existing priced-first ordering. This does not
assert that total pack prices for different sizes/formats are directly comparable.

Final messages retain the existing English/French final-search heading, bold
prices/outlet and full official-site links. Raw source excerpts are stored as
diagnostic data, not dumped into the consumer's Oracle text.

## Timing, partial results and cost tracing

The existing **150-second total budget** still covers SerpApi, Kimi planning,
retailer lookups and final formatting. Any remaining retailer requests are cancelled
when possible at the deadline; completed findings are finalized alongside
SerpApi. Running remote calls may still complete or incur charges after local
cancellation. Late workers cannot overwrite a final database result.

There is at most one plan plus eight retailer calls, with no additional summary
model call in this broad workflow; there are no automatic retries. These are more native
calls than the previous one-large-search strategy, so actual token/spend usage
must be checked in Hostman. Authentication, token-limit, payment and rate-limit
errors stop queued retailer calls where possible. Already-running requests
cannot be recalled.

Account/brand/country/language refresh deduplication remains in effect. Historical
product URLs from the same account/brand/country may seed a lookup, but only two
links on that retailer's domain are sent. Previous prices, messages, credentials
and unrelated account data are not sent as current evidence.

The result diagnostics include:

- `retailer_discovery: kimi`, `retailer_targets`, `retailer_plan_status` and the
  current search phase.
- `queries`: one planning row and one row per selected retailer, with status,
  timing, raw/retained counts and safe errors.
- `kimi_calls`: actual native-call phases `retailer_discovery`, `retailer:<name>`
  (legacy search jobs can also contain `summary`), including elapsed time, HTTP status, request ID and usage only
  when Hostman actually returns it. Missing usage remains unknown, not zero.
- `active_result_provider`: providers that contributed to the displayed result,
  independent of who wrote the final message. `kimi_status: partial` means some
  outlet requests failed even though useful combined results were returned.
- `summary_mode: returned_search_findings` on the result distinguishes direct
  formatting from a separately generated summary. `message_source: fallback`
  describes the deterministic formatter; `active_result_provider` and the
  recorded native calls show whether Kimi contributed the product content.
- `provisional_search`: the unchanged SerpApi query/candidate trace.

`web_search_performed` and source excerpts remain agent-reported, not an
independently verified tool log. A valid JSON reply or HTTP 200 alone does not
establish that a useful priced offer was found. Empty successful outlet results
remain distinct from failures.

The existing Hostman credentials, native endpoint and enabled Web Search
setting are reused. The agent's saved Playground prompt should honor the
current backend task and requested response shape rather than impose conflicting
exact-brand, liquid-only or priced-only restrictions on broad discovery.

Existing progressive clients see SerpApi first and Kimi additions on subsequent
polls. Synchronous clients still receive one final HTTP response; no server can
make them display separate temporary results without an existing polling flow.
