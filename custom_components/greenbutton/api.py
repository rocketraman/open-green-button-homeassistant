"""Thin async HTTP client for the Open Green Button proxy server.

Endpoints used:
  - GET /utilities          — discovery for the utility picker
  - POST /claim/{code}      — single-use claim-code redemption
  - POST /proxy/usage       — pulls a window of usage data; returns the utility's raw ESPI
                              Atom XML which we parse locally via [espi.parse_usage_feed]

The proxy server is stateless and a pure pass-through for the data fetch: every
`/proxy/usage` call carries the encrypted refresh blob and the proof-of-possession proxy
token. The proxy decrypts the blob, refreshes the access token at the utility, GETs the
subscription URI, and streams the response body back verbatim. Refresh-token rotation
(RFC 6749 §6) surfaces via response **headers** (`OpenGB-New-Encrypted-Refresh-Blob` +
`OpenGB-New-Proxy-Token`) so the body stays pure ESPI; the coordinator persists rotated
credentials back into the config entry when present.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import aiohttp

from .const import (
    API_VERSION,
    QUIRK_ENBRIDGE_METER_READS,
    QUIRK_INTERVAL_COST_IN_THOUSANDTHS,
    QUIRK_INVERT_COST_IF_POSITIVE_MULTIPLIER,
    QUIRK_INVERT_USAGE_IF_POSITIVE_MULTIPLIER,
)

# An async callable that receives raw upstream XML bytes and persists them somewhere.
# The bytes are released as soon as the call returns — no caller holds a reference.
RawXmlSink = Callable[[bytes], Awaitable[None]]

_LOGGER = logging.getLogger(__name__)

# How much of a proxy error body to keep in raised-exception messages. The proxy embeds the
# utility's own error (status + body snippet) inside its JSON `message`, after a ~150-char URL —
# so a tight cap hides the actual upstream reason (e.g. why a Data Custodian 400s a data request).
_MAX_ERROR_CHARS = 1200

# How long to let a usage fetch run before giving up on it.
#
# aiohttp's default is `total=300`, and that is NOT enough: a first, full-history pull answers
# with a plain 200 — after four to seven minutes. Measured against Toronto Hydro (savagedata),
# whose first 2-year pull returned 200 at 268 s, 269 s, 306 s and 409 s on four separate
# attempts. The proxy's own cap on the utility call is 300 s (UTILITY_REQUEST_TIMEOUT_MS), but
# the whole request is that plus the token refresh, so the client's bound has to sit above it
# rather than at it. Nothing waits on this — it runs as a background task off the config-entry
# setup path — so a generous bound costs a held connection, not a blocked integration.
#
# `sock_read` deliberately isn't set: the proxy sends NOTHING until the custodian answers (it
# streams the feed straight through, so the response headers wait on upstream), and a read
# timeout shorter than the total would fire during exactly the silence this is meant to allow.
USAGE_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=900, sock_connect=30)


@dataclass(frozen=True, slots=True)
class UtilitySummary:
    """A utility entry as returned by GET /utilities."""

    id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class ClaimResponse:
    """A successful POST /claim/{code} response."""

    utility_id: str
    encrypted_refresh_blob: str
    proxy_token: str
    subscription_uri: str | None
    scope: str | None
    current_api_version: str
    # Per-utility initial-backfill window in seconds. Older servers omit it → None, and the
    # coordinator falls back to its local default.
    initial_history_seconds: int | None = None
    # Per-utility poll cadence in seconds. Older servers omit it → None, and the coordinator
    # falls back to DEFAULT_SCAN_INTERVAL.
    poll_interval_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class UsageReading:
    """One hourly (or sub-hourly) consumption point."""

    start: datetime
    duration_seconds: int
    value: float
    # Per-interval cost in the ReadingType's currency (float currency units, already divided out of
    # ESPI's 1/100,000 raw — or 1/1,000 under the server's `intervalCostInThousandths` quirk).
    # Present when the utility itemizes cost on each IntervalReading (e.g. savagedata/Milton); None
    # when it only bills via a monthly UsageSummary (e.g. Burlington).
    cost: float | None = None


@dataclass(frozen=True, slots=True)
class NormalizedReadingType:
    """ReadingType metadata flattened onto each series — the server already maps ESPI integer
    codes to enum names, so these strings are stable across utility implementations."""

    commodity: str
    flow_direction: str
    accumulation_behaviour: str
    interval_length_seconds: int
    unit_of_measure: str
    unit_of_measure_symbol: str
    power_of_ten_multiplier: int
    currency_numeric_code: int | None


@dataclass(frozen=True, slots=True)
class MeterReadingSeries:
    """All readings for one (UsagePoint, MeterReading, ReadingType) tuple."""

    meter_reading_id: str
    reading_type: NormalizedReadingType
    readings: list[UsageReading]

    @property
    def total_cost(self) -> float | None:
        """Sum of the readings' per-interval cost; None when no reading carries one."""
        costs = [r.cost for r in self.readings if r.cost is not None]
        return sum(costs) if costs else None

    @property
    def total_kwh(self) -> float | None:
        """Sum of the readings in kWh; None for a series that isn't in watt-hours."""
        if self.reading_type.unit_of_measure != "WATT_HOURS":
            return None
        return sum(r.value for r in self.readings) / 1000

    @property
    def implied_price_per_kwh(self) -> float | None:
        """Total cost over total energy across the readings that carry a cost.

        A sanity check on the cost scale: a real tariff is somewhere around $0.03–$1/kWh, so a
        price far outside that means ``<cost>`` was read in the wrong scale (issue #33). None for a
        series that isn't in watt-hours or has no costed energy.
        """
        if self.reading_type.unit_of_measure != "WATT_HOURS":
            return None
        priced = [r for r in self.readings if r.cost is not None and r.value > 0]
        kwh = sum(r.value for r in priced) / 1000
        if kwh <= 0:
            return None
        return sum(r.cost for r in priced if r.cost is not None) / kwh


