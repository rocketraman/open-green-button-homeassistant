"""Constants for the Open Green Button integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "greenbutton"

# Service that purges an entry's imported statistics and re-downloads + recomputes them from
# a full history re-fetch — the supported way to pick up a calculation-logic change (e.g. a
# cost fix) without removing the entry and redoing the OAuth authorization.
SERVICE_REBUILD_STATISTICS = "rebuild_statistics"
# Optional service field: which config entry to rebuild (via HA's config_entry selector).
# Omitted → rebuild every loaded Open Green Button entry.
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

# How far back to overlap the window when re-fetching. Generous to absorb clock skew between
# us and the utility, and to forgive late-arriving corrections. The statistics writer is
# idempotent on (statistic_id, hour) so duplicates are harmless.
LAST_FETCHED_OVERLAP = timedelta(days=1)

# Entry data: when each recent successful fetch ran and how many readings it carried, oldest
# first, as `[{"at": <ISO instant>, "reading_count": <int>}, ...]`. Written for the diagnostics
# download only (it rides along in the entry-data dump) — nothing reads it back to make a
# decision. It answers what the rest of a diagnostics file can't: the last response's feed
# `updated` stamp is the custodian's, and an empty poll is otherwise indistinguishable from no
# poll, so a run of zero-reading entries is the proof that we keep asking and the utility has
# nothing new (issues/76). Persisted rather than held in memory because diagnostics are usually
# downloaded right after an upgrade — i.e. right after the restart that would have emptied it.
CONF_RECENT_POLLS = "recent_polls"
# How much of that history to keep: long enough to show several consecutive daily polls, capped so
# a fast-polling or fast-retrying entry can't grow the entry without bound.
POLL_HISTORY_RETENTION = timedelta(days=5)
POLL_HISTORY_MAX_ENTRIES = 50

# Fallback for how far back to look on the first fetch (no recorded `last_fetched_at`). The
# authoritative, per-utility window comes from the server in the claim response and is stored
# as `CONF_INITIAL_HISTORY_SECONDS`; this constant is used ONLY when that value is absent —
# e.g. entries created before the server exposed it, or a self-hosted server that doesn't. It
# is deliberately NOT the source of truth (see the server's per-utility `initialHistory`), so
# the backfill window isn't configured in two places.
INITIAL_FETCH_LOOKBACK = timedelta(days=2 * 365)

# NOTE: there is deliberately no forward buffer on `published_max`. A one-day lookahead used to be
# added here to absorb clock skew against the utility, and it was doing nothing but harm: the proxy
# clamps a future `published-max` down to its own `now` before the request leaves (savagedata
# rejects a future bound outright with a bare 400), so the margin never reached any custodian, and
# it silently defeated the deferred-fetch window freeze by rewriting the "frozen" bound on every
# retry. Nor was the margin load-bearing — `published-min` is anchored to the data frontier (see
# CONF_USAGE_POINT_CURSORS), so a reading excluded at the tail of one window is still inside the
# next one. A tail miss costs one poll of latency, never data.

# The default cadence at which the DataUpdateCoordinator polls the proxy for new usage data.
# The authoritative, per-utility value comes from the server in the claim response and is stored
# as `CONF_POLL_INTERVAL_SECONDS`; this constant is used ONLY when that value is absent (entries
# created before the server exposed it, or a self-hosted server that doesn't). Utilities publish
# on a multi-hour-to-multi-day lag, so a daily poll captures everything without over-polling.
DEFAULT_SCAN_INTERVAL = timedelta(days=1)

# A utility whose permitted cadence is exactly this may be anchored to a local wall-clock time
# instead of drifting with whenever HA last started. Named separately from DEFAULT_SCAN_INTERVAL
# because the two mean different things — this one is "a cadence a clock time can express".
DAILY_CADENCE = timedelta(days=1)

# Optional per-entry polling options (options flow, not entry.data — the user owns these, the
# server owns the cadence). Disabled by default so existing entries keep polling on an interval
# measured from setup. Shorter or multi-day utility cadences ignore the option entirely: it only
# changes *when* an already-daily poll runs, never how often any poll runs.
CONF_DAILY_POLL_TIME_ENABLED = "daily_poll_time_enabled"
CONF_DAILY_POLL_TIME = "daily_poll_time"
DEFAULT_DAILY_POLL_TIME = "06:00:00"

# The hosted proxy server. May be overridden per-config-entry for self-hosters via the
# server_base_url in entry.data.
DEFAULT_SERVER_BASE_URL = "https://api.opengreenbutton.org"

# GitHub issue tracking "background data loads": utilities that answer a data request
# asynchronously (ESPI async batch — HTTP 202 "data is being collected, available later") rather
# than returning the feed. Rendered as the repair issue's "Learn more" link.
#
# Deliberately the general tracking issue rather than any one user's report, since this is what
# every affected user is pointed at. It should carry the current state of the investigation —
# notably that a 202 is a custodian's normal mode and not a dataset-size threshold, which is what
# the Alectra case (issues/10) established.
BACKGROUND_LOAD_ISSUE_URL = (
    "https://github.com/rocketraman/open-green-button-homeassistant/issues/1"
)

# Stripe-style API version this client was built against. Sent as OpenGB-Api-Version on every
# request. When the server bumps its API, this constant moves with the integration version.
API_VERSION = "2026-05-22"

# Config entry data keys.
CONF_UTILITY_ID = "utility_id"
CONF_UTILITY_NAME = "utility_name"
CONF_SERVER_BASE_URL = "server_base_url"
CONF_CLAIM_CODE = "claim_code"  # noqa: S105 — config key, not a secret
CONF_PROXY_TOKEN = "proxy_token"  # noqa: S105
CONF_ENCRYPTED_REFRESH_BLOB = "encrypted_refresh_blob"  # noqa: S105
CONF_SUBSCRIPTION_URI = "subscription_uri"
CONF_SCOPE = "scope"
CONF_API_VERSION = "api_version"
CONF_LAST_IMPORTED = "last_imported"

# Per-utility parsing quirks the server sends on every /proxy/usage response (`OpenGB-Quirks`,
# comma-separated). They live server-side so a quirk can be switched off the day a utility fixes
# its feed, without waiting on users to update this integration.
# A positive powerOfTenMultiplier is read as negative — on ReadingTypes (usage) or on UsageSummary
# cost lines (cost). See [espi._power_of_ten].
QUIRK_INVERT_USAGE_IF_POSITIVE_MULTIPLIER = "invertUsageIfPositiveMultiplier"
QUIRK_INVERT_COST_IF_POSITIVE_MULTIPLIER = "invertCostIfPositiveMultiplier"
# IntervalReading <cost> is read in 1/1,000 of the currency unit, not 1/100,000 (Alectra, #33).
QUIRK_INTERVAL_COST_IN_THOUSANDTHS = "intervalCostInThousandths"
# Usage comes from the meter-read lines on each UsageSummary rather than from billing-period-long
# IntervalReadings (Enbridge Gas). See [meter_reads].
QUIRK_ENBRIDGE_METER_READS = "enbridgeMeterReads"
# One meter's consumption is published as two series of different interval length, 15-minute and
# hourly, so each hour takes one length instead of their sum (LG&E, #47). See
# [statistics._one_interval_length].
QUIRK_DUPLICATE_INTERVAL_LENGTHS = "duplicateIntervalLengths"

# The quirk set (sorted list) the entry's stored statistics were computed under. A poll that
# arrives with a different set means those rows were scaled by rules that no longer apply, so the
# coordinator rebuilds them — see [coordinator.GreenButtonCoordinator._async_migrate_import].
# Absent ⇒ no quirks.
CONF_APPLIED_QUIRKS = "applied_quirks"

# Per-utility initial-backfill window, in seconds, as supplied by the server in the claim
# response (`initialHistorySeconds`). The coordinator uses this to compute `published-min` on
# the first fetch. Absent on entries created before the server exposed it → coordinator falls
# back to INITIAL_FETCH_LOOKBACK. (Re-authorizing an existing entry refreshes this value.)
CONF_INITIAL_HISTORY_SECONDS = "initial_history_seconds"

# Per-utility poll cadence, in seconds, from the claim response (`pollIntervalSeconds`). Drives
# the coordinator's update_interval. Absent on entries created before the server exposed it →
# coordinator falls back to DEFAULT_SCAN_INTERVAL. (Re-auth refreshes it.)
CONF_POLL_INTERVAL_SECONDS = "poll_interval_seconds"

# UTC ISO 8601 timestamp of the newest reading we've imported (the "usage frontier"). The
# coordinator scopes each poll to `published-min = this − overlap`, so every refresh asks the
# utility only for what's been published since last time. Absent on a new entry ⇒ first refresh
# fetches the full initial-history window. `published-min` filters by *publication* date, so a
# bill published late (a monthly UsageSummary, weeks after its period) is caught by an ordinary
# poll when it appears; the cost importer distributes it over the period's already-recorded usage,
# so no separate cost cursor is needed.
CONF_LAST_FETCHED_AT = "last_fetched_at"

# Per-meter incremental cursors: ``{usage_point_id: UTC ISO 8601 newest reading start}``.
#
# One UsagePoint is one physical meter, and a subscription can carry several — commonly a
# different commodity each (electricity daily, gas or water often monthly or bi-monthly, on
# separate meter-reading routes). Nothing in ESPI makes them publish on a shared schedule, so a
# single frontier for the whole entry is driven by whichever meter runs furthest ahead and says
# nothing about where the others actually are.
#
# The poll window is scoped to the OLDEST of these (see [GreenButtonCoordinator._published_min]):
# the window has to reach back far enough for the most-behind meter, or a fast meter would drag
# `published-min` past a slow one's not-yet-collected data.
#
# CONF_LAST_FETCHED_AT is still maintained alongside this as the entry-wide frontier — it answers
# "has this entry ever imported a reading?" and drives the startup poll-due check, neither of which
# is a per-meter question. An entry written before this key existed has no map; the fallback in
# [_published_min] reads the scalar until the next successful fetch seeds the map, so no migration
# step is needed.
CONF_USAGE_POINT_CURSORS = "usage_point_cursors"

# Flow directions each meter has published per-interval data in: ``{usage_point_id: [flow]}``.
#
# Milton Hydro publishes an hourly DELTA_DATA series and a daily BULK_QUANTITY register for the
# same meter, and the register is only recognizable as one by that sibling (see
# [statistics.is_interval_consumption_series]). An incremental poll can carry the register alone —
# around a meter-read rollover the hourly series is briefly absent — and judged on that poll
# alone, each meter-lifetime total imports as one day's consumption. Remembering that the meter
# HAS published interval data in that flow is what keeps the register excluded on such a poll,
# whatever its reading count or values. Only ever grows; a meter that has never shown a sibling
# (Consumers Energy's billing-only feed) is never in it, so its lone series still imports.
CONF_INTERVAL_FLOWS = "interval_flows"

# Meters that have ever published a reading of a day or shorter: ``[usage_point_id]``.
#
# Usage spread from a bill's meter reads may restate hours already stored — that is how an
# estimate is replaced once an actual read brackets it (see [meter_reads]) — but never hours a
# finer reading measured. The stored rows don't say where they came from, and an incremental poll
# only carries its own window, so whether a meter has ever had fine readings is remembered here.
# Only ever grows.
CONF_FINE_READING_USAGE_POINTS = "fine_reading_usage_points"

# Per-meter UTC ISO 8601 date of the newest *actual* meter read on its bills:
# ``{usage_point_id: iso}``. Usage after it is provisional — spread from an estimate, or from a
# billing-period reading no bill covers yet — and is restated when the next actual read arrives,
# which needs the bill carrying this read in the same response. So the poll window reaches back
# to it; see [GreenButtonCoordinator._published_min]. Only moves forward.
CONF_METER_READ_ANCHORS = "meter_read_anchors"

# Where a bill's meter reads and the utility's IntervalReadings disagree, for diagnostics:
# ``{usage_point_id: {"agreeing": int, "rows": [row, ...]}}``. A dropped reading's disagreement
# is seen in the poll that carries both, and a restatement only in the poll that brings the
# bill, so neither survives in a single response — they are kept here, newest
# MISMATCH_HISTORY_MAX_ROWS per meter. A rebuild starts the list over.
CONF_BILL_READING_MISMATCHES = "bill_reading_mismatches"
MISMATCH_HISTORY_MAX_ROWS = 50

# Meters the user has told us are one and the same: ``{usage_point_id: the id it replaced}``.
#
# Statistic ids are built from the UsagePoint id, and a utility can re-issue that id for a meter
# that hasn't changed — Burlington Hydro did, mid-September 2026. Nothing fails when it happens:
# the fetch succeeds and every reading is imported, but into a brand-new statistic starting from
# zero, while the one the Energy dashboard is configured with simply stops. To the user that is
# "my data stopped updating".
#
# An alias makes the new id write to the statistics of the one it replaced (see
# [statistics.statistic_usage_point_id]). It is only ever written by the user's answer to the
# repair issue [coordinator.GreenButtonCoordinator._async_check_replaced_usage_points] raises —
# never inferred — because the same feed shape is also what a genuine second meter looks like.
# Aliases chain (a meter re-issued twice resolves through both), and the replaced id's cursor is
# retired on the next successful poll so it stops pinning the window.
CONF_USAGE_POINT_ALIASES = "usage_point_aliases"

# The other answer to that repair issue: ``{usage_point_id: [usage_point_ids it did NOT replace]}``.
# Recorded so a pair the user chose to keep apart is never asked about again.
CONF_USAGE_POINT_SEPARATE = "usage_point_separate"

# How far behind a silent meter's last reading we look for rows of the meter that may have
# replaced it. A replacement has none there — its history starts where the old one stopped — while
# a second meter that has been reporting alongside all along does. Bounded so the check reads a
# couple of months of hourly rows at most, not a meter's whole history, on every poll.
USAGE_POINT_REPLACED_LOOKBACK = timedelta(days=60)

# The exact `published-min`/`published-max` (UTC ISO 8601) of a fetch the utility answered with
# HTTP 202 — "I'm preparing that dataset out of band". Set when a poll hits 202, replayed verbatim
# by every retry, cleared on the first success.
#
# Load-bearing, not bookkeeping. A custodian doing ESPI asynchronous batch delivery prepares the
# dataset under the URL it was ASKED for, so it can only hand that dataset back to a request that
# asks the same way. Recomputing the window from `now` on each retry — which is what every other
# poll does — moves both bounds every time, so each retry enqueues a *fresh* job and gets a fresh
# 202, forever. That is the Alectra failure in issues/10: hours of 600-second retries, none of
# which could ever have matched. Freezing the window is what makes retry N+1 able to collect what
# retry N started. (The proxy additionally canonicalizes the values per-utility — see
# UtilityQuirks.dateFilterFormat server-side — but that only stabilizes the format, not the
# instant, so both halves are needed.)
CONF_PENDING_PUBLISHED_MIN = "pending_published_min"
CONF_PENDING_PUBLISHED_MAX = "pending_published_max"

# UTC ISO 8601 instant the current deferred (HTTP 202) fetch was first observed. Written with the
# frozen window and cleared with it. Drives how long we keep re-attempting quickly, and whether
# the repair issue reads as "in progress" or "stuck" — see PENDING_RETRY_INTERVAL and
# PENDING_ESCALATE_AFTER.
CONF_PENDING_SINCE = "pending_since"

# How often to re-attempt while a utility is preparing a deferred batch. The ordinary poll cadence
# is the utility's (a day, typically), which is the wrong scale entirely here: the one custodian
# we've observed doing this posted its "ready" notification 60-90 seconds after the 202. Waiting a
# day to collect something that landed in a minute is what makes an async batch feel broken. Five
# minutes converges within a couple of attempts without hammering the resource server.
PENDING_RETRY_INTERVAL = timedelta(minutes=5)

# How long config-entry setup waits for the first fetch before completing anyway and letting that
# fetch finish in the background.
#
# A first, full-history pull from a slow custodian is a minutes-scale operation: the proxy gives
# the utility up to five minutes before the first byte because savagedata routinely needs tens of
# seconds. Setup, though, is usually driven by an HTTP request the user's browser made — finishing
# the config flow, or hitting Reload — and anything in front of HA that gives up on that request
# (nginx's default proxy_read_timeout is 60s) cancels the setup task with it. That lands the entry
# in SETUP_ERROR, which unlike ConfigEntryNotReady is terminal: no backoff, no retry, "unable to
# create connection" until the user restarts HA. See issues/49.
#
# So bound the *waiting*, never the fetch. Short enough to stay well inside any such timeout, and
# to keep a slow utility off HA's startup critical path; long enough that the failures worth
# reporting as a failed setup (bad credentials, proxy down, DNS) still arrive in time to be
# raised from here.
FIRST_REFRESH_GRACE = timedelta(seconds=20)

# How long to keep up that fast cadence before concluding the batch is not coming. Past this the
# entry drops back to its ordinary poll interval and the repair issue escalates from "your utility
# is preparing this" to "this hasn't arrived, please report it". A day is deliberately generous:
# a custodian with `SubscriptionFrequency=Daily` may genuinely only run its export once a day.
# Shared with the empty-feed wait below, which is the same question asked a different way.
PENDING_ESCALATE_AFTER = timedelta(hours=24)

# UTC ISO 8601 instant of the first clean fetch that left this entry with no data at all. Written
# only while the entry has never carried a single reading (no CONF_LAST_FETCHED_AT), and dropped
# the moment one lands.
#
# The 202 path above is one way a utility says "not yet"; this is the other, and it used to have no
# handling at all. A custodian that collects asynchronously (UtilityAPI, and every utility behind
# it) answers the first request after authorization with a perfectly ordinary HTTP 200 carrying no
# IntervalBlocks, and starts assembling the data in the background. Nothing is imported, so no
# statistic metadata is registered, so the Energy dashboard's picker offers literally nothing —
# and the next attempt was a full poll interval (a day) away, with no repair issue and nothing
# above INFO in the log. Users reasonably read that as a broken integration and start deleting and
# re-authorizing the entry; the re-add appears to "fix" it only because setup re-fetches, by which
# time the utility has finished collecting. See issues/43.
CONF_EMPTY_SINCE = "empty_since"

# First re-attempt delay after a clean fetch that carried nothing, for an entry that has never had
# any data. Each subsequent attempt waits as long again as we've already been waiting (5, 10, 20,
# 40 … minutes), capped at the entry's ordinary poll interval and abandoned at
# PENDING_ESCALATE_AFTER. The widening is the difference from the 202 path's flat cadence: there we
# are collecting a batch the custodian has already prepared and told us about, so retrying every
# five minutes for a day is proportionate. Here we only suspect the data is coming, and every
# attempt re-asks for the entire initial-history window — a flat five minutes would mean ~288
# full-history queries a day against a utility that may simply have nothing to give us.
EMPTY_RETRY_INITIAL = timedelta(minutes=5)

# Revision of the statistics *calculation* logic that produced this entry's stored rows.
# Statistics are written once as they're fetched, so a fix that changes how usage or cost is
# computed does NOT retroactively correct rows already in the recorder — historically that
# needed the user to notice and run `greenbutton.rebuild_statistics` by hand. The coordinator
# compares this stamp against IMPORT_LOGIC_REVISION and repairs affected entries itself; see
# [coordinator.GreenButtonCoordinator._async_migrate_import].
CONF_IMPORT_LOGIC_REVISION = "import_logic_revision"

# Bump when a change means previously-imported rows are wrong and must be rebuilt, AND add a
# recognition predicate to [statistics._IMPORT_MIGRATION_CHECKS] so the coordinator can tell an
# affected entry's feed from an unaffected one (a blanket rebuild would make every user re-pull
# their full history against their utility for a bug that may not affect them). An entry stamped
# at revision N is tested against every predicate above N, so a user who skipped a release still
# gets each repair they're owed.
#   1 — cumulative meter registers (ESPI BULK_QUANTITY et al) were summed into the consumption
#       statistic, and their `cost=0` placeholder suppressed real UsageSummary billing.
#       Affects feeds that publish a cumulative register: Milton Hydro. (issues #6, #7)
#   2 — a reading longer than an hour was written entirely into the hour it started in, instead
#       of being spread across the hours it spans. Affects billing-only feeds, where one reading
#       covers a whole billing period: Consumers Energy, and any UtilityAPI utility whose account
#       has no interval data (Eversource, El Paso Electric).
#       Revision 1 compounded this: it classed those same readings as cumulative registers and
#       excluded them, so an affected entry's rebuild purged its rows and re-imported nothing.
#       Those entries are stamped 1 and sitting on an EMPTY store with a cursor advanced past
#       their data — nothing but this migration will ever re-import them.
#   3 — billing summaries that overlap at a meter-read day were taken for duplicates and dropped,
#       so the cost statistic was built from roughly every other bill. A billing period is
#       inclusive of both read dates, so this is the norm, not an edge case: all twelve bills in
#       an El Paso Electric feed overlap the previous by exactly one day, and six were discarded
#       — $27,615 of $58,335. Burlington and Elexicon have the same shape. Affects any account
#       billed through UsageSummary; feeds that itemize per-interval <cost> never ran the
#       selection and are stamped forward untouched. Usage rows are unaffected — the damage is
#       cost, and it is damage by omission, which is why nobody reported it as wrong data.
#   4 — gas and water. Only watt-hours and cubic metres were importable, every series shared the
#       electricity-style statistic id, and ESPI uom 119 (cubic FEET) was mapped to m³. Gas and
#       water now get dedicated statistic series, in the right unit, with therms/BTU/gallons/
#       litres importable. Affects any feed carrying a gas or water series or a non-watt-hour
#       unit; electricity-only accounts are stamped forward untouched.
#   5 — series sharing one statistic (same usage point and flow direction) were each accumulated
#       on their own rather than into one running sum. On a rebuild every series restarted from
#       zero, so the stored sum fell at each boundary between them — a large negative bar in the
#       Energy dashboard; on an ordinary poll a series older than one already written was dropped
#       whole. Affects feeds that split one meter's history across several MeterReadings:
#       UtilityAPI utilities (Consumers Energy, Eversource, El Paso Electric). Recognized from the
#       stored rows as well as the feed, since one incremental poll rarely shows the shape.
#       (issue #21)
#   6 — a poll carrying a meter's cumulative register WITHOUT its interval sibling imported each
#       meter-lifetime total as a day's consumption (~144,000 kWh a day), and moved the cursor
#       past the interval data the poll was missing, so it was never fetched. Affects Milton
#       Hydro around a meter-read rollover. Recognized from the stored rows, against the scale of
#       the register in the current poll: a normal poll can't show that an earlier one lacked
#       the sibling, and rebuilding every Milton entry on that suspicion would re-pull history
#       for accounts that never hit it. (PR #17)
#   7 — a UsageSummary cost line's <measurement> multiplier was taken as its amount's scale even
#       when the measurement was a quantity, not money. UtilityAPI puts the billed kWh there beside
#       a bare 1/100,000 amount, so every bill was priced ~100,000× too high — $470,770 for a
#       13 kWh day. Affects UtilityAPI utilities billed through UsageSummary (El Paso Electric);
#       recognized from any bill in the poll carrying such a line. (open-green-button issues/99)
#   8 — usage from bills' meter reads (`enbridgeMeterReads`). Enbridge's IntervalReadings stop
#       months before its bills and aren't revised when an actual read corrects an estimate, so
#       usage is now built from the register on each bill. Recognized from any bill in the poll
#       carrying meter reads under the quirk. The quirk-set change alone already rebuilds an
#       entry; this catches one that recorded the quirk on an integration version that ignored it.
#   9 — a bill is priced from its itemized charges whenever it has any. A populated billLastPeriod
#       used to win in feeds without per-line scales, and Burlington Hydro began sending one that
#       is the whole bill: every other month it includes two months of water, with no line item,
#       so electricity cost roughly doubled. Recognized from a bill in the poll whose
#       billLastPeriod differs from its itemized charges.
#  10 — the unit of the register on Enbridge's bills. A register difference was taken as cubic
#       metres, but an older meter's register counts hundreds of cubic feet and the feed labels
#       neither, so such a meter's usage was stored about 2.83× too low. The unit now comes from
#       each bill's "Usage (unadjusted)", which is always cubic metres. Recognized from bills
#       whose usage per register unit is nearer 2.83 than 1; a meter in cubic metres is stamped
#       forward untouched.
#  11 — one consumption published at two interval lengths (`duplicateIntervalLengths`) was added
#       together, doubling LG&E's usage. The quirk-set change alone already rebuilds an entry; as
#       with revision 8, this catches one that recorded the quirk on an integration version that
#       ignored it. Recognized from a poll carrying both lengths for one hour under the quirk.
#       (issue #47)
IMPORT_LOGIC_REVISION = 11

# Customer-data fields, fetched once from the ESPI RetailCustomer feed and folded into the entry
# title so two accounts at the same utility are distinguishable (see
# [coordinator.GreenButtonCoordinator._async_ensure_customer_label]). CONF_CUSTOMER_LABEL doubles
# as the "already attempted" marker — present (even as "") means we've tried and won't refetch.
CONF_CUSTOMER_LABEL = "customer_label"
CONF_CUSTOMER_ACCOUNT_ID = "customer_account_id"
CONF_CUSTOMER_ADDRESS = "customer_address"
