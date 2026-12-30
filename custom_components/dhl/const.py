"""Constants for the DHL parcel tracker integration."""

from enum import StrEnum

from homeassistant.const import Platform

DOMAIN = "dhl"


class ParcelStatus(StrEnum):
    """Carrier-agnostic parcel status.

    **Do not extend or rename these members.** Every integration in the parcel
    suite publishes exactly this vocabulary on the ``status`` field of each
    normalised parcel, so cross-carrier automations and the aggregator can
    target ``status: out_for_delivery`` regardless of carrier. Listed in
    roughly the order a parcel moves through.
    """

    REGISTERED = "registered"  # Sender announced the parcel; not handed over yet
    IN_TRANSIT = "in_transit"  # In the carrier's network
    OUT_FOR_DELIVERY = "out_for_delivery"  # On a delivery vehicle today
    AT_PICKUP_POINT = "at_pickup_point"  # Ready to collect at a pickup location
    DELIVERED = "delivered"  # Handed over
    RETURNING = "returning"  # Failed delivery, going back to sender
    PROBLEM = "problem"  # Carrier reports an exception/issue
    UNKNOWN = "unknown"  # Raw status we have not mapped yet


PLATFORMS = [Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]
# Germany's account source also gets the live-tracking device trackers and
# the envelope photos of announced letters; no other entry has either.
PLATFORMS_DE_ACCOUNT = [*PLATFORMS, Platform.DEVICE_TRACKER, Platform.IMAGE]

# Every optional key the parcel contract defines. CAPABILITIES below must be a
# subset of this — it exists so a typo in CAPABILITIES fails a test instead of
# silently dropping a carrier off a table on the docs site.
KNOWN_CAPABILITIES = frozenset(
    {
        "weight",
        "dimensions",
        "delivery_window",
        "pickup_point",
        "url",
        "history",
        "contents",
    }
)

# Which optional contract fields each setup source actually populates — feeds
# the comparison table on the docs site. Keys are the backend labels
# data/carriers.yml uses for this repo, in display order.
#
# Account: DHL DE never exposes weight or dimensions (no source names either
# field). ``pickup_point`` is read from the latest event's link text, which a
# Packstation arrival carries; a Filiale arrival may still come back ``None``. The
# delivery window arrives as the ``Von``/``Bis`` pair (confirmed live, issue
# #26); the singular shape stays implemented as a fallback.
#
# Tracking: ``weight`` comes from DHL Iberia, the only keyless backend that
# sends one.
#
# API Tracking: the Unified API names ``details.weight``; dimensions and a pickup point
# stay ``None`` until a real payload shows them.
CAPABILITIES_BY_VARIANT = {
    "Tracking": frozenset(
        {"weight", "delivery_window", "pickup_point", "url", "history"}
    ),
    "Account": frozenset({"delivery_window", "pickup_point", "url", "history"}),
    "API Tracking": frozenset({"weight", "delivery_window", "url", "history"}),
}

# Fields not confirmed yet — the docs site shows them as "awaiting data".
# Move a field into the declaration above once a real parcel shows it.
PENDING_CAPABILITIES_BY_VARIANT = {
    "API Tracking": frozenset({"dimensions", "pickup_point"}),
}
# Legacy consumers import this flat value. New code must select from
# CAPABILITIES_BY_VARIANT using the entry source.
CAPABILITIES = frozenset().union(*CAPABILITIES_BY_VARIANT.values())

# The country a hub talks to (CONF_COUNTRY -> entry.data). Both countries own
# a separate session lifecycle, so each has a country package.
CONF_COUNTRY = "country"
DEFAULT_COUNTRY = "DE"
COUNTRIES: dict[str, dict[str, str]] = {
    "DE": {"name": "Germany"},
    "PL": {"name": "Poland"},
}

# Linked from the setup form and README so users can ask for a country we
# don't cover yet — the suite's standard "how a carrier arrives" channel,
# never a direct issue.
NEW_COUNTRY_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/.github/discussions/new/choose"
)

DHL_NL_REPO_URL = "https://github.com/ha-parcel-integrations/ha-dhl-nl"

DHL_DE_REDIRECT_URL_DOCS_URL = (
    "https://github.com/ha-parcel-integrations/ha-dhl/blob/main/docs/"
    "finding-the-redirect-url.md"
)