# Default ESPI cost scale: monetary amounts are reported in 1/100,000 of the currency unit.
# savagedata/Elexicon feeds override this per line via <measurement><powerOfTenMultiplier>;
# see [CostDetail.amount].
_ESPI_COST_SCALE = 100_000.0

# ESPI UnitSymbolKind for money: the only <measurement> uom whose powerOfTenMultiplier scales a cost
# line's <amount> — see [CostDetail.carries_a_quantity].
UOM_CURRENCY = 80

# Normalized (lowercased, whitespace-collapsed) notes for UsageSummary detail lines that are
# NOT this period's charges: running-balance bookkeeping and subtotals that already aggregate
# the real charge lines. Summing these back in is what triples a bill. See
# [CostDetail.is_period_charge].
#
# "total amount due" is Burlington's grand-total subtotal; "amount due" is Elexicon's (same
# role, different wording) — both must be excluded or the itemized sum double-counts the bill.
#
# The remaining subtotals state the pre-tax total of the bill's real charges as their own line,
# beside those charges: Oakville Hydro (London Hydro platform) sends "Total Electricity Charges"
# — consumption, delivery and regulatory added up — and counting it doubles every bill.
_ITEMIZED_SUBTOTAL_NOTES = frozenset({"total electricity charges"})
_NON_CHARGE_NOTES = (
    frozenset(
        {
            "balance forward",
            "payments received",
            "new charges this period",
            "total amount due",
            "amount due",
        }
    )
    | _ITEMIZED_SUBTOTAL_NOTES
)


# The subtotal lines that state a bill's grand total — see [BillingSummary.total_cost].
_BILL_TOTAL_NOTES = frozenset({"amount due", "total amount due"})


@dataclass(frozen=True, slots=True)
class CostDetail:
    """One line item in a UsageSummary's cost breakdown.

    Two amount encodings appear in real feeds — see [`amount`][] for the resolved value:

      - **Bare** (Burlington and most ESPI feeds): the raw integer is 1/100,000 of the
        currency unit.
      - **Per-line scaled** (savagedata/Elexicon): the line nests a
        ``<measurement><powerOfTenMultiplier>`` (e.g. ``-6`` for Delivery, ``-3`` for TOU
        peaks) and the amount is ``amount_raw × 10^power``. ``amount_power_of_ten`` is None
        for the bare encoding.

    Only a currency (uom 80) measurement scales the amount. ``measurement_uom`` keeps the uom of
    whatever measurement the line carried, so a line billed in a *quantity* (UtilityAPI's kWh)
    can be recognized as the shape issue #99 mispriced.
    """

    amount_raw: int
    note: str | None
    item_kind: int | None
    unit_cost_raw: int | None
    amount_power_of_ten: int | None = None
    measurement_uom: int | None = None

    @property
    def amount(self) -> float:
        """Amount in currency units (e.g. dollars).

        When the line carries its own ``powerOfTenMultiplier`` (savagedata/Elexicon), scale
        by that; otherwise fall back to the default ESPI 1/100,000 scale (Burlington).
        """
        if self.amount_power_of_ten is not None:
            return self.amount_raw * (10.0**self.amount_power_of_ten)
        return self.amount_raw / _ESPI_COST_SCALE

    @property
    def carries_a_quantity(self) -> bool:
        """A non-zero line whose measurement is of something other than money (UtilityAPI's kWh).

        Its multiplier scales the quantity, not the amount, which stays bare 1/100,000. Before
        issue #99 such a line was priced at that multiplier — the import-revision-7 damage.
        """
        return self.amount_raw != 0 and self.measurement_uom not in (None, UOM_CURRENCY)

    @property
    def normalized_note(self) -> str:
        """Lowercased, whitespace-collapsed note for label matching (``""`` when absent)."""
        return " ".join(self.note.lower().split()) if self.note else ""

    @property
    def is_period_charge(self) -> bool:
        """True when this line item is an actual charge for the period.

        A UsageSummary's detail list mixes three kinds of line item and only the first is a
        charge to be summed:

          - **Real charges** — Off/Mid/On-Peak energy, Delivery, Regulatory, tax, rebates.
          - **Running-balance bookkeeping** — "Balance Forward" / "Payments Received". These
            are prior-invoice carry-over, not this period's consumption.
          - **Subtotals** — "New Charges This Period" / "Total Amount Due" / "Amount Due" /
            "Total Electricity Charges", which *already* aggregate the real charge lines.

        Summing everything indiscriminately is what inflates a bill ~3× (the charges, plus
        the New-Charges subtotal that equals them, plus the Total-Amount-Due subtotal that
        equals them again) — see the Burlington Hydro feed. Excluding the bookkeeping and
        subtotal notes leaves exactly the period's charges.
        """
        return self.normalized_note not in _NON_CHARGE_NOTES


