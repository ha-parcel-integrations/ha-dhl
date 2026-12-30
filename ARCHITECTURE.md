# Architecture

How `ha-dhl` is built and why it is built that way. `AGENTS.md` is the short
list of things not to get wrong; this file is the structure and the evidence
behind it. API mechanics — the OIDC discovery/token endpoints, the
`int-verfolgen/data/search` envelope, the `fortschritt` ladder, the tracking
gateway and Express mechanics, and every contested field — live in the
private `carrier-research/dhl/api/` and are never copied here.

Four things shape this repo. It has **three setup-flow sources**: `account`
(DE/PL, a logged-in inbox), `tracking` (DHL's keyless public tracking backends, combined,
plus DHL Express tracking, all code-based) and `api` (DHL's official Unified
tracking API on the user's own key, code-based). DE auth is a **one-time browser hop**
producing a refresh token; PL auth is a phone/SMS flow whose rotating cookie
jar is its credential. And a large share of the account source's payload
mapping is **inferred from third-party sources** rather than observed, so
nearly every decision there codes both branches and warns.

## Three sources: account, tracking and api

`custom_components/dhl/account/`,
`custom_components/dhl/tracking/` and `custom_components/dhl/api/` are
self-contained source packages, each
with its own `client.py`/`coordinator.py`/`parcels.py`. The domain root
(`__init__.py`, `config_flow.py`, `sensor.py`, …) dispatches on the entry's
`CONF_SOURCE` and otherwise carries no source-specific logic. An entry with no
`CONF_SOURCE` key predates this split and is an account entry — a default
read everywhere, never a migration.

`coordinator.py`/`parcels.py` still exist at the domain root as thin
compatibility re-exports onto `account/coordinator.py` etc., and the `api/`
package's `__init__.py` does the same for `account/client.py` — the pre-split
public import path (`custom_components.dhl.api.DHLApiClient…`) and any external
automation/test patching it keep resolving to the same objects. A package and
a module of the same name cannot coexist, so `api.py` became that
`__init__.py`; `DHLApiClient`/`DHLApiError`/`DHLAuthError` there always mean
the account transport, which is why the API source's own names are
`DHLUnified…`.

All three answer the same shape of question — "what's the status of this
parcel" — with no meaningful difference in user experience beyond how a hub is
identified (an account, a tracking code, or a key). That is why they are one
setup flow, `SOURCE_ACCOUNT`/`SOURCE_TRACKING`/`SOURCE_API`, not three
integrations.

## Account source: country split

`account/` is the country-split half — DE today, with the
`account/countries/<code>/` layout already in place for a second country.
DHL eCommerce NL is a *separate*, already-released repo
([`ha-dhl-nl`](https://github.com/ha-parcel-integrations/ha-dhl-nl)) on a
different backend, not something this repo extends. The maintainer's stated
intent is to eventually fold it in as `account/countries/nl/`, but that is a
repo-consolidation decision for later — **do not design toward it here.**

**The config flow's `account` step is a country router**, mirroring the
module layout. `async_step_user` shows the account/tracking source menu;
picking `account` shows a country picker (`COUNTRIES` — DE and PL) and
dispatches to `async_step_<code>`; `async_step_de` holds the entire
browser-paste OIDC dance. NL's auth model (email/password)
has nothing in common with DE's OAuth flow, so its step will look nothing like
`async_step_de` — **no shared base class is worth building for two data
points.** `unique_id` is `f"{country}:{subject}"`; reauth reads the country back
off the existing entry (`entry_data[CONF_COUNTRY]`) and never asks again.

## Tracking source: combined keyless backends, plus shape-routed Express

`tracking/` has no account and no login — a user pastes in tracking codes
(`config_flow.py`'s `tracking` step creates an empty hub; codes are added
through the options flow's "parcels" entry). The keyless backends are asked
together and their answers combined; the rationed Express backend is reached
by the code's *shape* (`tracking/__init__.py::classify_shape`):

| Shape | Backends | Modules |
|---|---|---|
| `3S…`, `JJD…`, `CR…`/`LX…` (DHL Parcel barcode families) | `api-gw.dhlparcel.nl` + `mojdhl.pl` + `clientesparcel.dhl.es` + `www.dhl.de` | `tracking/gateway.py`, `tracking/mojdhl.py`, `tracking/iberia.py`, `tracking/paket.py` |
| 10 digits with the Express check digit (a DHL Express AWB) | `dhle.dhl.com`, then `hamta.dhl.com` + `clientesparcel.dhl.es` | `tracking/express.py`, `tracking/hamta.py`, `tracking/iberia.py` |
| 10 digits without it | `hamta.dhl.com` + `clientesparcel.dhl.es` | `tracking/hamta.py`, `tracking/iberia.py` |
| Anything else | all six keyless backends that accept it (`track.dhlecommerce.co.uk` only for 14 digits), then `dhle.dhl.com` | all seven |

**The keyless round.** `_KEYLESS_CHAIN` in `tracking/coordinator.py` lists the
backends that are keyless and unrationed: the gateway, Mój DHL's public
lookup, DHL eCommerce Iberia, DHL Freight Sweden, DHL eCommerce UK and DHL Paket Germany's
by-number search (`tracking/paket.py` — the account source's endpoint without
the `dhli` cookie, normalized by `normalize_parcel_de`; it only answers a
German IP, so its first unreachable answer cancels its batch and takes it out
of the round until a restart). Every poll they run at
the same time (`asyncio.gather`), one batch each. A backend's batch is the
codes it has answered before, plus — while a code is not delivered and its
answers so far show no more than an announcement (`registered`/`unknown`, or
no answer at all) — every code it accepts. Once a code shows movement, only
the backends that answered it are asked. The search stays open on an
announcement because one parcel crosses networks: a German Weltpaket shows
only `PRENOTIFICATION_RECEIVED` on the gateway and its whole Spanish journey
on Iberia, which a first-answer-wins chain never reached. A failing backend
costs only its own answers. Every answer is kept per backend
(`_sources`); `tracking/parcels.py::merge_parcels` normalizes each with its
history, and the backend with the newest scan (or delivery moment) decides
status, dates, pickup point and `raw`; the chain order breaks a tie. Its
`sender`/`receiver`/`weight`/`dimensions` gaps are filled from the others,
and `history` is the union of all scans, oldest first. `raw` stays that one
backend's full record. Adding a keyless backend is one more entry, a fetch
that returns `{code: raw}` for the codes it knows, and a normalizer in
`tracking/parcels.py`.

**DHL eCommerce Iberia is one GET per code.** `clientesparcel.dhl.es`'s
`shipment-detail` takes one number, so `async_fetch_iberia` runs a poll's
codes in parallel, `DHL_IBERIA_MAX_PARALLEL_REQUESTS` at a time; one failing
code keeps the others' answers. An unknown number is an empty `204` (a number
it cannot parse a `409`); a non-JSON answer under `200` is its firewall and an
error, never a miss. An answer counts only when its `ExpeditionNumber` echoes
the code asked. Some shipments come back as a six-field shape without the
header (no weight, no ServicePoint) and `Status: 0`, so the status comes from
the scans alone: the newest mapped one, a movement after an `RT` being the
return trip. Depot scans carry code `ZZZ` or none at all, and the
registration is a code-less scan with `SolutionCode: DOC`. Scan times stay
offset-less local time; for picking the freshest backend they are read as
UTC, an hour or two off at most.

**DHL eCommerce UK is a page, read one GET per code.** DHL eCommerce UK
(DHL Parcel UK) has no keyless JSON endpoint; `track.dhlecommerce.co.uk/?con=`
answers a shipment number with a server-rendered page, and
`tracking/ecommerce_uk.py::parse_tracking_page` reduces it to a small `raw`
by its element ids: the headline, the progress-bar steps reached, the
delivery message with the announced window, the expected date and the
events table. Only 14-digit codes that reach the round with no other shape
are sent, `DHL_ECOMMERCE_UK_MAX_PARALLEL_REQUESTS` at a time. A `404` and the
"unable to find a match" page (no headline) are misses; a page whose
headline names a different number is dropped; a non-HTML answer is an error,
never a miss. Wording is matched on how it starts, so text after a known
phrase does not change the status; unmapped wording logs one WARNING (its
first few lowercase words, never the full text) and falls back to the
newest mapped event, then the progress bar. `raw` keeps no names: see
AGENTS.md, *DHL eCommerce UK's `raw` is a subset of the page*. Times are `Europe/London`.
The page shows any shipment to anyone holding its number, so only the codes
the user tracks are ever requested.

**Mój DHL answers for more than Poland.** `mojdhl.pl`'s public
`POST /shipment/status` is the lookup behind DHL Parcel Polska's tracking
page. It resolved a parcel posted in Poland and delivered in Czechia, which
no other backend here knew, and a `JJD…` barcode. Each request needs a fresh
Altcha proof of work, solved with the same `solve_altcha` the Polish account
login uses. Its validator rejects codes under 11 characters, and a single
rejected number fails the whole batch with a `422` naming it, so the client
skips short codes and retries a batch once without the numbers a `422`
named. The status comes from the same `TT_*` codes as the Polish account
(`map_pl_status`), with `timelineStep` as the fallback. One known code lets
the step overrule it: `SP_DSP` with `DeliveredToLocker` or `DeliveredToPoint`
is `at_pickup_point`, because a real account parcel carried `SP_DSP` while it
waited in a locker. `DeliveredToPoint` is inferred from that and warns once,
and the code has not been seen on this public lookup yet. The payload has no
event log, so `history` is always `None` for these parcels.

**The Express check digit keeps other 10-digit numbers off its budget.**
Every real Express AWB seen has the first nine digits modulo 7 as its last;
DHL Iberia's 10-digit expedition numbers did not. A 10-digit code that fails
the check (`SHAPE_TEN_DIGIT`) goes to Hamta and Iberia in the keyless round
and never to Express. One that passes still shares the shape with DHL Freight
Sweden and, one time in seven, Iberia: a code that leaves an Express request
without an Express record (not found, throttled, failed) is tried once on
`hamta.dhl.com` and Iberia together (`_async_try_fallbacks`). A code found
there leaves the Express queue for good and joins the keyless round. While
Express is standing down or disabled, one code per cycle without any record
yet is tried on the fallbacks instead; a miss there is not asked again from
that path, only after the code's next Express request.

**Express is never a link in the keyless chain.** Every barcode-shaped code
tried against the Express backend comes back a clean `[]` (not found, not an
error) — technically harmless, but wasteful of Express's scarce request
budget for a request that can never resolve. So a barcode-shaped code the
keyless chain cannot answer stays unresolved, and only a code matching no
known shape goes on to Express, and only when no keyless backend answered
it. A bare-digit code is not sent to the gateway either, which has never
resolved one.

**The gateway is keyless, unthrottled, and batched.** One request per poll
covers the whole batch the chain gives it, comma-separated
(`tracking/gateway.py::async_fetch_gateway`).
Unknown codes are dropped silently from a mixed batch, never erred — results
are matched on the returned `barcode` field, never array position.

**Express runs on a throttled queue.** A single request per poll cycle at most, gated by a token-bucket
`RequestBudget` (`tracking/budget.py` — capacity 1, refill ≈40 min, sized from
this repo's own measured cooldowns), which of several waiting
Express-routed codes gets that request decided by `_QUEUE_PRIORITY` +
never-attempted-first + an overdue band (`tracking/coordinator.py::
_express_queue`). A `DRG10012` body
match (any HTTP status, not just `503`) means "stand down", not "fatal error"
— exponential backoff capped, never shorter than a full refill interval, with
a per-install stagger + jitter. A 401/403 is different
again: fetching is disabled for the rest of that running entry
(`DHLExpressCredentialError`, never `DHLAuthError` — this is not a
user-reauthable condition).

**Interval scheduling is split, not budget-driven end to end.** The
gateway is cheap and normal-
cadence, so `tracking/coordinator.py` reuses `account/coordinator.py`'s
`compute_poll_interval` (hot/mid/quiet tiering) for the whole coordinator's
`update_interval`, and only overrides it with a longer wait when an active
Express stand-down outlasts that cadence (`_schedule`). The Express budget instead gates, independently, whether *this*
cycle's one affordable Express request happens at all — it never inflates the
interval for gateway-only installs, which are the common case.

**The Express queue state survives a restart.** The tracking
coordinator keeps a per-entry `Store` (`dhl.tracking_cache.<entry_id>`) holding
the last raw payload per code, every keyless backend's answer per code
(`sources`; a store written before that holds one per code and is read as
such), the budget balance, the stand-down deadline,
consecutive stand-downs and the per-code fetch times. It is loaded in
`__init__.py` before the first refresh and written debounced after every poll.
Without it every boot started the budget full and dropped a running
stand-down, so a restart during a cooldown polled straight back into it, and
Express parcels fell back to placeholders until the queue reached them again.
The stand-down is stored as a deadline, never a duration. The entry's store is
deleted in `async_remove_entry`.

**The DHL Parcel barcode-family regex was corrected during the build.** The
plan this shipped from specified `JJD[0-9]{21,24}` (21-24 digits after the
`JJD` prefix), but its own two cited real examples are 18 and 24 digits — the
regex would have rejected the shorter one. `DHL_GATEWAY_BARCODE_PATTERNS` in
`const.py` uses `JJD[0-9]{18,24}`.

## API source: one official endpoint, the user's own key

`api/` sends every tracked code to DHL's *Shipment Tracking – Unified* API
(`GET /track/shipments`, `DHL-API-Key` header, `language=en` so the status
texts are stable). One key covers every DHL division by number, so there is
no shape routing and no fallback into the tracking source's backends — and
none the other way. Mechanics: `carrier-research/dhl/api/dhl/`.

**A separate source, not a key on the tracking hub.** The tracking source's
tripwires assume it holds no user credential (`DHLExpressCredentialError` is
deliberately never `DHLAuthError`). Putting a reauthable key inside it would
break that, so the key gets its own entry and its own reauth path.
The cost, two parcel lists for a user with both, is
accepted.

**One entry per key.** `unique_id` is `api:` plus the first 12 hex characters
of the key's SHA-256, and the title carries six of them; the key itself is
only ever in `entry.data`. Reauth accepts *any* working key and moves the
`unique_id` with it (refusing one another entry already uses): a revoked key
is usually replaced by a new one, so insisting on the old key's identity would
make reauth impossible.

**The key is one credential for every code.** A 401/403 on any code raises
`ConfigEntryAuthFailed` for the whole poll. Validation in the config flow
spends one call on a dummy code, where a 404 means the key works.

**No budget, but two hard limits.** No `RequestBudget`, queue or `Store` —
the account-less polling model. Requests are sequential and at least
`DHL_UNIFIED_MIN_REQUEST_GAP_SECONDS` (5 s) apart, tracked across polls, never
gathered: DHL allows one call per 5 s per key. A 429 stops the poll and raises
`UpdateFailed` with `retry_after` (DHL's `Retry-After`, else `60 s · 2^n`,
capped at an hour), like the scaffold. The standard key's 250 calls a day at
the 30-minute tier cover about five parcels in transit; beyond that the day
runs on backoff. Delivered codes are not fetched again, and with nothing left
in flight the coordinator stops until an options change refreshes it.

**Built against the OpenAPI spec, not a captured payload.** The status is the
five-value `statusCode` baseline; `_REFINEMENTS` (keyed on
`(service, status)`) stays empty until a real parcel shows which fine text
means `out_for_delivery`, `at_pickup_point` or `returning`. A `statusCode`
outside the enum is `unknown` with a one-shot WARNING. Several shipments for
one code take the one whose `id` matches, else the first, and warn once.
`barcode` is always the code the user entered, never DHL's `id` (which stays in
`raw`): the sandbox answered a `00340…` code with a different `id`, and the
options list, the services, the per-parcel sensor and the tracking link all key
on the entered code.

**DHL's terms, implemented.** Every entity of an API entry carries
`"Delivered by Deutsche Post DHL Group"` as its attribution (`device.py::
attribution`). The only copy of a shipment is the coordinator's in-memory
cache; a parcel delivered more than `DHL_UNIFIED_MAX_RETENTION_DAYS` (30) ago
is dropped from it and from every list, whatever the retention option says,
and its code is never fetched again while it stays tracked.

## Project layout

```
custom_components/dhl/
├── __init__.py          source dispatch, setup/unload for all three
├── coordinator.py / parcels.py   compat re-exports onto account/*
├── const.py              shared + account + tracking constants, CAPABILITIES
├── config_flow.py        source menu + account's country router/OIDC flow +
│                         tracking's and api's setup/options steps
├── sensor.py              summary, per-parcel, outgoing and diagnostic sensors
├── button.py              refresh button
├── calendar.py            read-only deliveries calendar
├── device_tracker.py      van tracker per parcel (live_tracking, Germany account only)
├── image.py               envelope photo per announced letter (Germany account only)
├── services.py            dhl.track_parcel / untrack_parcel / update_contents (every source)
├── device.py / device_trigger.py / diagnostics.py
├── account/
│   ├── client.py          transport dispatcher; error types live in const.py
│   ├── coordinator.py     poll loop, by-number merge, in/outgoing split, events
│   ├── parcels.py         per-country dispatch (normalize_parcel, is_outgoing), sort, filters
│   └── countries/
│       ├── de/            transport, ladder mapping, normalize_parcel_de, session (OIDC),
│       │                  letters (Briefankündigung parsing, photo token + decryption)
│       └── pl/             transport, status maps, normalize_parcel_pl, session (Altcha/SMS)
└── tracking/
    ├── __init__.py         shape classification + code routing
    ├── gateway.py           api-gw.dhlparcel.nl client + normalize_parcel_gateway
    ├── express.py           dhle.dhl.com client + normalize_parcel_express
    ├── hamta.py             hamta.dhl.com client + normalize_parcel_hamta
    ├── mojdhl.py            mojdhl.pl public lookup client + normalize_parcel_mojdhl
    ├── iberia.py            clientesparcel.dhl.es client + normalize_parcel_iberia
    ├── ecommerce_uk.py      track.dhlecommerce.co.uk page parser + normalize_parcel_ecommerce_uk
    ├── budget.py            RequestBudget token bucket (Express only)
    ├── coordinator.py       poll loop, keyless round, Express queue/throttle, events
    └── parcels.py           per-backend dispatch, merge_parcels, sort, filters
└── api/
    ├── __init__.py          compat re-export of the account client (the old api.py)
    ├── client.py            DHLUnifiedClient + DHLUnified… errors
    ├── coordinator.py       sequential spaced poll, 429 backoff, retention cap, events
    └── parcels.py           normalize_parcel_unified, pick_shipment
```

`PLATFORMS` is `[Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]` for
every entry; a German account entry loads `PLATFORMS_DE_ACCOUNT`, which adds
`Platform.DEVICE_TRACKER` and `Platform.IMAGE` (`__init__._platforms`). No
other entry has a live position or announced letters, so none other loads
those platforms, and `device_tracker.py`/`image.py` read `DHLCoordinator`
directly.

## Authentication

**Login is a one-time browser hop, then headless.** `config_flow.py` builds a
PKCE authorization URL (via `account/countries/de/session.py`); the user logs in in a
real browser and pastes back the `dhllogin://…?code=…` redirect their browser
could not open. **The stored credential is the refresh token, never a
password**; the authorization code and PKCE verifier are discarded the moment
the exchange finishes.

`session.py` refreshes the ID token before every use — a 5-minute margin,
short relative to the confirmed 1800 s lifetime — and forces **exactly one**
refresh on a 401 from `www.dhl.de`, never a retry loop. A rejected refresh
token raises `DHLDeAuthError`, converted to `DHLAuthError` at the transport
layer and to `ConfigEntryAuthFailed` by the coordinator, so HA starts reauth
instead of retrying forever.

**A rotated refresh token is persisted.** Some OIDC providers issue a new
refresh token on every refresh call; `DHLDeSession` flags this
(`pop_refresh_token_changed`) and the coordinator writes it back to
`entry.data` after every poll — otherwise a restart resumes with a stale token.

### The client id, redirect URI and `claims` are load-bearing for *data*

Logging in with the wrong client id **succeeds** — tokens issued, no error
anywhere — but silently returns an empty account inbox on every poll. That was
confirmed live, repeatedly, until the client id, redirect URI and the `claims`
request parameter (`DHL_DE_LOGIN_CLAIMS`, `post_number` specifically) all
matched a known-working client. That client authenticates at the token endpoint
with an **empty Basic-auth secret**, not PKCE-only.

**Do not change any of these four without a live re-test against a real account
with real parcels.** A change that still logs in without error proves nothing
about whether the inbox comes back populated.

## Transport quirks

**Requests must originate from a German IP.** DHL's tracking endpoint does not
answer a non-German client correctly — a country-level restriction, not
bot-detection tied to being a script. This is a non-issue for real users (a DHL
Paket customer's Home Assistant is already in Germany) but matters for anyone
developing or testing from elsewhere: use a German VPN or VM, or expect every
request to stall until `DHL_DE_REQUEST_TIMEOUT_SECONDS` and fail.

**`dhli` cookie plus plain headers — no `dhlcs`, no desktop-browser spoofing.**
A `dhlcs` cookie (decoded from the ID token's `sub` claim) is not needed. But a
bare aiohttp request with no `User-Agent` and no `Accept` stalls until timeout
rather than failing fast, so `DHL_DE_TRACKING_HEADERS` sends a plain, realistic
set — no desktop-Chrome `User-Agent`, no `Referer`.

**Every DE request carries an explicit 30 s timeout**
(`DHL_DE_REQUEST_TIMEOUT_SECONDS`): discovery, token exchange and the tracking
GET all set it. Observed live 2026-08-23: with no timeout, a stalled first
refresh hung for the full aiohttp default (300 s) with nothing logged — HA
suppresses tracebacks on a config entry's first refresh — and by the time it
gave up, the refresh token had likely already rotated server-side, so the retry
got `invalid_grant` on a dead token. A short timeout turns that into a fast,
retryable failure instead of a silent five-minute hang plus a forced reauth.
`config_flow.py` catches `TimeoutError` alongside `aiohttp.ClientError` for the
same reason: a total-timeout raises the former, not the latter.

## One endpoint, two models

`client.async_get_incoming()` is the **account inbox** (auto-import, archived
elements filtered, with the empties-the-list fallback).
`client.async_get_by_number()` is the **by-number lookup** behind
`dhl.track_parcel`, for a parcel the logged-in account's own inbox does not
carry.

The coordinator merges them: every tracked code not already present in the
inbox is fetched by number and folded into the same active/delivered split,
sort and event-firing path.

**`dhl.track_parcel` targets a config entry, not a hub.** Unlike an
account-less carrier's `track_parcel`, several DHL entries can be loaded at
once, so the call resolves one: `config_entry_id` if given, else the only
entry, else the only *account* entry — the service was account-only until
issue #14, and automations written then pass no `config_entry_id`. On a
tracking or api entry it edits `CONF_PARCELS` (validated and upper-cased the
way the options flow does, `direction` included) and leaves the refresh to
that entry's update listener; on an account it edits `CONF_TRACKED_CODES`
and nudges the coordinator itself, since an account has no listener.

### The account link lives in a claim, and can go missing

`DHL_DE_LOGIN_CLAIMS` is sent at `authorize` only; the token endpoint has no
way to re-request it on a refresh. A refreshed ID token that has lost
`post_number` is still a valid token — it simply no longer resolves to an
account, and the inbox reports no parcels rather than an error.

`DHLDeSession` records every token's claim *names* (never their values: half
of them are PII) and raises `DHLDeAuthError` when the account claim is gone,
which reaches the user as a re-authentication request. The names, the ID
token's own expiry and the last refresh time are in the diagnostics export,
which is what tells an emptied session apart from an empty account.

### A stub and a not-found parcel look identical

The inbox can list an element without its details. `needs_enrichment()` spots
that by the absence of `sendungsdetails.sendungsverlauf` — and `is_not_found()`
reads the *same* absence as "DHL has no data for this parcel". The two
predicates therefore agree on every un-enriched element, so a stub survives
only if its by-number enrichment fetch succeeds.

`async_get_incoming()` counts the enrichment failures instead of letting them
fall into the not-found drop. A poll where enrichment failed for every element
raises `DHLApiError` rather than reporting an empty inbox: the coordinator
turns that into `UpdateFailed` and keeps its last good data, because publishing
zero would remove every parcel from the UI and fire the delivered/gone events
for parcels that are still in transit.

## The status ladder is a progress bar, not a vocabulary

`fortschritt` runs 0–5, bounded by `maximalFortschritt` (defended against being
absent or ≤ 0). Rung 2 ("Im Zustellzentrum") was contested between two
third-party sources — `registered` vs `in_transit`. A third source (Versand-HA,
same mechanism) settled it as `in_transit`:
`REGISTERED` is reserved for before the carrier
has physically scanned the parcel at all.

**`problem` has no known mechanism at all.** `at_pickup_point` is derived, not
laddered: a parcel at `fortschritt` 4 whose `zustellung` carries a
`packageStationType` starting with `PACKAGE_STATION` **and**
`abholcodeAvailable: true` is ready to collect in a Packstation (issue #7 —
both appeared together while it waited and both cleared once it was collected;
`directlyAddressed` stays set afterwards, so it is not a signal). The type is
matched on its prefix because the screen-less smart stations report
`PACKAGE_STATION_SMART`, which an exact match on `PACKAGE_STATION` missed. Unverified: whether either field is already
set while the parcel is still on the vehicle, which would report pickup too
early. **A Filiale or Paketshop has no structured field**, so it is read from
the text: a parcel still on rung 4 whose `status`, `kurzStatus` or newest event
says "zur Abholung bereit" is `at_pickup_point` too. That wording comes from a
third-party integration's fix, not from a parcel of ours. A rung-4 parcel
whose text says it was redirected to a branch ("in die Filiale umgeleitet",
"in Filiale abholbereit") is `in_transit`: it is no longer on the van, and not
yet collectable. Those phrases are unconfirmed on a parcel of ours too. So is
a rung-4 parcel DHL holds for the recipient's chosen day ("Paket lagert und
wird am gewünschten Liefertag zugestellt", issue #55): `in_transit`, a text
seen on a reporter's parcel. The coordinator
still warns when a parcel stays at `out_for_delivery` for longer than
`DHL_OUT_FOR_DELIVERY_STALL_HOURS`, the best available proxy for a pickup
arrival worded differently. That threshold is wall clock, and deliberately
generous: the first version counted polls instead, and at a 15-minute hot
interval every ordinary parcel on the van tripped it (issue #27 — four at
once). The clock starts when the entry first sees the parcel out for
delivery, so a restart gives it the benefit of the doubt.

**A tracked letter runs a two-step ladder.** A Kompaktbrief with DataMatrix
franking (issue #53, a real outgoing letter) carries `briefSendung` and
`eingeschraenkteVerfolgung` true with `maximalFortschritt` 2, and its top rung
reads "geht in die Zustellung". DHL never scans the letter's delivery, and
`istZugestellt` stayed false after it had arrived, so `_LETTER_LADDER` maps
0 → `registered`, 1 → `in_transit`, 2 → `out_for_delivery`, in both
directions. Its top rung is not taken as delivered, so the flag/ladder
disagreement does not warn; `istZugestellt` true would still deliver it.
Because nothing else ever ends it, a letter is presumed `delivered`
`DHL_LETTER_DELIVERED_AFTER_DAYS` (2) days after the start of the Berlin day it
went into delivery — the maintainer's choice, after the reporter's letter
arrived while DHL still showed it on its way. That day comes from the
"am DD.MM.YYYY in die Zustellung" text, else `datumAktuellerStatus`; the real
letter carried neither `datumAktuellerStatus` nor event dates. `delivered_at`
is the start of that day. A letter with no date stays out for delivery. The
stall WARNING skips letters, since this is their normal wait. A letter flag with a 5-step ladder keeps the
parcel mapping. `produktName` ("Kompaktbrief") is the postage product, not
the contents, and stays in `raw`.

`pickup_point` is read from the anchor text of the latest event's status
(`<a …>Packstation 216, …</a>`) — the link text is language-independent, the
sentence around it is not. If it does not parse it stays `None`.

### Contested fields code both branches

Rather than picking one reading, each genuinely contested field implements both
and warns on disagreement:

| Field | Primary | Fallback |
|---|---|---|
| delivered flag | `istZugestellt` when present | derive from the ladder; warn on disagreement |
| `raw_status` | `.status` | log `.kurzStatus` |
| delivery window | the `Von`/`Bis` pair — **confirmed live**, issue #26, as bare dates, and with a time of day on the delivery day (issue #41); an ISO `liveTracking.timeframe` wins over the pair, as on dhl.de (issue #60); a bare-time timeframe only fills a date-only pair and warns once (issue #38); a later `services.wunschtag` replaces it (issue #55) | singular `zustellzeitfenster` / `zustelldatum` |

**Live tracking gives the stop count.** `raw.stops_away` comes from
`liveTracking.countdownTextKey`, the key DHL's website turns into its text:
`CD01` is one stop, `CD02` is `liveTracking.countdown` stops, `CD10` to `CD50`
are "more than N" (`raw.stops_away_is_minimum`). Only while out for delivery.
The keys are read from DHL's website code and texts; `CD02` (issue #66), `CD10`
and `CD20` are seen on real parcels. An unknown key warns once per key.
Seen locked (`authorized: false`) on a by-number lookup and on an account
parcel addressed to someone else at the account's address; the website unlocks
it with the recipient's postal code, a request that needs browser-only bot
cookies. Unlocked on an account parcel addressed to the account holder:
**seen live** — `CD20` then `CD10`, matching the website's "Noch etwas mehr
als 20 Zustellstopps", with `state: ok` and `tourCoords` moving between polls.

**The destination is published as a zone only (issue #56).** With `state: ok`,
`destination_coordinates_de()` reads `liveTracking.destinationCoords` and the
account coordinator turns it into the entity id of the active Home Assistant
zone, `raw.destination_zone`, whatever the `live_tracking` option says. The
coordinates themselves are never kept, published or logged. The zone is
remembered in memory by barcode, because DHL is only known to send the
destination while the parcel is live and the zone is needed after delivery; it
is dropped once a complete poll no longer lists the parcel. The manifest
depends on `zone`, so the zones exist at the first poll.

**The van's position is opt-in (`live_tracking`).** `live_position_de()` reads
`liveTracking.tourCoords` (never `destinationCoords`) for a parcel out for
delivery with `state: ok`; the account coordinator keeps the result in
`coordinator.live` (barcode → position), outside events, logs and
diagnostics, and `device_tracker.py` makes one tracker per barcode.
`normalize_parcel_de` drops both `tourCoords` and `destinationCoords` from the
`raw` it publishes, because `raw` reaches the parcel sensors' attributes and
every parcel event, whatever the option says. A tracker is removed once its
parcel is no longer shown live, but only after a complete poll
(`coordinator.live_complete`): a failed inbox enrichment or tracked-code fetch
leaves a parcel out of `live` without it having left the van. While
`coordinator.live` is not empty the poll interval drops to
`DHL_POLL_LIVE_INTERVAL_MINUTES` (2) plus 0–59 s per install
(`live_poll_interval`): at the 15-minute hot tier the van would only jump, and
the minute-scale stagger would stretch the 2 minutes by up to six. Parcels
on one van are not grouped into one tracker: DHL sends no van id, and whether
equal `tourCoords` reliably mean one van is unconfirmed until a real van with
several parcels has been seen.

**`payload: confirmed`, 1.0.0.** A real account's populated `sendungen` elements
have been observed on the wire, via both the account inbox and the by-number
search. Every mapping decision still carries a one-shot `WARNING` with an
`issues/new?template=unrecognised_status.yml` link, because the free-text status
vocabulary remains open — but the payload itself is no longer a
reconstruction. The delivery-window shape is settled: issue #26 showed the
`Von`/`Bis` pair on a real account, so only the singular keys still warn, one
WARNING per key. The same issue showed *how* it arrives — both ends as bare
dates (`"2026-11-11"`), which is a whole day, not an interval.

## `sender` / `receiver`, and an open risk

Both come from `sendungsinfo.sendungsname`, keyed on `sendungsrichtung` (issue
#2, reported live): `ANKOMMEND` / `EINGEHEND` (incoming — Versand-HA names
`EINGEHEND` alongside `ANKOMMEND`) means the name is the **sender**;
`ABGEHEND` / `AUSGEHEND` means it is the **recipient**. An unrecognised
direction warns once and leaves both `None` rather than guessing.

**The real outgoing value is `ABGEHEND`, confirmed live 2026-09-19** on the
maintainer's own account. `AUSGEHEND` was the value both OSS reconstruction
sources named, and it was wrong — until a real outgoing parcel appeared in a
real inbox, every outgoing element was silently falling through to the
incoming default. Both values are recognised: `AUSGEHEND` has never been seen
on the wire, but nothing proves it never appears, and keeping it costs a set
member.

**Open risk, unconfirmed either way.** Versand-HA's own comment on this mapping
says DHL's *anonymous* by-piececode search returns `ANKOMMEND` for every parcel
regardless of true direction, sender's own shipments included — bad enough that
they ship a manual per-shipment override. Our by-number path
(`async_get_by_number_envelope`) hits the same `piececode`-keyed endpoint but
authenticated with the `dhli` cookie, unlike their anonymous call. Issue #2's
confirmed export came from the **account-inbox** path only, so whether the
authenticated by-number call shares the quirk is still open.

`.zustellung.empfaenger.name` stays a separate, **unused** source: it is
single-source and means "who physically took the parcel"
(Packstation/Filiale/neighbour), not necessarily the addressee. It is not mapped
to `receiver` until a tester export confirms the semantics, and remains present
but redacted in `raw`.

**`sendungsdetails.versender.name` is a fallback for `sender`**, used only
when `sendungsname` gave nothing. The block was reported live on a reporter's
account (issue #26) carrying a single `name`, and `versender` is what DHL
calls the party a parcel was sent by — so unlike `sendungsname` it does not
change meaning with the direction, and it still names the sender on an
outgoing parcel, where `sendungsname` names the recipient. `name` is a
redacted leaf in diagnostics.

**`sendungsdetails.panEmpfaenger.name` is a fallback for `receiver`**, used
only when `sendungsname` gave nothing. The key was reported live on a
reporter's account (issue #18) — as a key, not a value — and an OSS client
reads its `name`/`ort` as the recipient's name and city, on an element that
carried no `sendungsname` at all. So it fills a gap `sendungsname` leaves
rather than competing with it, and it is not tied to who took the parcel the
way `.zustellung.empfaenger.name` is. Still reconstruction-grade: if a real
export ever shows it naming someone other than the addressee, drop the
fallback. `name` and `ort` are both redacted leaves in diagnostics.

## Outgoing parcels come from the same list

DE has **one endpoint**, and `sendungsrichtung` splits it.
`is_outgoing_element()` classifies each raw `sendungen[]` element *before*
normalization, `parcels.is_outgoing()` dispatches per country, and
`account/coordinator.py` partitions `elements` into incoming/outgoing before calling
`normalize_parcel` on each half.

There is **no new canonical parcel key** for direction — the suite's parcel
contract lists none, so the split works on the raw payload rather than the
normalized one.
`coordinator.outgoing` / `.delivered_outgoing` mirror `.data` / `.delivered`,
feeding `DHLOutgoingParcelsSensor` / `DHLOutgoingDeliveredSensor`. There are no
per-parcel outgoing sensors, only the summaries.

**`status` starts as `UNKNOWN` for every outgoing parcel except a tracked
letter** (one-shot
`_warn_outgoing_status_unconfirmed_once`): the ladder was calibrated purely
against incoming reconstruction sources, so applying it to an outgoing
element would be a guess. The one text that lifts it is the sender's
Packstation drop-off ("vom Absender in die Packstation eingeliefert", status
"Einlieferung in Packstation"), in the status or any event: that is the
hand-over to DHL, so the parcel is `in_transit` without the warning (issue
#59, three real returns). A Filiale drop-off text is unseen and not matched.
An outgoing `retoure` (a customer return) does not set `returning`: it keeps
its normal mapping and is `delivered` once it arrives. An outgoing
`ruecksendung`, a parcel coming back to its sender, is `returning` like an
incoming one (issue #30; not yet seen on a real outgoing parcel).

Otherwise an outgoing parcel's status stays `UNKNOWN` until `istZugestellt` (or the
derived ladder) says the journey is over; that flag is folded into the status,
so an outgoing parcel reaches `DELIVERED` only then. A finished `RETURNING`
parcel is delivered without being `DELIVERED`, so
`_fire_outgoing_change_events` detects the terminal hop from
`delivered`, and **must not be "simplified" back to mirroring
`_fire_change_events`**. Outgoing events
(`dhl_outgoing_parcel_status_changed` / `_delivered`) have no `registered` or
`delivery_time_changed` counterpart.

**Confirmed on the wire 2026-09-19.** Shipping this pipeline pre-guarded,
before any source had observed an outgoing element, turned out to be the right
call — a real outgoing parcel appeared on the maintainer's account and the
whole path worked, apart from the direction value itself being wrong. The one
remaining unconfirmed piece is Versand-HA's report that the *anonymous*
by-piececode search returns `ANKOMMEND` unconditionally; our by-number path
uses the same params but is authenticated, so whether it shares the quirk is
still open.

## Letter announcements (Briefankündigung)

A German account can also list the letters Deutsche Post announced: one
envelope photo and a date per letter, no tracking number, no status, no sender.
They are never parcels, so they live beside the parcel lists
(`DHLCoordinator.letters`) and never touch the parcel contract.

- **Fetched after the parcels, at most every 30 minutes
  (`DHL_DE_LETTERS_INTERVAL_MINUTES`), and never fails the poll.**
  `_async_update_letters` catches everything: DEBUG for an account that has
  never shown the service (it must not be warned on every restart), one
  WARNING per run once it has. A failure keeps the last list. The throttle
  keeps the 2-minute live tier from asking for a list that changes daily.
- **Its own request path, not `_async_request`.** The parcel calls just proved
  the token, so a 401 here is this endpoint's answer and never forces an OIDC
  refresh; and its body can hold photo URLs and the grant token, so a non-JSON
  answer logs only status, content type and type name, under its own one-shot
  flag. No redirects are followed, on this call or on the photo host.
- **Shown only with `serviceState.contractState` `ACTIVE`.** `NONEXISTENT` is an
  account without the service (issue #67) and stays silent. Another value warns
  once with the value. `sensor.py` follows the coordinator:
  the letters sensor is added once the service shows up and removed from the
  registry once a fetch says it is off.
- **`currentAdvice` is what is on its way, `oldAdvices` the past days.** Both are
  grouped by `date` (`DD.MM.YYYY`; issues #57 and #65). `currentAdvice` is also
  read flat, and any shape but the grouped one warns once with its keys. A flat
  current letter takes the Berlin day it was first seen, kept while it stays
  current.
- **The photo id is the key.** Each photo URL ends in an id whose SHA-512 gives
  the AES-GCM key (0-32), nonce (32-44) and associated data (44-56). So
  neither the URL nor that id is published: a letter's `id` is the first 16 hex
  characters of its SHA-256, and the URLs stay in the coordinator.
- **The photo host wants a freshly issued grant.** The list carries `grantToken` and
  `accessTokenUrl`; `DHLApiClient.async_get_letter_photo` POSTs
  `{"grant_token": …}` there (the cookie lands in the entry's own jar) before
  the first photo and again after a 401/403, at most once a minute. The grant
  always comes from a list fetched at that moment, never from the last poll:
  with a grant of up to 30 minutes old the redeem kept answering 401 (issue
  #65); how long one lives is unknown. Both requests also carry the `dhli`
  cookie; whether the host needs it is untested. Cookie and grant
  only go to `https://` on `DHL_DE_LETTERS_IMAGE_HOST`; another host warns once
  and gets nothing. A photo can load during a poll, so token refreshes are
  serialised in `DHLDeSession`, and a rotated refresh token is persisted after
  a photo too. Every failure kind warns once, with the redeem answer
  described by status, content type, JSON key names and whether a cookie came
  back (`last_grant_answer`), never a value and never a URL. A filled
  `basicAuth` (seen empty) warns once.
- **Images only for letters on their way.** `image.py` adds one per current
  letter with a photo and removes it once the letter moves to the past days,
  and prunes only after a real fetch (`letters_fetched`). A 404/410 makes the
  image unavailable; a photo is fetched once per entity and cached.
- **`dhl_letter_announced`** fires per current letter id not in the previous
  fetch, silent on the first one, like the parcel events.

## Polling

Unconditional and status-driven — **no user-facing interval**.
`coordinator.compute_poll_interval()` recomputes at the end of every
`_async_update_data()`:

- a quiet window 00:00–06:00 local time, with one wake near each end;
- a **15-minute hot tier** once any active parcel is `out_for_delivery`
  (immediately when `planned_from` is missing, otherwise from 1 h before it);
- a **30-minute mid tier** otherwise;
- a **2-minute live tier** (plus a per-install offset of under a minute) while
  `live_tracking` is on and DHL shows a van (`coordinator.live`), on top of
  whichever tier applies;
- a small per-install stagger so installs don't poll in sync.

Account-based, so it **never fully stops** — the next poll is what detects a new
shipment. The API source reuses the same tiers but does stop once nothing is
in flight (see *API source* above).

### Next expected update diagnostic

The per-config-entry timestamp sensor `next_update` has diagnostic entity
category and estimates the next automatic update as the last successful
retrieval plus the current coordinator interval. The existing `last_update`
entity remains unchanged. An unknown estimate is distinct from a failed
coordinator update (unavailable). `poll_paused` is true only when automatic
polling is disabled or the coordinator has no update interval; the overnight
quiet window is not a pause. The timestamp is an estimate, not the exact
scheduler deadline, and consumers should allow for scheduling delays and
backoff. Do not treat a forecast alone as proof of successful retrieval.

## Diagnostics

**Redact leaves, never containers.** `TO_REDACT` deliberately excludes
`zustellung` / `empfaenger`: those are objects, and `async_redact_data` replaces
a redacted key's whole value, which would collapse
`sendungsdetails.zustellung.empfaenger.name`'s nesting into a string. Redacting
the leaf `name` key reaches the PII without destroying the structure a tester's
export needs.

`CONF_TRACKED_CODES` is redacted by hand — a bare list of strings has no key for
`async_redact_data` to match. `CONF_PARCELS` (the tracking source's list of
`{tracking_code}` dicts) is redacted the same way, by hand, for the same reason.

The tracking source's diagnostics export shares this shape (`incoming`,
`delivered`, `counts`, …) plus a `tracking` block reporting the Express
queue's budget/backoff state (`tracking/coordinator.py`'s
`express_budget_available`/`express_consecutive_failures`/
`express_standing_down`/`express_disabled` properties) — never anything about
the credential itself, which this module never touches.

The API source adds an `api` block instead (delivered-code count, consecutive
429s, the retention cap). Its shipments nest addresses as objects under
`address`, which the Freight Sweden payload uses as a string leaf, so an API
entry redacts with `TO_REDACT_API`: `address` swapped for the leaves inside it
(`postalCode`, `addressLocality`, …), plus names, reference numbers and
per-shipment links. The key is in `entry.data`, which the export never
includes.

## Fields

`weight` is filled only on the API source, from `details.weight` converted to
kg; an unknown unit leaves it `None` with one WARNING. `dimensions` is always
`None`. `pickup_point` is
populated for account/DE pickup arrivals whose event links the location and for DHL Freight Sweden
service-point and locker shipments — never on the gateway or Express.
`history` is populated on every tracking backend.
`url` on the tracking source is the dhl.com tracking page, localised
from Home Assistant's country and language (`tracking/parcels.py::
tracking_page_locale`) — set by the coordinator, not by the backend's
normalizer — except when DHL Paket Germany decides the parcel: dhl.com's
page needs an extra click for a German parcel, so the dhl.de link from
`normalize_parcel_de` stays — and except for DHL eCommerce UK, which
dhl.com does not know, so its own `track.dhlecommerce.co.uk` link stays.
The Express ePOD link stays in `raw`. A code DHL has not answered
for yet (not fetched, or not found) has `raw: {}` — the placeholder the
coordinator normalizes from is never published as if DHL had sent it.
`delivery_window` is populated on both tracking backends. DHL gives a single
moment, which becomes `planned_from`; `planned_to` is then 23:59:59 on that
day in Home Assistant's time zone (`delivery_window.py::end_of_day`) — the
recipient's day, since a moment DHL sends in UTC can fall on another date
there. The DE account source does the same when it only has a single
`zustellzeitfenster`/`zustelldatum`, and for a `Von`/`Bis` pair whose `Bis`
is a bare date, since both ends then land on the day's first instant and the
window collapses to nothing (issue #26). It resolves that day in
**Europe/Berlin**, not in Home Assistant's own zone: the value is a naive
German calendar date, which is the assumption `_parse_de_timestamp` already
makes, and anyone running Home Assistant on another zone was otherwise given
the day before. A `Von`/`Bis` pair that carries real times is kept as is.
A chosen delivery day (`services.wunschtag`) later than the window's day, or
with no window at all, replaces it with that whole Berlin day: DHL leaves the
pair on the original day after the recipient moves the parcel (issue #55).
A delivered parcel has neither — only `delivered_at`. The API
source keeps DHL's `estimatedDeliveryTimeFrame` pair, or makes a single
`estimatedTimeOfDelivery` a point (`planned_from == planned_to`), with the
offset exactly as DHL sends it. `CAPABILITIES_BY_VARIANT` in `const.py` holds
this per source, keyed like `data/carriers.yml` on the docs site; keep it in
sync.