# ---------------------------------------------------------------------------
# DHL Germany (Akamai CIAM OIDC + the www.dhl.de account-inbox endpoint)
# ---------------------------------------------------------------------------

# OIDC root ends in `/login` — the bare tenant root is display-only and 404s
# on a discovery fetch. Authorization/token endpoints are read from the
# discovery document at runtime, never hardcoded; the sign-out is best effort
# and not worth a discovery call.
DHL_DE_OIDC_ROOT = "https://login.dhl.de/af5f9bb6-27ad-4af4-9445-008e7a5cddb8/login"
DHL_DE_DISCOVERY_URL = f"{DHL_DE_OIDC_ROOT}/.well-known/openid-configuration"
DHL_DE_REVOKE_URL = f"{DHL_DE_OIDC_ROOT}/token/revoke"

# The current DHL Paket app's public native client authenticates fine but
# gets an empty account-inbox listing back — confirmed live, repeatedly.
# This client id signs in with an empty Basic-auth password rather than
# PKCE-only, and does return real inbox data.
DHL_DE_CLIENT_ID = "83471082-5c13-4fce-8dcb-19d2a3fca413"
DHL_DE_REDIRECT_URI = "dhllogin://de.deutschepost.dhl/login"
DHL_DE_SCOPE = "openid offline_access"

# The claim that links a token to its DHL account. A refreshed ID token that
# has lost it still authenticates, but the inbox answers HTTP 200 with an
# empty list — indistinguishable from an account with no parcels.
DHL_DE_ACCOUNT_CLAIM = "post_number"

# Without requesting these ID-token claims, the account-inbox endpoint
# returns an empty shipment list even though login succeeds — the account
# link needs post_number specifically.
DHL_DE_LOGIN_CLAIMS = (
    '{"id_token":{"email":null,"post_number":null,"twofa":null,'
    '"service_mask":null,"deactivate_account":null,"last_login":null,'
    '"customer_type":null,"display_name":null,'
    '"data_confirmation_required":null}}'
)

# The token endpoint rejects a request with aiohttp's default headers
# (HTTP 400) — it wants a native-app-shaped request, not a browser one.
DHL_DE_TOKEN_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "content-type": "application/x-www-form-urlencoded",
    "origin": "https://login.dhl.de",
    "user-agent": "DHLPaket_PROD/1367 CFNetwork/1240.0.4 Darwin/20.6.0",
    "accept-language": "de-de",
}

# Refresh a cached ID/access token this long before it actually expires.
# Confirmed live lifetime is 1800s (30 min) — short relative to the default
# 30 min poll interval, so a margin measured in minutes (not the "hours"
# margin a longer-lived token could afford) still means most polls refresh
# rather than reuse a token that is about to expire mid-request.
DHL_DE_TOKEN_REFRESH_MARGIN_SECONDS = 300

# aiohttp's own default (300s total) is too long to sit silently on a stalled
# connection to DHL's identity provider: observed live 2026-08-23, a stalled
# first-refresh hung the full 300s with nothing logged (HA suppresses
# tracebacks on a config entry's first refresh), and by the time it gave up
# the refresh token had likely already been rotated server-side, burning it
# before this integration ever saw the new one. A short timeout turns that
# into a fast, retryable failure instead.
DHL_DE_REQUEST_TIMEOUT_SECONDS = 30

# One JSON endpoint serves both models: `piececode` omitted is the account
# inbox, `piececode=<code>&cid=app` is the by-number lookup the `track_parcel`
# service drives. `noRedirect=true` is required — without
# it the endpoint has been observed to answer 303.
DHL_DE_TRACKING_URL = "https://www.dhl.de/int-verfolgen/data/search"
DHL_DE_PUBLIC_TRACKING_URL = (
    "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html"
)

# Auth carrier for the tracking endpoint: the OIDC id_token as a `dhli`
# cookie, never an Authorization header (app-auth.md). Never send this token
# to any other host than www.dhl.de and DHL_DE_LETTERS_IMAGE_HOST.
DHL_DE_COOKIE_NAME = "dhli"