@dataclass(frozen=True, slots=True)
class BillMeterReads:
    """The meter's register as one bill states it, from its UsageSummary detail lines.

    Only parsed under the server's ``enbridgeMeterReads`` quirk (Enbridge Gas) — the lines are the
    custodian's own notes, not ESPI. Read dates are calendar dates: the feed sends each as UTC
    midnight. A correction bill lists more than one current read — the estimate it corrects, then
    the actual read — so the reads are kept in feed order. See [meter_reads].
    """

    bill_date: date | None
    previous_read_date: date
    current_read_date: date
    previous_reads: tuple[float, ...]
    current_reads: tuple[float, ...]
    # "Adjustment Factor (atmospheric)": billed volume = register difference × this.
    adjustment_factor: float
    # ESPI qualityOfReading on the summary: 19 actual ("revenue quality"), 12 estimated.
    quality_of_reading: int | None
    # "Usage (unadjusted)": the billed volume ÷ the adjustment factor, in cubic metres whatever
    # the register counts. The only thing in the feed that tells a register in hundreds of cubic
    # feet from one in cubic metres — see [meter_reads.register_unit].
    usage_unadjusted: float | None = None

    @property
    def is_correction(self) -> bool:
        """True for a bill that restates an estimate: it lists the estimate and the actual read."""
        return len(self.current_reads) > 1


