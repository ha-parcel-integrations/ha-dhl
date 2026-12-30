# Working in this repository

Home Assistant custom integration for **DHL**: an `account` source (DHL Paket
Germany, DHL Parcel Polska — a logged-in inbox) and a `tracking` source (keyless
lookups asked together and combined — the DHL Parcel gateway, Mój DHL, DHL
eCommerce Iberia, DHL Freight Sweden, DHL eCommerce UK, DHL Paket Germany — plus DHL Express, all code-based, no
account), and
an `api` source (DHL's official Unified tracking API on the user's own key,
code-based). Distributed via the Marketplace; not part of HA core. One carrier in the
[ha-parcel-integrations](https://github.com/ha-parcel-integrations) suite,
**generated from ha-carrier-template**. No DTO layer.

Three places hold the knowledge, and they do not overlap:

| What | Where |
|---|---|
| How this integration is built, and why it is built that way | [`ARCHITECTURE.md`](ARCHITECTURE.md) — read it before touching the OIDC session, the `fortschritt` ladder, the in/outgoing split, `account/countries/de/`, or anything in `tracking/` or `api/` |
| Endpoint mechanics, status vocabularies | `carrier-research/dhl/api/` (private repo). **Never** duplicated into this repo |
| Suite-wide conventions | [`.github/CONVENTIONS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/CONVENTIONS.md) |

This file is the short list of things an agent must not get wrong.

## Shared conventions — fetch when relevant

Don't fetch `CONVENTIONS.md` every session — fetch it **before** you act in one
of these areas:

| Before you … | Fetch `CONVENTIONS.md` § |
|---|---|
| touch entities, sensors, config/options flow, coordinator, diagnostics, translations | *Home Assistant developer docs* (its table points on to the canonical HA page — don't rely on memory) |
| add/rename a parcel field, a `ParcelStatus`, or a bus event; change the sort/first-refresh; touch unmapped-status logging | *Parcel contract* — exact key set, units, sort, events + suppression; `test_parcels.py::test_normalize_publishes_exactly_the_canonical_keys` guards the key set |
| change which optional field this carrier populates vs. always returns `None` | Update that source's entry in `const.py`'s `CAPABILITIES_BY_VARIANT` in the same commit — it feeds the comparison table on the docs site, so an unreflected change is a wrong claim on the website |
| ship anything that rests on unconfirmed data | *Unconfirmed data* — one-shot WARNINGs for every guessed shape/code |
| consider "fixing" a lint/pattern the skill flags (poll interval, inline client, sync requests) | *Deliberate skill divergences* — likely intentional, don't re-flag |
| commit, bump, tag, release, or write release notes; add a feature without a test | *Workflow / Commits / Versioning / Testing* |

**Structure, options flow, dynamic polling and module layout are suite-wide**
and identical in every carrier — the authoritative spec is
[`ha-carrier-template/scaffold/AGENTS.md`](https://github.com/ha-parcel-integrations/ha-carrier-template/blob/main/scaffold/AGENTS.md).
Where this repo diverges from it, that is recorded below under
*Divergences from the scaffold*.

**Suite-wide tripwires, kept inline on purpose:**
- **First refresh in `__init__.py`, before `async_forward_entry_setups`** — from
  a forwarded platform HA can't catch `ConfigEntryNotReady` and half-sets-up the
  entry. Runtime-only; tests don't catch a regression.
- **Setup stale-entity sweep is scoped to `domain == "sensor"` and skips
  `non_parcel_unique_ids`** — else it deletes the refresh button / the
  summary+diagnostic sensors. Add a new non-parcel sensor's unique_id to the set.
- **Per-parcel sensors are removed by the summary sensor** via
  `entity_registry.async_remove` (self-removal races and leaves ghosts).

## Load-bearing DHL decisions — do not refactor away

**Never change the OIDC client id, redirect URI or `claims` without a live
re-test against a real account with real parcels.** Logging in with the wrong
client id *succeeds* — tokens issued, no error — but silently returns an empty
account inbox on every poll. A change that still logs in proves nothing.
`DHL_DE_LOGIN_CLAIMS` (`post_number` specifically) is part of this.

**A refreshed ID token without `post_number` must force a reauth.** `claims`
is only sent at `authorize`, never on `grant_type=refresh_token`, and a
refreshed token that comes back without the account claim still authenticates
— the inbox just answers HTTP 200 with an empty list forever. Confirmed live
on a reporter's account (issue #6): the six identity claims
(`post_number`, `email`, `display_name`, `customer_type`, `last_login`,
`service_mask`) were gone while `sub`, `sid` and `auth_time` were unchanged.
Re-authenticating is the only recovery, so `_async_refresh()` raises
`DHLDeAuthError` — after recording a rotated refresh token, never before.

**A failed enrichment must never be reported as an empty inbox.**
`needs_enrichment()` and `is_not_found()` both key off a missing
`sendungsdetails.sendungsverlauf`, so an un-enriched stub *is* "not found" by
construction. Letting a failed by-number fetch fall through to the not-found
drop makes a real parcel disappear on HTTP 200, with no warning and no reauth
prompt — `async_get_incoming()` therefore
raises when enrichment failed for every element.

**Requests must originate from a German IP.** The endpoint does not answer a
non-German client correctly — country-level, not bot detection. Developing from
elsewhere needs a German VPN/VM, or every request stalls until
`DHL_DE_REQUEST_TIMEOUT_SECONDS`.

**Every DE request keeps its explicit 30 s timeout.** Without one, a stalled
first refresh hangs for aiohttp's 300 s default with nothing logged (HA
suppresses first-refresh tracebacks), by which time the refresh token has
rotated server-side and the retry gets `invalid_grant`. `config_flow.py` catches
`TimeoutError` alongside `aiohttp.ClientError` — a total-timeout raises the
former.

**Removing a German account entry revokes its refresh token, best effort**: a failure
logs one warning and never blocks the removal.

**The stored credential is the refresh token, never a password.** One forced
refresh on a 401, **never a retry loop**. A rotated refresh token must be
persisted (`pop_refresh_token_changed` → written back to `entry.data` after
every poll) or a restart resumes with a dead token.

**`AT_PICKUP_POINT` is not in `_LADDER`; it is derived.** A Packstation arrival
is `fortschritt` 4 with a `zustellung.packageStationType` starting with
`PACKAGE_STATION` and `abholcodeAvailable` true (issue #7). The prefix match is
load-bearing: a smart Packstation reports `PACKAGE_STATION_SMART`, and an exact
match left those parcels on `out_for_delivery`. A Filiale/Paketshop has no
structured field, so it falls back to the text "zur Abholung bereit" in
`status`, `kurzStatus` or the newest event — third-party evidence, keep the
structured check first. Whether the two Packstation fields
already appear while the parcel is still on the vehicle is unverified. The same
three texts reading "in die Filiale umgeleitet" or "in Filiale abholbereit"
put a rung-4 parcel back on `in_transit`; "zur Abholung bereit" wins. Match
those phrases only, never a bare "Filiale". "gewünschten Liefertag" (held for
the chosen day, issue #55) is `in_transit` too.

**Contested fields code both branches and warn — don't collapse them to one.**
The delivered flag (`istZugestellt` else derive from the ladder, warn on
disagreement), `raw_status` (`.status`, log `.kurzStatus`), and the delivery
window (`Von`/`Bis` pair, else singular `zustellzeitfenster`/`zustelldatum`).
The window's pair branch is **confirmed live** (issue #26) and no longer
warns; the singular keys still warn, one WARNING per key. **The pair arrives
as bare dates until the delivery day**, then with a time of day and the
Berlin offset once live tracking starts (issue #41). A date-only `Bis` is
stretched to the end of that day, and the day is resolved in
`Europe/Berlin`, never in Home Assistant's own zone. A `liveTracking.timeframe`
with ISO times wins even over a timed pair: on the delivery day DHL sends both
with different times and dhl.de shows the timeframe (issue #60). A bare time
is unseen: it only fills a date-only pair, on the pair's own day (issue #38),
and its first use or an unreadable value warns once with the timeframe. A `services.wunschtag` later than the
window's day (or with no window) wins as a whole Berlin day: DHL leaves the
pair on the original day after the recipient moves it (issue #55). A parcel out for
delivery with no window at all gets the whole Berlin day of `datumAktuellerStatus`,
never a tracked letter (ha-parcel-aggregator#47). The rest of `liveTracking` is never logged:
its coordinates can place the van near the recipient. `raw.stops_away` is
read from `countdownTextKey` (see ARCHITECTURE.md). The van's own position
(`tourCoords`, never `destinationCoords`) reaches a `device_tracker` only with
the opt-in `live_tracking` option, through `coordinator.live` — never through
events, logs or diagnostics. `destinationCoords` leaves the coordinator only as
the matching zone's entity id, `raw.destination_zone` (issue #56). `normalize_parcel_de` publishes `raw` through
`_published_raw`, which drops every live-tracking coordinate and
`services.verfuegen.zsmShipmentToken` (`raw` reaches sensor attributes and
events); keep it that way. The tracker platform loads for German account entries only, and
trackers are removed only after a complete poll (`live_complete`).

**A tracked letter has its own two-step ladder and is presumed delivered.**
`briefSendung` or `eingeschraenkteVerfolgung` true *and* `maximalFortschritt`
2 select `_LETTER_LADDER` (0 registered, 1 in transit, 2 out for delivery),
for incoming and outgoing alike (issue #53, a real outgoing Kompaktbrief). Rung
2 is "geht in die Zustellung": DHL never scans the delivery and
`istZugestellt` stays false, so the top rung is not a delivery, the
flag/ladder disagreement does not warn, and a letter is exempt from the
stall WARNING. By the maintainer's choice a letter turns `delivered`
`DHL_LETTER_DELIVERED_AFTER_DAYS` (2) Berlin days after the day it went into
delivery, read from the "am DD.MM.YYYY in die Zustellung" text, else
`datumAktuellerStatus` (the real letter had neither that nor event dates);
`delivered_at` is the start of that day. No date at all: it stays out for
delivery. A letter flag on a 5-step ladder keeps the parcel path.

**The out-for-delivery stall WARNING is on a wall clock, never a poll count.**
`DHL_OUT_FOR_DELIVERY_STALL_HOURS` (48 h) is what separates a Filiale arrival
the ladder cannot express from a parcel that is simply still on the van. The
first version warned after two polls, which at the 15-minute hot interval
meant every ordinary parcel out for delivery (issue #27). Don't tighten it
back toward a poll count or a same-day threshold.

**Outgoing keys delivery detection differently from incoming — on purpose.**
An outgoing parcel's `status` starts `UNKNOWN` (the ladder was calibrated
against incoming sources only; a tracked letter is the exception, and a
sender's Packstation drop-off text anywhere in the status or events is
`in_transit`, issue #59 — a Filiale drop-off text is unseen) and `istZugestellt` lifts it to `DELIVERED`; an
outgoing return keeps its normal mapping (the return flags set `returning` on
incoming parcels only) and is `delivered` once it arrives. A finished
`RETURNING` parcel is delivered without being `DELIVERED`, so
`_fire_outgoing_change_events` detects the terminal hop from the `delivered`
bool, not `status == DELIVERED`. **Do not "simplify" this back to mirroring
`_fire_change_events`.**

**The outgoing direction value is `ABGEHEND`, not `AUSGEHEND`.** Both OSS
sources named `AUSGEHEND`; the first real outgoing parcel ever seen on a real
account (the maintainer's own) said `ABGEHEND`, and until then every
outgoing element fell through to the incoming default. Both are recognised now.
When a vocabulary in this integration comes only from reconstruction sources,
treat it as a hypothesis — the unrecognised-value warning is what catches it.

**`sender`/`receiver` come from `sendungsinfo.sendungsname` keyed on
`sendungsrichtung`**; an unrecognised direction warns once and leaves both
`None` rather than guessing. `.zustellung.empfaenger.name` is **not** mapped to
`receiver` — it means "who physically took the parcel", not the addressee.
`sendungsdetails.panEmpfaenger.name` **is** mapped, but only as a fallback for
an element that carried no `sendungsname` (issue #18) — reconstruction-grade,
so drop it if a real export shows it naming anyone but the addressee.
`sendungsdetails.versender.name` is the same kind of fallback for `sender`
(issue #26); it means the sending party whatever the direction, so it fills
`sender` on an outgoing parcel too, where `sendungsname` is the recipient.
There is an open risk that the authenticated by-number path returns `ANKOMMEND`
unconditionally; see [`ARCHITECTURE.md`](ARCHITECTURE.md).

**Diagnostics redact leaves, never containers.** `TO_REDACT` deliberately
excludes `zustellung`/`empfaenger` — they're objects, and `async_redact_data`
replaces a redacted key's whole value, collapsing the nesting a tester's export
needs. `CONF_TRACKED_CODES` is redacted by hand (a bare string list has no key
to match).

**On the account source `weight`/`dimensions` are always `None`; `pickup_point`
is the name in the link of the pickup event** (parsed from the link text, address
left off), and stays set after collection. Keep `const.py`'s `CAPABILITIES_BY_VARIANT["Account"]` in sync if that
changes.

**Letters (Briefankündigung) never fail the parcel poll, and never publish
their photo id.** `_async_update_letters` runs after the parcels, at most
every 30 minutes, and swallows every error; its request has its own path that
never refreshes the token on a 401 and never logs a body. The photo URL's id
is the AES-GCM key source, so attributes, events, logs and diagnostics carry
only its SHA-256 prefix. The
grant is redeemed right after fetching the list, never from the last poll
(issue #65). Both photo-host requests carry the `dhli` cookie; it goes to
`www.dhl.de` and `DHL_DE_LETTERS_IMAGE_HOST` over https, never anywhere else. See
ARCHITECTURE.md's "Letter announcements".

**Do not design toward folding in `ha-dhl-nl`.** It is a separate released repo
on a different backend. Folding it in as `account/countries/nl/` is a later
repo-consolidation decision, and NL's auth model shares nothing with DE's — no
shared config-flow base class is worth building for two data points.

## Load-bearing PL decisions — do not refactor away

**The raw `status` (`TT_*`/`SP_*`) code is the primary status source; never
flip that order.** `_RAW` in `account/countries/pl/__init__.py` decides whenever it
knows the code. `menuTimelineLabel.status` is only the fallback for a code
that isn't in `_RAW` yet, and which vocabulary it carries is **contested**
(`carrier-research/dhl/api/dhl-pl/tracking.md`, "Contested: what
`menuTimelineLabel.status` carries"): the 9-value coarse ladder (`_LADDER`)
or the timeline names (`_TIMELINE` — `DeliveredToLocker`,
`RetrievedFromPoint`, …). Two live values have been seen: `Delivered`, which is
in both, and `DeliveredToLocker`, which is only in `_TIMELINE`. That points to
the timeline names, but one parcel does not rule the ladder out, so the
fallback still accepts both tables; they overlap only on `Route`, `Delivery`
and `Delivered`, which map the same way.

**`SP_DSP` is the one exception to that order.** A real parcel carried
`SP_DSP` while it waited in a locker, with `DeliveredToLocker` as its timeline
step. So for this code alone `DeliveredToLocker`/`DeliveredToPoint` give
`at_pickup_point`; with any other step it stays `in_transit`. Don't map
`SP_DSP` to `at_pickup_point` outright (it may also cover a drop-off at a
point; unconfirmed), and don't widen the exception to other codes without a
real parcel. `DeliveredToPoint` is inferred from the locker case and warns
once; drop that warning when a real parcel confirms it.

**The access token is split across two cookies on purpose.**
`DHLPlSession._adopt_access_token` writes a minted JWT's `header.payload` into
`access-token` and its signature into `access-signature` — exactly how DHL's
own `Set-Cookie` does it. `/auth/refresh` authenticates via this pair and never
re-issues it itself; writing the whole JWT into one cookie does not
reconstitute a valid credential, and the 30-minute session window only slides
because this method puts the minted token back into the jar every time.

**Refresh runs before every poll, not just after a failure.**
`async_get_incoming` always calls `pl_session.async_refresh()` first — the
cookie jar, not the short-lived bearer token, is the durable credential, and
persisting the rotated jar after every successful poll (`account/coordinator.py`) is
what survives a restart.

**`/auth/refresh` is useless once the access token has actually expired — that
is what `/auth/recover` is for.** Refresh authenticates *with* the access-token
cookie pair, so a token past its 30-minute life gets `401 invalid_token` and no
amount of retrying helps. Any HA downtime longer than that window therefore
costs the user a fresh SMS login. `_async_recover` trades the durable
`access-remember` cookie (the `rememberMe: true` artifact, verified live
against a session that had been dead for 36 minutes) for a new
token, with no Altcha and no SMS. **Do not "simplify" the 401 branch of
`async_refresh` back into raising `DHLAuthError` directly** — that reintroduces
an SMS prompt after every restart that takes more than half an hour. Only an
outright `400`/`401`/`403` from recover means the credential is really gone; a
5xx stays a `DHLApiError` so an outage can't push the user into a reauth flow.

**A 401/403 from the inbox or observed-list call is a session death, not a
generic API error.** Both branches in `async_get_incoming` raise
`DHLAuthError` on 401/403 — a refreshed token can still be rejected by these
calls in ways the refresh call itself won't catch — so the coordinator starts
reauth instead of retrying a call that will never succeed.

**The config flow's throwaway session must be closed, not just discarded.**
`_get_pl_session()` opens its own `aiohttp.ClientSession` (a dedicated cookie
jar is why — DE never needs one, since it reuses HA's shared session).
`async_step_pl_sms` calls `session.aclose()` itself once the cookie jar has
been exported; `DHLConfigFlow.async_remove()` covers the abandoned-flow case
(the user quits between the phone and SMS steps). Dropping either leaves an
unclosed `ClientSession`, which `pytest_homeassistant_custom_component`'s
cleanup check turns into a flaky test failure under `--cov` — it will not
reliably reproduce without coverage instrumentation, so don't dismiss it as a
one-off if it resurfaces.

## Divergences from the scaffold

Everything not listed here follows the scaffold exactly.

*Options and reloads* — DHL is account-based (an `OptionsFlowWithReload`, no
update listener; code-based entries keep their listener and set
`automatic_reload = False`) but is also the suite's **first account-based carrier with a
`track_parcel` service**, for its by-number half. On an account entry
`services.py` nudges the coordinator directly with `async_request_refresh()`
after an add/remove rather than using either stock mechanism; on a tracking or
api entry the update listener does it, so the service must not nudge too.
**Without `config_entry_id` a lone account entry stays the default even next
to code-based entries** — that is what pre-#14 automations rely on; don't
"simplify" it to "more than one entry needs `config_entry_id`". `options.async_init`'s form never touches
`CONF_TRACKED_CODES` — the schema carries it through untouched on submit, so a
`dhl.track_parcel` call is never wiped by an unrelated options edit.

*Polling* — unconditional and status-driven, no user-facing interval, and the
mid tier is **30 min** rather than the scaffold's 45. On top of the scaffold's
tiers there is a **2-minute live tier** (`DHL_POLL_LIVE_INTERVAL_MINUTES`):
while the opt-in `live_tracking` option is on and DHL shows a van
(`coordinator.live` not empty), the account polls every 2 minutes (plus a
per-install offset of under a minute, `live_poll_interval`) instead of
the 15-minute hot tier, because the van's position is the point of the
option and would otherwise only jump every 15 minutes. It ends with the
delivery. Account-based, so it never
fully stops. The `api` source reuses the tiers but does stop once nothing is in
flight.

*Module layout* — three setup-flow sources (`account/`, `tracking/`, `api/`), each a
self-contained package with its own `client.py`/`coordinator.py`/`parcels.py`;
the domain root dispatches on `CONF_SOURCE`
and otherwise carries no source-specific logic. Within `account/`, the
country-split build means several of *its* modules dispatch instead of
implementing:

| File | Carrier-specific? |
|---|---|
| `__init__.py` (source dispatch, setup/unload for all three) | no |
| `coordinator.py` / `parcels.py` (domain root) | no — compatibility re-exports onto `account/coordinator.py` etc., for the pre-split public import path |
| `const.py` | partly (shared contract + DE-specific/PL-specific/tracking-specific constants) |
| `config_flow.py` (source menu + account's country router/OIDC/SMS flows + tracking's and api's setup/options steps) | **yes** — no precedent elsewhere in the suite |
| `services.py` (`dhl.track_parcel`/`untrack_parcel`/`update_contents`) | no — every source; dispatches on the resolved entry's source (`CONF_TRACKED_CODES` for an account, `CONF_PARCELS` otherwise) |
| `account/client.py` (transport dispatcher; error types in `const.py`) | no — dispatches into `account/countries/de/` and `account/countries/pl/` |
| `account/parcels.py` (`normalize_parcel`/`is_outgoing` country dispatch, sort, delivered-filter) | no — dispatches into `account/countries/de/` and `account/countries/pl/` |
| `account/coordinator.py` | partly (tracked-code merge, rate-limit/stall WARNINGs, PL cookie-jar persistence) |
| `account/countries/de/__init__.py` (transport, ladder, `normalize_parcel_de`) | **yes** |
| `account/countries/de/session.py` (OIDC token lifecycle) | **yes** |
| `account/countries/pl/__init__.py` (transport, status maps, `normalize_parcel_pl`) | **yes** |
| `account/countries/pl/session.py` (Altcha solver, SMS auth, cookie-pair session lifecycle) | **yes** |
| `tracking/__init__.py` (shape classification, code routing) | **yes** |
| `tracking/gateway.py` (client + `normalize_parcel_gateway`) | **yes** |
| `tracking/express.py` (client + `normalize_parcel_express`) | **yes** |
| `tracking/hamta.py` (client + `normalize_parcel_hamta`) | **yes** |
| `tracking/mojdhl.py` (client + `normalize_parcel_mojdhl`; reuses the PL Altcha solver and status map) | **yes** |
| `tracking/iberia.py` (client + `normalize_parcel_iberia`) | **yes** |
| `tracking/ecommerce_uk.py` (page parser, client + `normalize_parcel_ecommerce_uk`) | **yes** |
| `tracking/paket.py` (client only; normalized by the account's `normalize_parcel_de`) | **yes** |
| `tracking/budget.py` (`RequestBudget` token bucket) | no |
| `tracking/coordinator.py` (routing, Express queue/throttle, events) | no |
| `tracking/parcels.py` (per-backend dispatch, `merge_parcels`, sort, filters) | no |
| `api/__init__.py` | no — the old `api.py`: re-exports the *account* client for the pre-split import path |
| `api/client.py` (`DHLUnifiedClient`, `DHLUnified…` errors) | **yes** |
| `api/parcels.py` (`normalize_parcel_unified`, `pick_shipment`) | **yes** |
| `api/coordinator.py` (spaced sequential poll, 429 backoff, retention cap, events) | partly (the polling model is the scaffold's; the spacing and retention cap are DHL's terms) |

*DHL eCommerce UK's `raw` is a subset of the page* — every other backend
keeps the carrier's answer as `raw`; this one keeps a reduction of it, because
the page carries personal data next to the status. The sender's reference and
the signatory are never kept. Of the delivery message, only the "due to be
delivered on …" part is kept (the same element shows "Signed for by <name>
on …"). Headlines and event messages keep "Your shipment N (…)" and the
phrase's key: the known lead it starts with, else its first lowercase words
(at most four), which stops before a name. The unrecognised-status WARNING
logs that key, never the carrier's text. Don't widen `raw` back to the page's
full wording.

## Load-bearing tracking decisions — do not refactor away

**The keyless backends are asked together and combined; Express is never one
of them.** `_KEYLESS_CHAIN` (gateway, Mój DHL, Iberia, Hamta, Paket, eCommerce UK) runs in parallel
every poll. **Do not go back to first-answer-wins**: one parcel crosses
networks — a German Weltpaket shows only its announcement on the gateway and
its delivery on Iberia — so while a code's answers show no more than
`registered`, every backend that accepts it is asked. Once it moves, and once
it is delivered, only the backends that answered are. `merge_parcels` lets
the backend with the newest scan decide (chain order breaks a tie) and fills
gaps from the others. A barcode-shaped code the round can't resolve must
still never go to Express, and a bare 10-digit code never goes to the
gateway — see `ARCHITECTURE.md`'s "Tracking source" section for why. Only a
code matching no known shape goes on to Express after the round.

**The Express check digit is a routing decision.** A 10-digit code whose last
digit is not the first nine modulo 7 is `SHAPE_TEN_DIGIT`: Hamta and Iberia
only, never Express. Every real Express AWB seen passes it; test fixtures
for Express codes must too.

**DHL Iberia's answer is bound to its echo.** `async_fetch_iberia` drops an
answer whose `ExpeditionNumber` is not the code asked, treats `204`/`409` as
not found and a non-JSON `200` (its firewall) as an error, and never sends an
empty number — Iberia answers that with someone else's parcel.

**DHL eCommerce UK's answer is bound to its headline.** It is a scraped
page, not an API: `parse_tracking_page` returns `None` for the "unable to
find a match" page and for a headline naming another number, and
`async_fetch_ecommerce_uk` treats a non-HTML answer as an error. Only
14-digit codes of no other shape are sent. Its `url` is kept (dhl.com does
not know these shipments) — don't fold it back into the dhl.com override.

**Mój DHL's `422` fails the whole batch.** One number its validator rejects
(anything under 11 characters, or malformed) turns the entire
`/shipment/status` request into a `422` naming it. `async_fetch_mojdhl`
skips short codes and retries once without the named numbers; drop either
and one bad tracked code stops every Mój DHL parcel from updating.

**DHL Paket Germany's keyless lookup only answers a German IP, and its
answer is not bound to the code asked.** `tracking/paket.py` sends the
account endpoint's by-number query without the `dhli` cookie. The answer can
carry other shipments the same visitor looked up before, so only the
element whose `id` is the code counts, and `is_not_found` decides a miss. A
non-German IP fails every request alike, possibly only after the 15 s
timeout, so a redirect, a non-JSON answer or a transport failure is
`DHLPaketUnreachableError`: it cancels the rest of the batch, and the
coordinator skips Paket for the rest of the run with one WARNING
(`paket_unreachable` in diagnostics). Any other Paket error, and every other
backend's, still warns on every poll. The user-facing texts (log, README)
deliberately do not mention the German-IP condition. A parcel Paket decides keeps
`normalize_parcel_de`'s dhl.de link instead of the dhl.com page.

**A code no backend knows warns once per run.** `_warn_not_found` waits
until an Express-routed or unknown-shape code has had its Express attempt,
so a code still queued for Express never warns early (issue #36: a
`00340…` code sat on `unknown` with nothing in the log).

**DHL Freight Sweden is a fallback behind Express for a code with a valid
Express check digit.** Only an Express request that leaves no Express record
sends such a code on to Hamta and Iberia (`_async_try_fallbacks`). Once
either has it, the code is in `_sources` and never re-enters the Express
queue. The status follows Mitt DHL's own
card precedence (`isCollected` → `isTimeout` → `isTerminated` →
`isReadyForCollection` → newest event), and hand-over is `21/0` for home
delivery but `21/908`/`21/13` for a service point, where `21/0` is only the
drop-off.

**The Express half is a shared single-token-bucket queue, not one budget per
code.** `tracking/coordinator.py` spends at most one Express request per poll
cycle, chosen by `_express_queue`
(never-attempted-first, then an overdue band, then `_QUEUE_PRIORITY`). **Do
not** give each tracked Express code its own budget; that was measured to
answer only a handful of requests total, not per code.

**A `DRG10012` match in the response body is a stand-down signal, matched on
the body, never the HTTP status alone.** It has been observed riding a `503`,
but the mechanics research is explicit that it is not guaranteed to. Treat it
as `DHLExpressThrottledError`, never as a fatal error — a stand-down must be
scheduled at least `DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS` out: a
shorter one polls straight back into the cooldown it's waiting out. The
`_standing_down`/`_schedule` split exists to stop that.

**A 401/403 from the Express endpoint is `DHLExpressCredentialError`, never
`DHLAuthError`.** There is no user credential to reauthenticate with, so this
must never reach Home Assistant's reauth flow — the coordinator disables
Express fetching for the rest of that running entry and logs one WARNING
instead.

**The gateway's request batching must match on the `barcode` field, never
array position.** An unresolved code in a batch is silently dropped from the
response, not erred — `tracking/gateway.py::async_fetch_gateway` builds its
result dict keyed on each returned item's own `barcode`.

**Gateway events map on the fine `status` first, then `category`.**
`tracking/gateway.py::_map_event` drives both the parcel status (last event)
and every history entry. `_STATUS_MAP` maps the ECOMMERCE statuses, because
the category alone cannot express `at_pickup_point` or `returning`, and
`INTERVENTION` covers both a harmless reschedule and a cancelled delivery.
**Do not add `PARCEL_RETURNED_FROM_ROUTE` or `PARCEL_READY_FOR_RETURN_TO_HUB`
back as `returning`.** On this gateway both show up in the normal outbound
flow of a parcel dropped off at a ParcelShop, which then went on to be
delivered (a real parcel). Only an unmapped *category* warns: the
CDEx/Express fine statuses (`SCAN_OK_GATEWAY`, `PROCESSED_AT_LOCATION`, …)
are not in the table and fall back to their category silently.

**`RETURNED_TO_SHIPPER` is checked on the *last* event only.** A return
shipment's log has been observed to resume with further `UNDERWAY` events
after a `RETURNED_TO_SHIPPER` event — its presence anywhere in the log is not
"stop watching this parcel".

**Express checkpoints map on their start, and only for text seen on a real
parcel.** The checkpoints carry free English text and no code, with the
facility appended in capitals (`Processed at MILAN - MALPENSA - ITALY`), so
`_CHECKPOINT_PREFIXES` matches the start of the text. Anything else is
`unknown` with one WARNING per description, with the facility stripped so a new
location doesn't warn again. Only a top-level `status` of `DELIVERED`
decides; otherwise the parcel status is the newest checkpoint's, falling
back to `in_transit` on a future EDD. Before delivery the top-level `status`
is empty or `IN TRANSIT` (issue #40); any other value warns once but still
falls through to the checkpoints, never to `unknown`. A code with no checkpoints at all (the
not-yet-fetched placeholder) is `unknown` without a warning.

**Express times: the EDD is UTC, the checkpoints are local.** The backend
converts `eddDate`/`eddTime` to the request's `timezoneOffset` (sent as
`+00:00`), so `planned_from` is labelled UTC; change that offset and the EDD
moves with it. Checkpoint `date`/`time` do not move — they are the facility's
own clock — and the payload carries no zone. `_location_zone` takes it from the
country the `location` ends in, for single-zone countries only; anything else
stays offset-less rather than being passed off as UTC.

**Interval scheduling stays split.** `tracking/coordinator.py` reuses
`account/coordinator.py`'s `compute_poll_interval` for the whole coordinator's
cadence (the gateway is cheap and unthrottled) and only overrides it when an
active Express stand-down outlasts that cadence. **Do not** make the whole
coordinator's interval budget-driven: the gateway is a
second, cheap backend to poll on a normal cadence, and most
installs will have no Express-shaped codes tracked at all.

**The tracking coordinator's `Store` is what makes the budget a budget.**
`async_load_cache()` runs before the first refresh and `_persist_cache()`
after every poll. Drop either and every restart spends an Express request the
backend never granted, or cuts a running stand-down short. The stand-down is
persisted as a UTC deadline, never a duration. Cached raw payloads without the
backend marker are discarded on load.

**`tracking/parcels.py::normalize_parcel` dispatches on a private
`_dhl_backend` marker the coordinator stamps onto every raw payload before
normalizing, and strips again before it reaches `raw`.** Don't let that
marker leak into a published parcel's `raw` field, and don't try to infer the
backend from the payload shape instead — a placeholder for an unfetched code
has too little shape to infer from reliably.

## Load-bearing API decisions — do not refactor away

**`api/__init__.py` is also the compat shim.** `custom_components.dhl.api`
was a module re-exporting the account client; it is a package now, and
its `__init__.py` still re-exports `DHLApiClient`/`DHLApiError`/`DHLAuthError`
from `account/client.py`. Those names mean the *account* transport — the API
source's own classes are `DHLUnified…` on purpose. `test_compat_shims.py`
guards this; never edit that test to make a change pass.

**Requests are sequential and at least 5 s apart, never gathered.** DHL allows
one call per 5 s per key. `_async_pace()` tracks the last request across polls
too, because an options change refreshes right after a scheduled poll. Do not
"speed this up" with `asyncio.gather`.

**A 429 stops the poll.** The rest of the codes would only hit the same limit;
`UpdateFailed(retry_after=…)` takes DHL's `Retry-After`, else exponential
backoff. The cache keeps the last good shipments.

**A 401/403 on any code is a reauth for the whole entry.** One key covers every
code — unlike the tracking source's Express backend, this *is* the user's
credential, so HA's reauth flow is right. Reauth accepts any working key and
moves `unique_id` with it; a revoked key is usually replaced, not restored.

**The status is the `statusCode` baseline until a real parcel says more.**
`_REFINEMENTS` in `api/parcels.py` is empty on purpose: the source was built
against DHL's OpenAPI spec with no captured payload. Add a `(service, status)`
pair only for text a real parcel has shown. `status_catalogue.csv` in the
research repo is a hypothesis, not a mapping table.

**30 days after delivery a shipment is gone.** DHL's API terms: the
coordinator drops a parcel delivered longer ago than
`DHL_UNIFIED_MAX_RETENTION_DAYS` from its cache and every list, whatever the
retention option says, and never fetches that code again while it is tracked.
Do not add a `Store` to this source — the in-memory cache being the only copy
is what makes this hold.

**Every entity of an api entry carries DHL's attribution line**
(`device.py::attribution`) — also a term of the API, not a style choice.

**Never the key in a `unique_id`, title, log or diagnostics.** `unique_id` and
title carry a SHA-256 prefix; the key lives only in `entry.data`.

## Parcel contract: window, pickup, delivered

- `delivery_window.py` holds the helpers every source shares (`planned_window`,
  `planned_for_status`, `is_pickup`); never copy them into a source. Backends
  without a country (gateway, express, unified, mojdhl) read a window in Home
  Assistant's own zone, Germany in `Europe/Berlin`.
- `planned_*` are emptied at `at_pickup_point`, `returning` and `delivered`; a
  single moment runs to 23:59:59 of the local day, so no coordinator stretches
  it afterwards.
- `delivered` is `status is DELIVERED`, plus `returning` once the carrier says
  the return is finished (Germany: `istZugestellt`; gateway: `deliveredAt`). The
  flags decide the status, never `delivered` afterwards, and a finished return
  fires no `_delivered` event.
- `pickup` stays true once a pickup-point parcel is collected (Germany: any
  event that said "zur Abholung bereit"; Poland account: `packageType` Locker).
  The public Mój DHL lookup has no structured field, so its `pickup` follows the
  status and timeline step only and can fall back to false after collection.
  Unified and express have no pickup points (constant `False`).
- Two pickup sensors: `awaiting_pickup` counts `at_pickup_point`;
  `en_route_to_pickup_point` counts parcels with `pickup` true that are neither
  `at_pickup_point` nor `returning`. Both exist on every source and read 0 until
  a parcel qualifies.
- An explicit delivered signal wins over `at_pickup_point` (gateway:
  `deliveredAt`). No payload has shown `deliveredAt` set on a drop-off at the
  point; if one does, the gateway must stop letting it win there.

## Next expected update diagnostic

`next_update` (diagnostic timestamp) is last successful poll + the coordinator's
current interval. `poll_paused` is true only when polling is disabled or there is
no interval: the quiet window is not a pause. It is an estimate (stagger,
backoff), never proof of a successful retrieval. The full text is in ARCHITECTURE.md.

## Running tests

```
python -m pytest tests/ --cov=custom_components.dhl
```

Coverage must stay **above 95%** (silver `test-coverage` rule). Run before
committing. A code change updates the README, `ARCHITECTURE.md` and this file in
the same commit; API mechanics go to `carrier-research/dhl/api/`, never
here.