# Deutsche Post's letter announcement (Briefankündigung) on a German account:
# the list is behind the same dhli cookie, the envelope photos live on their
# own host, behind that cookie too, and are encrypted. Never send the dhli
# cookie or a grant token to any other host than these.
DHL_DE_LETTERS_URL = "https://www.dhl.de/int-aviseanzeigen/advices"
DHL_DE_LETTERS_IMAGE_HOST = "briefankuendigung.enplify.dhl.de"
DHL_DE_LETTERS_ACTIVE = "ACTIVE"
# The account never signed up for the service.
DHL_DE_LETTERS_NOT_SIGNED_UP = "NONEXISTENT"
# The list changes about once a day; no need to ask on every 2-minute live poll.
DHL_DE_LETTERS_INTERVAL_MINUTES = 30

# A bare aiohttp request (no User-Agent, no Accept) to the tracking endpoint
# stalls until timeout rather than getting a fast response — send a plain,
# realistic header set.
# suite: allow browser user-agent (the tracking endpoint stalls without a realistic UA, per the note above)
DHL_DE_TRACKING_HEADERS = {
    "accept": "application/json",
    "content-type": "application/json",
    "user-agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 14_8 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    ),
    "accept-language": "de-de",
}

# `sendungsinfo.sendungsliste` value that excludes an element from the inbox
# unless it would empty the list — the only value any
# source names.
DHL_DE_ARCHIVED_MARKER = "ARCHIVIERT"


class DHLApiError(Exception):
    """Raised when a DHL API call fails for a non-auth reason."""

    def __init__(self, detail: str) -> None:
        """Store the detail that triggered the error."""
        super().__init__(f"DHL API request failed: {detail}")
        self.detail = detail


class DHLAuthError(DHLApiError):
    """Raised when DHL rejects the session (refresh token or client).

    Distinct from :class:`DHLApiError` on purpose: only this one may trigger
    Home Assistant's reauth flow.
    """


class DHLExpressThrottledError(DHLApiError):
    """Raised when the Express backend's abuse heuristic has tripped.

    Never HA's reauth flow — nothing about a credential is wrong, the backend
    just needs to rest. See ``tracking/coordinator.py``'s stand-down.
    """


class DHLExpressCredentialError(DHLApiError):
    """Raised on a 401/403 from the Express backend.

    Deliberately **not** :class:`DHLAuthError`: there is no user credential to
    reauthenticate with, so this must never reach Home Assistant's reauth flow.
    The coordinator aborts Express polling for the entry and logs one WARNING
    instead.
    """


# Entry-data keys. The stored credential is a refresh token, never a
# password — config_flow.py exchanges the pasted redirect URL for it once and
# discards the authorization code and the PKCE verifier immediately after.
CONF_REFRESH_TOKEN = "refresh_token"
# The `sub` claim of the first ID token, read once at config-flow time purely
# to key `unique_id` — never re-decoded afterwards, never displayed.
CONF_ACCOUNT_SUBJECT = "account_subject"

# Poland stores a durable, rotating cookie jar and an installation-neutral
# device id.  The JWT returned by Mój DHL is deliberately not stored: it is
# short lived and is recreated from the cookie pair before every poll.
CONF_DHL_PL_COOKIES = "pl_cookies"
CONF_DHL_PL_DEVICE_ID = "pl_device_id"
CONF_DHL_PL_PHONE = "pl_phone"
DHL_PL_BASE_URL = "https://mojdhl.pl/api/dhl/public"
DHL_PL_REQUEST_TIMEOUT_SECONDS = 30
DHL_PL_HEADERS = {"accept": "application/json", "accept-language": "pl-PL"}

# Manually-tracked piece codes (the `track_parcel` service / by-number mode),
# stored in entry.options as a plain list of strings — separate from the
# account inbox, which needs no user input. A code already present in the
# inbox is simply not re-fetched by number (see coordinator.py).
CONF_TRACKED_CODES = "tracked_codes"

# DHL DE parcel numbers are commonly 12-20 digits, but `JVGL…`-style
# alphanumerics also resolve. Do not tighten to
# digits-only.
TRACKING_CODE_REGEX = r"^[A-Za-z0-9]{8,25}$"
CONF_TRACKING_CODE = "tracking_code"
# The user-set parcel contents, and the optional entry an update is limited to.
CONF_CONTENTS = "contents"
CONF_CONFIG_ENTRY_ID = "config_entry_id"