@dataclass(frozen=True, slots=True)
class BillingSummary:
    """One periodic billing summary parsed from an ESPI UsageSummary entry.

    Typically one summary per billing period (monthly) per UsagePoint. Carries the period
    total, an "additional charges" subtotal, and detailed line items (Delivery, Off-Peak,
    On-Peak, Mid-Peak, etc. in Ontario's case).
    """

    billing_period_start: datetime
    billing_period_duration_seconds: int
    bill_last_period_raw: int | None
    cost_additional_last_period_raw: int | None
    cost_details: list[CostDetail]
    currency_numeric_code: int | None
    meter_reads: BillMeterReads | None = None

    @property
    def total_cost(self) -> float:
        """Best-effort total cost for *this billing period* in currency units.

        The sum of the bill's itemized charges — every detail line except running-balance
        bookkeeping and subtotals (see [`CostDetail.is_period_charge`]) — with one exception and
        one fallback:

        **A ``billLastPeriod`` that matches its own per-line-scaled "Amount Due" (Enbridge)** is
        taken at that line's scale and wins outright — see the comment in the body.

        **A bill with no itemized charges** falls back to ``billLastPeriod``, read in the default
        1/100,000 scale.

        We deliberately do NOT trust ``billLastPeriod`` or the feed's own "New Charges This
        Period" / "Total Amount Due" / "Amount Due" lines over the itemization. They are the whole
        bill, and a bill can carry charges that aren't this meter's: Burlington Hydro bills Halton
        Region water every other month on the same bill, with no line item for it, so on those
        months its total is roughly double the itemized electricity — the H.S.T. line, 13% of the
        itemized charges alone, confirms which is the electricity. savagedata (Elexicon) also
        reports ``billLastPeriod`` in a scale (1/1,000) we can't tell in-band from 1/100,000, so
        read literally it is 100× too small.
        """
        matched = self._bill_total_matching_amount_due()
        if matched is not None:
            return matched
        # savagedata's billLastPeriod is in a scale we can't read, so never fall back to it there.
        if self._has_itemized_charges or self._uses_per_line_scale:
            return self._itemized_charges
        return max((self.bill_last_period_raw or 0) / _ESPI_COST_SCALE, 0.0)

    @property
    def superseded_bill_total(self) -> float | None:
        """The ``billLastPeriod`` that priced this bill before import revision 9, when a positive
        one won over the itemized charges in feeds without per-line scales; None for a bill that
        rule never decided (no positive ``billLastPeriod``, no itemized charges, Enbridge's
        matched total, or savagedata's per-line scales)."""
        if self._bill_total_matching_amount_due() is not None or self._uses_per_line_scale:
            return None
        bill = (self.bill_last_period_raw or 0) / _ESPI_COST_SCALE
        if bill <= 0 or not self._has_itemized_charges:
            return None
        return bill

    @property
    def total_disagrees_with_itemization(self) -> bool:
        """Whether [superseded_bill_total] differs from the itemized charges [total_cost] uses."""
        bill = self.superseded_bill_total
        return bill is not None and not math.isclose(bill, self._itemized_charges, abs_tol=0.005)

    @property
    def has_itemized_subtotal(self) -> bool:
        """Whether the detail list states a subtotal line beside the charges it totals.

        The revision-11 signal: "Total Electricity Charges" is the sum of Oakville Hydro's
        real charges, stated as its own line, and releases before revision 11 summed it along
        with them, doubling every bill of such a feed. See [CostDetail.is_period_charge].
        """
        return any(
            d.amount_raw != 0 and d.normalized_note in _ITEMIZED_SUBTOTAL_NOTES
            for d in self.cost_details
        )

    @property
    def _itemized_charges(self) -> float:
        return sum(d.amount for d in self.cost_details if d.is_period_charge)

    @property
    def _has_itemized_charges(self) -> bool:
        return any(d.is_period_charge and d.amount_raw != 0 for d in self.cost_details)

    @property
    def _uses_per_line_scale(self) -> bool:
        # savagedata/Elexicon: a line with both its own multiplier and a non-zero amount.
        # Burlington's multiplier-bearing lines are all zero-amount meter-reading metadata.
        return any(
            d.amount_power_of_ten is not None and d.amount_raw != 0 for d in self.cost_details
        )

    def _bill_total_matching_amount_due(self) -> float | None:
        # A billLastPeriod that is the raw amount of the bill's own per-line-scaled "Amount Due"
        # is in that line's scale: two fields agreeing settles what neither says alone. Enbridge
        # (35030 on both, the line at 10^-3 → $35.03) needs this, because its itemized lines
        # don't reconcile — they mix in $/m³ rates and repeat the supply charge under a second
        # name. savagedata never matches (172030 against an Amount Due of 17203 at 10^-2), and
        # bare feeds carry no line multiplier, so neither reaches this.
        if self.bill_last_period_raw is None:
            return None
        for d in self.cost_details:
            if (
                d.amount_power_of_ten is not None
                and d.normalized_note in _BILL_TOTAL_NOTES
                and d.amount_raw == self.bill_last_period_raw
            ):
                return d.amount
        return None


@dataclass(frozen=True, slots=True)
class UsagePoint:
    """A logical metering point (e.g. the electric meter at a service address)."""

    usage_point_id: str
    service_kind: str
    series: list[MeterReadingSeries]
    summaries: list[BillingSummary] = field(default_factory=list)
    # Flow directions this meter has published per-interval (non-cumulative) data in on EARLIER
    # polls. Never set by the parser: the coordinator fills it in from CONF_INTERVAL_FLOWS, so a
    # poll that happens to carry only a cumulative register can still be recognized as one — see
    # [statistics.is_interval_consumption_series].
    interval_flows_seen: frozenset[str] = frozenset()
    # Whether this meter has published a reading of a day or shorter, in this poll or an earlier
    # one. Filled in by the coordinator from CONF_FINE_READING_USAGE_POINTS: usage from bills'
    # meter reads may only restate stored hours of a meter that never had such readings.
    fine_readings_seen: bool = False


@dataclass(frozen=True, slots=True)
class NewCredentials:
    """Rotated refresh blob + proxy token to persist into the config entry."""

    encrypted_refresh_blob: str
    proxy_token: str


@dataclass(frozen=True, slots=True)
class UsageResponse:
    """A successful POST /proxy/usage response."""

    updated: datetime | None
    usage_points: list[UsagePoint]
    new_credentials: NewCredentials | None
    # The server's per-utility parsing quirks (`OpenGB-Quirks`) this response was parsed under.
    quirks: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CustomerInfo:
    """Identifying customer details parsed from an ESPI RetailCustomer (customer-data) feed.

    Used to give otherwise-identical config entries a human-distinguishable label. Two accounts
    at the same utility (e.g. Milton Hydro's two sandbox test customers) show up as identical
    entries until we surface the service address / account number.
    """

    account_id: str | None
    service_address: str | None
    customer_name: str | None

    @property
    def label(self) -> str | None:
        """Best short one-line distinguisher for this customer, or None if nothing usable.

        Prefers the service address (most human-recognizable), then the account id, then the
        customer/organisation name.
        """
        return self.service_address or self.account_id or self.customer_name


@dataclass(frozen=True, slots=True)
class CustomerResponse:
    """A successful POST /proxy/customer response.

    ``customer`` is None when the feed carried no recognizable customer payload (the parse
    yielded nothing) — distinct from a fetch failure, which raises.
    """

    customer: CustomerInfo | None
    new_credentials: NewCredentials | None


class OpenGbApiError(Exception):
    """Catch-all proxy-server error.

    Carries any rotated credentials the proxy returned on the *error* response (the
    ``OpenGB-New-*`` headers). The proxy refreshes the access token — and the utility may
    redeem a one-time refresh token (e.g. savagedata's OpenIddict) — *before* the resource
    fetch, so an upstream failure can still come with a fresh blob. The caller MUST persist
    ``new_credentials`` before treating the error as retryable; otherwise the next attempt
    reuses a burned refresh token and cascades into a spurious reauth.
    """

    def __init__(self, *args: object, new_credentials: NewCredentials | None = None) -> None:
        """Standard exception args plus optional rotated credentials from the response headers."""
        super().__init__(*args)
        self.new_credentials = new_credentials


class OpenGbClaimNotFoundError(OpenGbApiError):
    """The claim code was unknown, already used, or expired (HTTP 410)."""


class OpenGbAuthExpiredError(OpenGbApiError):
    """The utility rejected our refresh token — caller must trigger reauth.

    Distinct from generic ``OpenGbApiError`` so the coordinator can map this to
    ``ConfigEntryAuthFailed`` instead of treating it as a transient ``UpdateFailed``.
    """


class OpenGbDataPendingError(OpenGbApiError):
    """The utility is preparing the data asynchronously (ESPI async batch — HTTP 202).

    The proxy surfaces this as ``utility_data_pending`` (HTTP 202) when the utility answers the
    batch request with "data is being collected, available later". NOT a size threshold, despite
    what this docstring used to claim: Alectra (Savage Data) answers this way for a two-month
    window as readily as a two-year one — for some custodians it is simply how the endpoint works.

    Recoverable, and usually within minutes. The coordinator freezes the request window so each
    re-attempt can collect the batch the utility prepared (see ``CONF_PENDING_PUBLISHED_MIN``),
    re-attempts on a short timer, and surfaces a repair issue that only escalates to an error if
    the data never arrives.

    ``resource_paths`` names where the utility put the prepared dataset, when it said: relative
    ESPI resources beneath our subscription (``UsagePoint/{id}``), each fetchable by passing it
    back as ``resource_path``. The utility announces these to the proxy out of band while it is
    answering, and the proxy relays them on the 202. Empty when the utility named nothing (or the
    proxy predates relaying them) — the caller then has to find the resources some other way.
    """

    def __init__(
        self,
        *args: object,
        new_credentials: NewCredentials | None = None,
        resource_paths: tuple[str, ...] = (),
    ) -> None:
        """Standard error args plus the prepared resources the utility named, if any."""
        super().__init__(*args, new_credentials=new_credentials)
        self.resource_paths = resource_paths


class OpenGbPermanentError(OpenGbApiError):
    """The request failed with a permanent (4xx) status — retrying will not help.

    The proxy propagates the resource server's own HTTP status (it no longer collapses every
    upstream failure to 502). A 4xx therefore means the utility gave a definitive client-error
    answer for this request/scope/credential — e.g. Burlington's ``403 access_denied`` for a
    customer-data resource our OAuth scope doesn't cover — as opposed to a transient 5xx. The
    caller should stop retrying rather than loop forever. (``408 Request Timeout`` and ``429
    Too Many Requests`` are excluded — those 4xx *are* retryable — see [fetch_customer].)
    """