# Delivered-parcels retention: keep delivered parcels visible for the last N
# days, or keep only the N most recent — identical across the suite.
CONF_DELIVERED_FILTER_TYPE = "delivered_filter_type"
CONF_DELIVERED_FILTER_AMOUNT = "delivered_filter_amount"
DEFAULT_DELIVERED_FILTER_TYPE = "days"
DEFAULT_DELIVERED_FILTER_AMOUNT = 7

# Dynamic, status-driven polling — no user-facing interval option. Quiet
# overnight, a mid cadence during the day, and a hot cadence once a parcel is
# actually out for delivery. See coordinator.py's tiering function.
DHL_POLL_HOT_INTERVAL_MINUTES = 15
DHL_POLL_MID_INTERVAL_MINUTES = 30
DHL_POLL_QUIET_START_HOUR = 0
DHL_POLL_QUIET_END_HOUR = 6
DHL_POLL_HOT_LEAD_HOURS = 1
# Stable per-install offset (0..N-1 minutes) so installs don't all poll on
# the same second.
DHL_POLL_STAGGER_MINUTES = 7

# How long a parcel must sit at OUT_FOR_DELIVERY before the account
# coordinator warns about it. Wall clock, not poll count: at the hot interval
# every parcel on the van spans several polls (issue #27), while a Filiale
# arrival — the case the ladder cannot express — sits there for days.
DHL_OUT_FOR_DELIVERY_STALL_HOURS = 48

# DHL never scans a tracked letter's delivery (issue #53); this many days after
# the day it went into delivery it is taken as delivered.
DHL_LETTER_DELIVERED_AFTER_DAYS = 2

# Per-parcel status history is opt-in and off by default, identical across the
# suite.
CONF_INCLUDE_HISTORY = "include_history"
DEFAULT_INCLUDE_HISTORY = False

# Following the van on the map is opt-in and off by default: the position
# places the van near the recipient's address. Germany's account source only —
# the only DHL answer seen carrying a live position.
CONF_LIVE_TRACKING = "live_tracking"
DEFAULT_LIVE_TRACKING = False
# While a followed parcel has a live position, the account polls this often
# instead of the hot interval, or the van would jump only every 15 minutes.
DHL_POLL_LIVE_INTERVAL_MINUTES = 2
# Per-install offset on the live interval, in seconds (0..N-1): spreads the
# live polls without stretching a 2-minute interval by whole minutes.
DHL_POLL_LIVE_STAGGER_SECONDS = 60

# Cap each parcel's history to the most recent N events so the attribute stays
# well under HA's ~16 KB state-attribute limit.
HISTORY_MAX_EVENTS = 20

# Where users report a status/shape we do not map yet. Every one-shot WARNING
# in account/countries/de/__init__.py and account/countries/de/session.py
# links here.
NEW_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-dhl/issues/new"
    "?template=unrecognised_status.yml"
)

# ---------------------------------------------------------------------------
# Setup source — account (DE/PL browser-paste OIDC / phone+SMS) vs tracking
# (keyless gateway + Express app backend, code-based). An entry with no
# CONF_SOURCE predates this split and is an account entry — never migrated,
# just defaulted, everywhere this key is read.
# ---------------------------------------------------------------------------
CONF_SOURCE = "source"
SOURCE_ACCOUNT = "account"
SOURCE_TRACKING = "tracking"
# The user's own developer.dhl.com key against DHL's official Unified
# Shipment Tracking API — never mixed with the other two sources.
SOURCE_API = "api"

# Tracking-mode tracked parcels, stored in entry.options as a list of
# ``{tracking_code, direction}`` dicts, edited by the
# options flow and `track_parcel` alike — distinct from CONF_TRACKED_CODES,
# the account source's by-number list, which only ever holds DE-shaped codes.
CONF_PARCELS = "parcels"

# Neither tracking backend says whether the user sent or receives a parcel,
# so the user declares it per code. Entries stored before this option existed
# carry no direction and default to incoming — no options migration.
CONF_DIRECTION = "direction"
DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"
DEFAULT_DIRECTION = DIRECTION_INCOMING

# ---------------------------------------------------------------------------
# Tracking source, half 1: the keyless api-gw.dhlparcel.nl gateway.
# ---------------------------------------------------------------------------

DHL_GATEWAY_URL = "https://api-gw.dhlparcel.nl/track-trace"