class OpenGbApi:
    """Async client for the Open Green Button proxy server."""

    def __init__(self, session: aiohttp.ClientSession, server_base_url: str) -> None:
        """Hold an aiohttp session (typically HA's shared one) and the proxy base URL."""
        self._session = session
        self._base = server_base_url.rstrip("/")

    @property
    def headers(self) -> dict[str, str]:
        """Common request headers. Stripe-style API version on every call."""
        return {"OpenGB-Api-Version": API_VERSION}

    async def list_utilities(self) -> list[UtilitySummary]:
        """Fetch the configured utility list. Returns [] if the server has none configured."""
        url = f"{self._base}/utilities"
        async with self._session.get(url, headers=self.headers) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise OpenGbApiError(f"GET /utilities returned {resp.status}: {body[:200]}")
            payload: list[dict[str, Any]] = await resp.json()
        return [UtilitySummary(id=item["id"], display_name=item["displayName"]) for item in payload]

    async def redeem_claim(self, claim_code: str) -> ClaimResponse:
        """Atomically redeem a one-time claim code generated by the OAuth callback.

        Raises:
            OpenGbClaimNotFoundError: claim code unknown / expired / already used (HTTP 410).
            OpenGbApiError: any other failure (network, 4xx other than 410, 5xx).
        """
        url = f"{self._base}/claim/{claim_code}"
        async with self._session.post(url, headers=self.headers) as resp:
            if resp.status == 410:
                raise OpenGbClaimNotFoundError("Claim code is unknown, expired, or already used")
            if resp.status != 200:
                body = await resp.text()
                raise OpenGbApiError(f"POST /claim returned {resp.status}: {body[:200]}")
            payload: dict[str, Any] = await resp.json()
        return ClaimResponse(
            utility_id=payload["utilityId"],
            encrypted_refresh_blob=payload["encryptedRefreshBlob"],
            proxy_token=payload["proxyToken"],
            subscription_uri=payload.get("subscriptionUri"),
            scope=payload.get("scope"),
            current_api_version=payload["currentApiVersion"],
            initial_history_seconds=payload.get("initialHistorySeconds"),
            poll_interval_seconds=payload.get("pollIntervalSeconds"),
        )

    async def fetch_usage(
        self,
        encrypted_refresh_blob: str,
        proxy_token: str,
        published_min: datetime | None = None,
        published_max: datetime | None = None,
        raw_xml_sink: RawXmlSink | None = None,
        resource_path: str | None = None,
    ) -> UsageResponse:
        """Pull a window of usage data from the proxy.

        The proxy returns the utility's raw ESPI Atom XML; we parse it locally via
        [espi.parse_usage_feed]. Rotated credentials, when present, arrive as response
        headers rather than in the body.

        Args:
            encrypted_refresh_blob: persisted blob from the config entry.
            proxy_token: persisted bearer token from the config entry.
            published_min: optional ESPI `published-min` filter — must be tz-aware.
                Serialized to ISO 8601 with `Z` suffix on the wire (the format
                the Green Button test-lab harness requires).
            published_max: optional ESPI `published-max` filter — same constraints.
            resource_path: optional RELATIVE ESPI resource suffix to fetch instead of the
                subscription itself — e.g. ``UsagePoint`` or ``UsagePoint/{id}``. The proxy
                joins it beneath the subscription URI held in our blob; it rejects anything
                that isn't a plain relative suffix, since it attaches the utility access
                token to whatever it fetches. Used to collect an asynchronous batch, which a
                custodian prepares under a per-UsagePoint URL and never serves from the
                subscription-level one.
            raw_xml_sink: optional async callback invoked with the raw response body
                bytes between the read and the parse. Used by the coordinator to persist
                the body to disk for diagnostics — passed in (instead of returned on
                [UsageResponse]) so the bytes can be garbage-collected as soon as parsing
                finishes. No memory residency beyond a single request.

        Raises:
            OpenGbAuthExpiredError: utility refused our refresh token (HTTP 401 with
                `error=utility_auth_expired`). Caller should trigger the reauth flow.
            OpenGbApiError: any other failure (network, 401 with different error code,
                4xx body issue, 5xx).
        """
        # Local import to avoid an import cycle (espi.py imports the dataclasses defined
        # above in this module).
        from .espi import parse_usage_feed

        url = f"{self._base}/proxy/usage"
        body: dict[str, Any] = {"encryptedRefreshBlob": encrypted_refresh_blob}
        if published_min is not None:
            body["publishedMin"] = _to_iso_z(published_min)
        if published_max is not None:
            body["publishedMax"] = _to_iso_z(published_max)
        if resource_path is not None:
            body["resourcePath"] = resource_path

        headers = {**self.headers, "Authorization": f"Bearer {proxy_token}"}
        async with self._session.post(
            url, headers=headers, json=body, timeout=USAGE_FETCH_TIMEOUT
        ) as resp:
            # Rotated credentials can accompany ANY response, not just 200. The proxy refreshes
            # the access token (and the utility may redeem a one-time refresh token) BEFORE the
            # resource fetch, so a subsequent upstream failure still carries a new blob we must
            # not drop. Read the headers up front and attach them to every error so the
            # coordinator can persist them before retrying.
            new_credentials = _new_credentials_from_headers(resp.headers)
            quirks = _quirks_from_headers(resp.headers)
            if resp.status == 401:
                text = await resp.text()
                error_code = _safe_json_field(text, "error")
                if error_code == "utility_auth_expired":
                    # Surface the utility's own reason (the token endpoint's error_description,
                    # forwarded by the proxy in `message`) so HA shows *why* re-auth is needed
                    # — e.g. "refresh token expired" vs "already been redeemed".
                    detail = _safe_json_field(text, "message")
                    reason = f" ({detail})" if detail else ""
                    raise OpenGbAuthExpiredError(
                        f"Utility rejected the refresh token; re-authorization required{reason}",
                        new_credentials=new_credentials,
                    )
                raise OpenGbApiError(
                    f"POST /proxy/usage returned 401 ({error_code}): {text[:_MAX_ERROR_CHARS]}",
                    new_credentials=new_credentials,
                )
            if resp.status == 202:
                # The proxy passes the utility's 202 Accepted through as `utility_data_pending`:
                # the utility is assembling the dataset out-of-band (ESPI async batch). Retries
                # replay the same window rather than recomputing it — see
                # CONF_PENDING_PUBLISHED_MIN — because a re-asked question is the only thing the
                # custodian can answer with the batch it prepared.
                text = await resp.text()
                error_code = _safe_json_field(text, "error")
                # Carry the proxy's `message` through verbatim, exactly as the 401 branch above
                # does. It holds the custodian's own 202 response — status, headers (Location /
                # Content-Location name where the prepared batch will live, Retry-After says
                # when), and body. This is not reproducible on demand: it needs a live
                # authorization at a custodian that defers, so the affected user's HA log is the
                # only place it can be collected from. Dropping it leaves us guessing.
                detail = _safe_json_field(text, "message")
                reason = f" ({detail})" if detail else ""
                raise OpenGbDataPendingError(
                    "Utility is preparing data asynchronously (HTTP 202, "
                    f"{error_code or 'utility_data_pending'}){reason}",
                    new_credentials=new_credentials,
                    resource_paths=_safe_json_str_list(text, "resourcePaths"),
                )
            if resp.status != 200:
                text = await resp.text()
                raise OpenGbApiError(
                    f"POST /proxy/usage returned {resp.status}: {text[:_MAX_ERROR_CHARS]}",
                    new_credentials=new_credentials,
                )

            xml_bytes = await resp.read()

        if raw_xml_sink is not None:
            # Persist before parsing so a parse-failure path still leaves a debuggable
            # artifact on disk (which is useful for figuring out *why* it failed).
            await raw_xml_sink(xml_bytes)

        updated, usage_points = parse_usage_feed(
            xml_bytes,
            invert_usage_if_positive_multiplier=QUIRK_INVERT_USAGE_IF_POSITIVE_MULTIPLIER in quirks,
            invert_cost_if_positive_multiplier=QUIRK_INVERT_COST_IF_POSITIVE_MULTIPLIER in quirks,
            interval_cost_in_thousandths=QUIRK_INTERVAL_COST_IN_THOUSANDTHS in quirks,
            enbridge_meter_reads=QUIRK_ENBRIDGE_METER_READS in quirks,
        )
        # xml_bytes goes out of scope here; the only persistent copy is whatever the sink
        # decided to do with it (default: nothing).
        return UsageResponse(
            updated=updated,
            usage_points=usage_points,
            new_credentials=new_credentials,
            quirks=quirks,
        )

    async def fetch_customer(
        self,
        encrypted_refresh_blob: str,
        proxy_token: str,
    ) -> CustomerResponse:
        """Pull the customer-data (ESPI RetailCustomer) feed from the proxy.

        The proxy locates the customer resource from the ESPI Authorization resource's
        ``customerResourceURI`` and streams back the raw customer Atom XML, which we parse
        locally via [espi.parse_customer_feed]. Used to give an otherwise-identical config
        entry a human-distinguishable label (service address / account number).

        Rotated credentials arrive the same way as [fetch_usage] — via ``OpenGB-New-*``
        response headers — and are attached to any raised error so the caller can persist them.

        Raises:
            OpenGbAuthExpiredError: utility refused our refresh token (HTTP 401 with
                `error=utility_auth_expired`).
            OpenGbApiError: any other failure (network, other 4xx/5xx). Notably the proxy
                returns 400 `no_customer_uri` when the custodian advertises no customer
                resource — a permanent condition the caller should not keep retrying.
        """
        # Local import to avoid an import cycle (espi.py imports this module's dataclasses).
        from .espi import parse_customer_feed

        url = f"{self._base}/proxy/customer"
        body: dict[str, Any] = {"encryptedRefreshBlob": encrypted_refresh_blob}
        headers = {**self.headers, "Authorization": f"Bearer {proxy_token}"}
        async with self._session.post(url, headers=headers, json=body) as resp:
            new_credentials = _new_credentials_from_headers(resp.headers)
            if resp.status == 401:
                text = await resp.text()
                error_code = _safe_json_field(text, "error")
                if error_code == "utility_auth_expired":
                    detail = _safe_json_field(text, "message")
                    reason = f" ({detail})" if detail else ""
                    raise OpenGbAuthExpiredError(
                        f"Utility rejected the refresh token; re-authorization required{reason}",
                        new_credentials=new_credentials,
                    )
                raise OpenGbApiError(
                    f"POST /proxy/customer returned 401 ({error_code}): {text[:_MAX_ERROR_CHARS]}",
                    new_credentials=new_credentials,
                )
            if resp.status != 200:
                text = await resp.text()
                # The proxy propagates the resource server's own status. A 4xx is permanent for
                # this scope/credential (e.g. 403 access_denied on a customer resource the utility
                # won't grant us) — raise a distinct error so the caller stops retrying, rather
                # than a generic (retryable) OpenGbApiError. 408/429 are the retryable 4xx, so
                # they stay transient. 5xx stays transient too.
                if 400 <= resp.status < 500 and resp.status not in (408, 429):
                    raise OpenGbPermanentError(
                        f"POST /proxy/customer returned {resp.status} (permanent): "
                        f"{text[:_MAX_ERROR_CHARS]}",
                        new_credentials=new_credentials,
                    )
                raise OpenGbApiError(
                    f"POST /proxy/customer returned {resp.status}: {text[:_MAX_ERROR_CHARS]}",
                    new_credentials=new_credentials,
                )
            xml_bytes = await resp.read()

        customer = parse_customer_feed(xml_bytes)
        return CustomerResponse(customer=customer, new_credentials=new_credentials)