# dhl.com's tracking page, localised as ``{country}-{language}``. English
# exists for every country site; a local language only where listed, so an
# unlisted combination never lands on a page that does not exist.
DHL_TRACKING_PAGE_URL = (
    "https://www.dhl.com/{locale}/home/tracking.html?tracking-id={code}"
)
DHL_TRACKING_PAGE_DEFAULT_LOCALE = "global-en"
DHL_TRACKING_PAGE_LANGUAGES = {
    "at": {"de"},
    "be": {"nl", "fr"},
    "ch": {"de", "fr", "it"},
    "cz": {"cs"},
    "de": {"de"},
    "dk": {"da"},
    "es": {"es"},
    "fi": {"fi"},
    "fr": {"fr"},
    "it": {"it"},
    "nl": {"nl"},
    "pl": {"pl"},
    "pt": {"pt"},
    "se": {"sv"},
    "sk": {"sk"},
}
DHL_GATEWAY_HEADERS = {"accept": "*/*"}
DHL_GATEWAY_REQUEST_TIMEOUT_SECONDS = 30

# Barcode shape families the gateway is confirmed to resolve — anything
# outside these three is an "unknown" shape (still tried, per the plan's
# narrow fallback rule below), never a bare 10-digit Express AWB, which the
# gateway has been observed to answer with a clean 404 for every time.
#
# The JJD digit-count range is corrected from the build plan's own
# `JJD[0-9]{21,24}`: the two real codes it was sized from are 21 and 27
# characters *including* the `JJD` prefix (18 and 24 digits), not 22 and 27 —
# the plan's regex would have rejected its own shorter example.
DHL_GATEWAY_BARCODE_PATTERNS = (
    r"^3S[A-Z]{3}[0-9]{10}$",
    r"^JJD[0-9]{18,24}$",
    r"^(CR|LX)[0-9]{9}[A-Z]{2}$",
)

# ---------------------------------------------------------------------------
# Tracking source, half 2: the DHL Express app backend (dhle.dhl.com).
# ---------------------------------------------------------------------------

# Bare 10-digit Express AWBs never resolve on the gateway and are the only
# shape this backend is routed for by classification alone.
DHL_EXPRESS_AWB_PATTERN = r"^[0-9]{10}$"

DHL_EXPRESS_URL = "https://dhle.dhl.com/access/access/com.dhl.exp.dhlmobile"
DHL_EXPRESS_APP_VERSION = "6.1.0"
DHL_EXPRESS_REQUEST_TIMEOUT_SECONDS = 30

# The abuse-heuristic error code the app's own client branches on. Matched
# against the response *body*, never the HTTP status alone — it has been
# observed on both a 503 and, per the client's own error-handling code, could
# in principle surface on other statuses if the server's behaviour drifts.
DHL_EXPRESS_THROTTLE_CODE = "DRG10012"

# Sized from this repo's own 2026-09-28 cooldown measurements (10.5-34 min
# across three timed trials). See tracking/express.py's RequestBudget use.
DHL_EXPRESS_REQUEST_BUDGET_CAPACITY = 1
DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS = 2400  # 40 min
DHL_EXPRESS_MIN_CYCLE_GAP_SECONDS = 2400
DHL_EXPRESS_STAGGER_MINUTES = 7
DHL_EXPRESS_JITTER_FRACTION = 0.15

# How many tracked Express-shaped codes before the soft-limit WARNING fires
# — past this, each code only
# refreshes roughly every N * REQUEST_BUDGET_REFILL_SECONDS.
DHL_EXPRESS_TRACKED_CODE_SOFT_LIMIT = 3

# ---------------------------------------------------------------------------
# Tracking source, fallback: DHL Freight Sweden's public Mitt DHL backend.
# ---------------------------------------------------------------------------

# Freight Sweden numbers share the 10-character shape of Express AWBs, so a
# code Express cannot answer is tried here; once found, it stays here.
DHL_HAMTA_URL = "https://hamta.dhl.com/api/v1/shipment"
DHL_HAMTA_CODE_LENGTH = 10
DHL_HAMTA_REQUEST_TIMEOUT_SECONDS = 30

# ---------------------------------------------------------------------------
# Tracking source, fallback: Mój DHL's public by-number lookup (mojdhl.pl).
# ---------------------------------------------------------------------------

# Answers for more than Poland (a PL→CZ parcel, a JJD barcode). Its validator
# rejects anything shorter, and one rejected number fails the whole batch.
DHL_MOJDHL_MIN_CODE_LENGTH = 11

# ---------------------------------------------------------------------------
# Tracking source, fallback: DHL eCommerce Iberia's public tracking (ES/PT).
# ---------------------------------------------------------------------------

# One GET per code, so a poll's codes go out in parallel, a few at a time.
DHL_IBERIA_URL = "https://clientesparcel.dhl.es/LiveTracking.GTW/api/shipment-detail"
DHL_IBERIA_HEADERS = {"accept": "application/json", "accept-language": "en-US"}
DHL_IBERIA_REQUEST_TIMEOUT_SECONDS = 30
DHL_IBERIA_MAX_PARALLEL_REQUESTS = 4

# ---------------------------------------------------------------------------
# Tracking source, keyless: DHL eCommerce UK's public tracking page
# (track.dhlecommerce.co.uk, formerly DHL Parcel UK / UK Mail).
# ---------------------------------------------------------------------------

# A server-rendered page, one GET per code, no postcode needed for a plain
# shipment number. The same page is the parcel's ``url``.
DHL_ECOMMERCE_UK_URL = "https://track.dhlecommerce.co.uk/"
DHL_ECOMMERCE_UK_PAGE_URL = "https://track.dhlecommerce.co.uk/?con={code}"
DHL_ECOMMERCE_UK_HEADERS = {"accept": "text/html", "accept-language": "en-GB"}
DHL_ECOMMERCE_UK_REQUEST_TIMEOUT_SECONDS = 30
DHL_ECOMMERCE_UK_MAX_PARALLEL_REQUESTS = 2
# Every UK domestic shipment number seen so far is 14 digits. The page
# answers any input, so the shape keeps other carriers' codes off it.
DHL_ECOMMERCE_UK_CODE_LENGTH = 14

# ---------------------------------------------------------------------------
# Tracking source, keyless: DHL Paket Germany's by-number lookup (dhl.de).
# ---------------------------------------------------------------------------

# The account source's endpoint and headers, without the dhli cookie. It only
# answers a German IP; elsewhere the request fails, so the timeout is short:
# no token is at stake, and the keyless round waits for its slowest backend.
DHL_PAKET_REQUEST_TIMEOUT_SECONDS = 15
DHL_PAKET_MAX_PARALLEL_REQUESTS = 2
# Every DHL Paket piece code is at least this long (12-digit Paketnummer).
DHL_PAKET_MIN_CODE_LENGTH = 12

# Per-entry Store for the tracking source. Without it every restart starts the
# Express budget full and forgets a running stand-down, so a reboot during a
# cooldown polls straight back into it, and Express parcels fall back to
# placeholders until the queue reaches them again.
TRACKING_STORAGE_VERSION = 1
TRACKING_STORAGE_KEY = f"{DOMAIN}.tracking_cache"

# ---------------------------------------------------------------------------
# API source: DHL's official Shipment Tracking - Unified API, on the user's own
# developer.dhl.com key.
# ---------------------------------------------------------------------------

DHL_UNIFIED_URL = "https://api-eu.dhl.com/track/shipments"
DHL_UNIFIED_REQUEST_TIMEOUT_SECONDS = 30

# DHL allows at most one call per 5 s per key, across every code the entry
# tracks — so requests are sequential and spaced, never gathered.
DHL_UNIFIED_MIN_REQUEST_GAP_SECONDS = 5

# Request English always, so the fine status texts stay stable keys.
DHL_UNIFIED_LANGUAGE = "en"

# Spent once by the config flow to prove a key: a 404 for it means the key was
# accepted.
DHL_UNIFIED_VALIDATION_CODE = "0000000000"

# 429 backoff when DHL sends no Retry-After: base * 2**consecutive, capped.
DHL_UNIFIED_BACKOFF_BASE_SECONDS = 60
DHL_UNIFIED_BACKOFF_CAP_SECONDS = 3600

# DHL's API terms: data shown from this API carries this attribution, and a
# delivered shipment's data is deleted 30 days after delivery.
DHL_UNIFIED_ATTRIBUTION = "Delivered by Deutsche Post DHL Group"
DHL_UNIFIED_MAX_RETENTION_DAYS = 30