def _safe_json_field(text: str, field: str) -> str | None:
    """Pull a top-level string field out of a JSON body, without raising on malformed input.

    The proxy emits ``{"error": "...", "message": "..."}`` on 4xx/5xx (the `message` carries the
    utility's own error, e.g. the token endpoint's `error_description`), but we don't want to
    explode on an empty body or a different shape.
    """
    import json

    try:
        value = json.loads(text).get(field)
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _safe_json_str_list(text: str, field: str) -> tuple[str, ...]:
    """Pull a top-level list of strings out of a JSON body; empty on anything else.

    Same tolerance as [_safe_json_field]: an absent field, a different shape or a malformed body
    all mean "nothing named", never an error — the field is an optional extra on a response we
    already know how to handle without it.
    """
    import json

    try:
        value = json.loads(text).get(field)
    except (ValueError, AttributeError):
        return ()
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


_HEADER_NEW_ENCRYPTED_REFRESH_BLOB = "OpenGB-New-Encrypted-Refresh-Blob"
_HEADER_NEW_PROXY_TOKEN = "OpenGB-New-Proxy-Token"  # noqa: S105 — header name, not a token


def _new_credentials_from_headers(headers: Any) -> NewCredentials | None:
    """Extract rotated credentials from the OpenGB-New-* response headers, if both present.

    The proxy emits these only when the utility actually rotated the refresh token; absence
    means "your stored credentials are still valid, don't update the config entry."
    """
    blob = headers.get(_HEADER_NEW_ENCRYPTED_REFRESH_BLOB)
    token = headers.get(_HEADER_NEW_PROXY_TOKEN)
    if not blob or not token:
        return None
    return NewCredentials(encrypted_refresh_blob=blob, proxy_token=token)


_HEADER_QUIRKS = "OpenGB-Quirks"


def _quirks_from_headers(headers: Any) -> frozenset[str]:
    """The comma-separated `OpenGB-Quirks` tokens; empty when the utility has none."""
    raw = headers.get(_HEADER_QUIRKS) or ""
    return frozenset(token.strip() for token in raw.split(",") if token.strip())


def _to_iso_z(dt: datetime) -> str:
    """Serialize a tz-aware datetime to ISO 8601 with `Z` suffix at second precision.

    Two non-obvious normalizations:
      - Python's stdlib emits ``+00:00`` for UTC; the ESPI harness wants ``Z``. Convert.
      - The Green Button Alliance test-lab harness rejects timestamps with subsecond
        precision (it returns HTTP 400 with an empty body). ``datetime.now(UTC)`` carries
        microseconds, which leak through ``.isoformat()`` into the URL — strip them. ESPI
        readings are hourly, so we never need sub-second resolution on the wire anyway.
    """
    if dt.tzinfo is None:
        raise ValueError("published_min/max must be timezone-aware")
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
