"""ESPI Atom feed parser for Open Green Button.

Stream-parses NAESB ESPI 1.1 Atom usage feeds into the domain dataclasses defined in
[api]. Uses ``xml.etree.ElementTree.iterparse`` so the resident memory cost is O(one entry)
rather than O(whole feed) — important on memory-constrained HA hosts when a utility returns
multi-year hourly backfill on first sync.

The shape mirrors the Kotlin reference parser in
[open-green-button-kotlin-client](https://github.com/rocketraman/open-green-button-kotlin-client):
the same ESPI integer codes (ServiceCategory.kind, ReadingType.commodity / flowDirection /
accumulationBehaviour / uom) map to the same string enum names that the rest of the
integration consumes.

What's parsed:
  - UsagePoint (ServiceCategory.kind → service_kind)
  - MeterReading (empty content; the link graph carries the relationship)
  - IntervalBlock (interval + repeated IntervalReading children)
  - ReadingType (commodity / flowDirection / accumulationBehaviour / intervalLength /
                 uom / powerOfTenMultiplier / currency)
  - UsageSummary (billing-period total + per-line-item cost breakdown for the Energy
                  dashboard's Cost column — see [statistics._import_cost_summaries])

What's deliberately ignored by the usage parser:
  - LocalTimeParameters (HA uses its own configured TZ)
  - Customer-namespace payloads — these ride in a *separate* RetailCustomer feed and are
    parsed by [parse_customer_feed] (account number + service address, used only to label
    the config entry), not needed for the Energy dashboard itself.
"""

from __future__ import annotations

import io
import logging
import xml.etree.ElementTree as ET  # Element/types only — parsing goes through defusedxml.
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import IO

# Defuse XML attacks (XXE, billion laughs) — the bytes here flow from the utility through
# our proxy, so we treat them as untrusted. defusedxml ships with HA already.
from defusedxml.ElementTree import iterparse as _safe_iterparse

from .api import (
    UOM_CURRENCY,
    BillingSummary,
    BillMeterReads,
    CostDetail,
    CustomerInfo,
    MeterReadingSeries,
    NormalizedReadingType,
    UsagePoint,
    UsageReading,
)

_LOGGER = logging.getLogger(__name__)

_ATOM_NS = "http://www.w3.org/2005/Atom"
_ESPI_NS = "http://naesb.org/espi"
_CUST_NS = "http://naesb.org/espi/customer"

_TAG_FEED = f"{{{_ATOM_NS}}}feed"
_TAG_ENTRY = f"{{{_ATOM_NS}}}entry"
_TAG_LINK = f"{{{_ATOM_NS}}}link"
_TAG_UPDATED = f"{{{_ATOM_NS}}}updated"

_TAG_USAGE_POINT = f"{{{_ESPI_NS}}}UsagePoint"
_TAG_METER_READING = f"{{{_ESPI_NS}}}MeterReading"
_TAG_INTERVAL_BLOCK = f"{{{_ESPI_NS}}}IntervalBlock"
_TAG_READING_TYPE = f"{{{_ESPI_NS}}}ReadingType"
_TAG_USAGE_SUMMARY = f"{{{_ESPI_NS}}}UsageSummary"

_TAG_SERVICE_CATEGORY = f"{{{_ESPI_NS}}}ServiceCategory"
_TAG_KIND = f"{{{_ESPI_NS}}}kind"
_TAG_INTERVAL = f"{{{_ESPI_NS}}}interval"
_TAG_TIME_PERIOD = f"{{{_ESPI_NS}}}timePeriod"
_TAG_INTERVAL_READING = f"{{{_ESPI_NS}}}IntervalReading"
_TAG_DURATION = f"{{{_ESPI_NS}}}duration"
_TAG_START = f"{{{_ESPI_NS}}}start"
_TAG_VALUE = f"{{{_ESPI_NS}}}value"
_TAG_COST = f"{{{_ESPI_NS}}}cost"

# ESPI reports monetary amounts (IntervalReading/cost, UsageSummary line items) in 1/100,000 of the
# currency unit.
_ESPI_COST_SCALE = 100_000.0

# Alectra reports IntervalReading/cost in 1/1,000 instead (issue #33). Nothing in the feed says so,
# so the server names it per utility — the `intervalCostInThousandths` quirk.
_THOUSANDTHS_COST_SCALE = 1_000.0

# A real electricity price is somewhere around $0.03–$1/kWh; a series in 1/1,000 read at 1/100,000
# comes out 100× lower, at roughly $0.0003–$0.01/kWh. The two ranges don't meet, so this needn't be
# precise. Only used to warn that a utility may need the quirk — see [_warn_if_cost_looks_scaled].
_IMPLAUSIBLE_PRICE_PER_KWH = 0.01

# MeterReadings already warned about, so a misscaled feed logs once per run rather than every poll.
_WARNED_COST_SCALE: set[str] = set()
_TAG_ACCUM = f"{{{_ESPI_NS}}}accumulationBehaviour"
_TAG_COMMODITY = f"{{{_ESPI_NS}}}commodity"
_TAG_CURRENCY = f"{{{_ESPI_NS}}}currency"
_TAG_FLOW = f"{{{_ESPI_NS}}}flowDirection"
_TAG_INTERVAL_LEN = f"{{{_ESPI_NS}}}intervalLength"
_TAG_POW10 = f"{{{_ESPI_NS}}}powerOfTenMultiplier"
_TAG_UOM = f"{{{_ESPI_NS}}}uom"

_TAG_BILLING_PERIOD = f"{{{_ESPI_NS}}}billingPeriod"
_TAG_BILL_LAST_PERIOD = f"{{{_ESPI_NS}}}billLastPeriod"
_TAG_COST_ADDITIONAL_LAST_PERIOD = f"{{{_ESPI_NS}}}costAdditionalLastPeriod"
_TAG_COST_ADDITIONAL_DETAIL_LAST_PERIOD = f"{{{_ESPI_NS}}}costAdditionalDetailLastPeriod"
_TAG_AMOUNT = f"{{{_ESPI_NS}}}amount"
_TAG_NOTE = f"{{{_ESPI_NS}}}note"
_TAG_ITEM_KIND = f"{{{_ESPI_NS}}}itemKind"
_TAG_UNIT_COST = f"{{{_ESPI_NS}}}unitCost"
_TAG_MEASUREMENT = f"{{{_ESPI_NS}}}measurement"
_TAG_QUALITY_OF_READING = f"{{{_ESPI_NS}}}qualityOfReading"

# Customer-namespace payloads (RetailCustomer feed) — parsed by [parse_customer_feed], not the
# usage parser. See the ESPI customer schema (`http://naesb.org/espi/customer`).
_TAG_CUST_CUSTOMER = f"{{{_CUST_NS}}}Customer"
_TAG_CUST_ACCOUNT = f"{{{_CUST_NS}}}CustomerAccount"
_TAG_CUST_SERVICE_LOCATION = f"{{{_CUST_NS}}}ServiceLocation"
_TAG_CUST_ORGANISATION = f"{{{_CUST_NS}}}Organisation"
_TAG_CUST_ORGANISATION_NAME = f"{{{_CUST_NS}}}organisationName"
_TAG_CUST_ACCOUNT_ID = f"{{{_CUST_NS}}}accountId"
_TAG_CUST_MAIN_ADDRESS = f"{{{_CUST_NS}}}mainAddress"
_TAG_CUST_STREET_DETAIL = f"{{{_CUST_NS}}}streetDetail"
_TAG_CUST_TOWN_DETAIL = f"{{{_CUST_NS}}}townDetail"
_TAG_CUST_NUMBER = f"{{{_CUST_NS}}}number"
_TAG_CUST_NAME = f"{{{_CUST_NS}}}name"
_TAG_CUST_ADDRESS_GENERAL = f"{{{_CUST_NS}}}addressGeneral"
_TAG_CUST_STATE_OR_PROVINCE = f"{{{_CUST_NS}}}stateOrProvince"
_TAG_CUST_POSTAL_CODE = f"{{{_CUST_NS}}}postalCode"


# Intermediate types — accumulated during iterparse and resolved into the public api.py
# dataclasses after the whole feed has been walked. Kept module-private.


@dataclass(slots=True)
class _RawUsagePoint:
    usage_point_id: str
    kind: int | None = None


@dataclass(slots=True)
class _RawMeterReading:
    meter_reading_id: str
    usage_point_id: str | None = None
    reading_type_id: str | None = None


@dataclass(slots=True)
class _RawReadingType:
    reading_type_id: str
    accumulation_behaviour: int | None = None
    commodity: int | None = None
    currency: int | None = None
    flow_direction: int | None = None
    interval_length_seconds: int = 0
    power_of_ten_multiplier: int = 0
    uom: int | None = None


@dataclass(slots=True)
class _RawIntervalBlock:
    meter_reading_id: str | None
    readings: list[UsageReading] = field(default_factory=list)


@dataclass(slots=True)
class _RawUsageSummary:
    """A UsageSummary entry pinned to its parent UsagePoint via the `related` link."""

    usage_point_id: str | None
    summary: BillingSummary


def parse_usage_feed(
    source: IO[bytes] | bytes,
    *,
    invert_usage_if_positive_multiplier: bool = False,
    invert_cost_if_positive_multiplier: bool = False,
    interval_cost_in_thousandths: bool = False,
    enbridge_meter_reads: bool = False,
) -> tuple[datetime | None, list[UsagePoint]]:
    """Parse an ESPI usage Atom feed.

    Accepts either a file-like object opened in binary mode or a raw `bytes` buffer (as
    returned from `aiohttp.ClientResponse.read()`). Returns ``(updated_at, usage_points)``
    where ``updated_at`` is the feed-level ``<updated>`` instant and ``usage_points`` is the
    assembled domain tree. Empty ``usage_points`` is a valid result — it means the feed had
    no UsagePoint entries (the test-lab default before they seed your account).

    The two ``invert_*`` flags correct a custodian that sends ``powerOfTenMultiplier`` with the
    wrong sign on its ReadingTypes (usage) or its UsageSummary cost lines (cost) — see
    [_power_of_ten]. ``interval_cost_in_thousandths`` reads IntervalReading ``<cost>`` in 1/1,000
    of the currency rather than 1/100,000. ``enbridge_meter_reads`` reads the meter's register off
    each UsageSummary's detail lines ([_parse_meter_reads]). All four come from the server's quirks
    of the same names, never decided here.
    """
    # iterparse wants a stream, not a bytes literal — wrap if needed.
    stream = io.BytesIO(source) if isinstance(source, bytes) else source

    feed_updated: datetime | None = None
    raw_usage_points: dict[str, _RawUsagePoint] = {}
    raw_meter_readings: dict[str, _RawMeterReading] = {}
    raw_reading_types: dict[str, _RawReadingType] = {}
    raw_interval_blocks: list[_RawIntervalBlock] = []
    raw_summaries: list[_RawUsageSummary] = []

    # How many <entry> elements we're currently inside. Atom entries don't nest, so this is
    # really a boolean — but tracking it as a depth keeps the increment and decrement symmetric
    # around the start/end pair, which is what makes the feed-level test below hold no matter
    # where in the feed the element sits.
    entry_depth = 0

    # Both start and end events, deliberately. `<updated>` appears BOTH at feed level and on every
    # entry, and the two are told apart only by whether we're inside an entry at the time. With
    # end events alone there is no way to know: a child's end fires before its parent's, so the
    # first entry's own `<updated>` closed while the "have we reached an entry yet" flag was still
    # unset and silently overwrote the feed's. For Burlington that meant `UsageResponse.updated`
    # reported its UsagePoint's 2004-06-18 in place of the real feed timestamp, which reads as a
    # dead feed in diagnostics and cost one bug reporter a day of investigation (issues/42).
    # The extra start events cost one string compare each next to a parse that is already
    # allocating a dataclass per reading.
    for event, elem in _safe_iterparse(stream, events=("start", "end")):
        if event == "start":
            if elem.tag == _TAG_ENTRY:
                entry_depth += 1
            continue
        if elem.tag == _TAG_UPDATED and entry_depth == 0:
            feed_updated = _parse_iso(elem.text)
            elem.clear()
        elif elem.tag == _TAG_ENTRY:
            entry_depth -= 1
            _classify_entry(
                elem,
                raw_usage_points,
                raw_meter_readings,
                raw_reading_types,
                raw_interval_blocks,
                raw_summaries,
                invert_usage=invert_usage_if_positive_multiplier,
                invert_cost=invert_cost_if_positive_multiplier,
                interval_cost_scale=(
                    _THOUSANDTHS_COST_SCALE if interval_cost_in_thousandths else _ESPI_COST_SCALE
                ),
                enbridge_meter_reads=enbridge_meter_reads,
            )
            elem.clear()

    return feed_updated, _assemble(
        raw_usage_points,
        raw_meter_readings,
        raw_reading_types,
        raw_interval_blocks,
        raw_summaries,
    )


# ---------------------------------------------------------------------------------------
# Customer-data feed parsing — a small RetailCustomer feed carrying the account number and
# service address, used only to label the config entry. Independent of the usage parser.
# ---------------------------------------------------------------------------------------


def parse_customer_feed(source: IO[bytes] | bytes) -> CustomerInfo | None:
    """Parse an ESPI RetailCustomer (customer-data) Atom feed into a [CustomerInfo].

    Extracts the first account id (``CustomerAccount/accountId``), the first service address
    (``ServiceLocation/mainAddress``), and the customer/organisation name (``Customer``) — the
    identifying bits used to distinguish two accounts at the same utility. Returns None when the
    feed carried none of these (nothing recognizable to label with).
    """
    stream = io.BytesIO(source) if isinstance(source, bytes) else source

    account_id: str | None = None
    service_address: str | None = None
    customer_name: str | None = None

    for _event, elem in _safe_iterparse(stream, events=("end",)):
        if elem.tag != _TAG_ENTRY:
            continue
        payload = _entry_payload(elem)
        if payload is not None:
            if payload.tag == _TAG_CUST_ACCOUNT and account_id is None:
                account_id = _clean(payload.findtext(_TAG_CUST_ACCOUNT_ID))
            elif payload.tag == _TAG_CUST_SERVICE_LOCATION and service_address is None:
                service_address = _format_address(payload.find(_TAG_CUST_MAIN_ADDRESS))
            elif payload.tag == _TAG_CUST_CUSTOMER and customer_name is None:
                customer_name = _customer_name(payload)
        elem.clear()

    if account_id is None and service_address is None and customer_name is None:
        return None
    return CustomerInfo(
        account_id=account_id,
        service_address=service_address,
        customer_name=customer_name,
    )


def _entry_payload(entry: ET.Element) -> ET.Element | None:
    """The first child of an Atom ``<content>`` wrapper — the typed ESPI payload, or None."""
    content = entry.find(f"{{{_ATOM_NS}}}content")
    if content is None:
        return None
    return next(iter(content), None)


def _customer_name(customer: ET.Element) -> str | None:
    """Organisation name from a `<cust:Customer>` payload, if it carries one."""
    org = customer.find(_TAG_CUST_ORGANISATION)
    if org is None:
        return None
    return _clean(org.findtext(_TAG_CUST_ORGANISATION_NAME))


def _format_address(address: ET.Element | None) -> str | None:
    """Format a `<cust:mainAddress>` (or similar) element into a one-line address string.

    Joins street ("123 EXAMPLE ST"), town+province ("BURLINGTON ON") and postal code with
    commas, skipping any part that's absent — e.g. ``"123 EXAMPLE ST, BURLINGTON ON, L0L 0L0"``.
    """
    if address is None:
        return None
    parts: list[str] = []
    street = _street_line(address.find(_TAG_CUST_STREET_DETAIL))
    if street:
        parts.append(street)
    town = address.find(_TAG_CUST_TOWN_DETAIL)
    if town is not None:
        town_line = " ".join(
            p
            for p in (
                _clean(town.findtext(_TAG_CUST_NAME)),
                _clean(town.findtext(_TAG_CUST_STATE_OR_PROVINCE)),
            )
            if p
        )
        if town_line:
            parts.append(town_line)
    postal = _clean(address.findtext(_TAG_CUST_POSTAL_CODE))
    if postal:
        parts.append(postal)
    return ", ".join(parts) or None


def _street_line(street_detail: ET.Element | None) -> str | None:
    """Street portion of an address: ``<number> <name>`` if present, else ``<addressGeneral>``."""
    if street_detail is None:
        return None
    number = _clean(street_detail.findtext(_TAG_CUST_NUMBER))
    name = _clean(street_detail.findtext(_TAG_CUST_NAME))
    numbered = " ".join(p for p in (number, name) if p)
    if numbered:
        return numbered
    return _clean(street_detail.findtext(_TAG_CUST_ADDRESS_GENERAL))


def _clean(text: str | None) -> str | None:
    """Whitespace-collapse a text value; return None when it's absent or blank."""
    if text is None:
        return None
    collapsed = " ".join(text.split())
    return collapsed or None


# ---------------------------------------------------------------------------------------
# Entry classification — figure out which ESPI payload type this entry is and stash the
# raw shape. Cross-entry link resolution happens later in _assemble().
# ---------------------------------------------------------------------------------------


def _classify_entry(
    entry: ET.Element,
    usage_points: dict[str, _RawUsagePoint],
    meter_readings: dict[str, _RawMeterReading],
    reading_types: dict[str, _RawReadingType],
    interval_blocks: list[_RawIntervalBlock],
    summaries: list[_RawUsageSummary],
    *,
    invert_usage: bool = False,
    invert_cost: bool = False,
    interval_cost_scale: float = _ESPI_COST_SCALE,
    enbridge_meter_reads: bool = False,
) -> None:
    # Atom content wrapper → first child tells us the payload type.
    content = entry.find(f"{{{_ATOM_NS}}}content")
    if content is None:
        return
    payload = next(iter(content), None)
    if payload is None:
        return
    self_link = _link(entry, rel="self")

    if payload.tag == _TAG_USAGE_POINT:
        up_id = _id_from(self_link, "UsagePoint")
        if up_id is None:
            return
        usage_points[up_id] = _RawUsagePoint(
            usage_point_id=up_id,
            kind=_child_int(payload, _TAG_SERVICE_CATEGORY, _TAG_KIND),
        )
    elif payload.tag == _TAG_METER_READING:
        mr_id = _id_from(self_link, "MeterReading")
        if mr_id is None:
            return
        meter_readings[mr_id] = _RawMeterReading(
            meter_reading_id=mr_id,
            # savagedata nests resources in the URL path
            # (.../UsagePoint/{up}/MeterReading/{mr}) and omits the flat rel="related"
            # espi-entry/UsagePoint link, so derive the parent UsagePoint from the self href first;
            # fall back to the related link for custodians (Burlington) using flat resources.
            usage_point_id=(
                _id_from(self_link, "UsagePoint")
                or _related_id(entry, "espi-entry/UsagePoint", "UsagePoint")
            ),
            reading_type_id=_related_id(entry, "espi-entry/ReadingType", "ReadingType"),
        )
    elif payload.tag == _TAG_INTERVAL_BLOCK:
        # UtilityAPI (Eversource MA) links up to the flat IntervalBlock collection.
        # In that case only the related MeterReading link identifies the parent.
        mr_id = _id_from(_link(entry, rel="up"), "MeterReading") or _related_id(
            entry, "espi-entry/MeterReading", "MeterReading"
        )
        interval_blocks.append(
            _RawIntervalBlock(
                meter_reading_id=mr_id,
                readings=list(_parse_interval_readings(payload, interval_cost_scale)),
            )
        )
    elif payload.tag == _TAG_READING_TYPE:
        rt_id = _id_from(self_link, "ReadingType")
        if rt_id is None:
            return
        interval_len = _int_text(payload.find(_TAG_INTERVAL_LEN)) or 0
        reading_types[rt_id] = _RawReadingType(
            reading_type_id=rt_id,
            accumulation_behaviour=_int_text(payload.find(_TAG_ACCUM)),
            commodity=_int_text(payload.find(_TAG_COMMODITY)),
            currency=_int_text(payload.find(_TAG_CURRENCY)),
            flow_direction=_int_text(payload.find(_TAG_FLOW)),
            interval_length_seconds=interval_len,
            power_of_ten_multiplier=(
                _power_of_ten(payload.find(_TAG_POW10), invert_if_positive=invert_usage) or 0
            ),
            uom=_int_text(payload.find(_TAG_UOM)),
        )
    elif payload.tag == _TAG_USAGE_SUMMARY:
        # Pin to parent via "related" link, since UsageSummary doesn't appear in the
        # UsagePoint's own link tree.
        up_id_from_related = _related_id(entry, "espi-entry/UsagePoint", "UsagePoint")
        summary = _parse_usage_summary(
            payload, invert_cost=invert_cost, meter_reads=enbridge_meter_reads
        )
        if summary is not None:
            summaries.append(_RawUsageSummary(usage_point_id=up_id_from_related, summary=summary))


def _parse_usage_summary(
    payload: ET.Element, *, invert_cost: bool = False, meter_reads: bool = False
) -> BillingSummary | None:
    """Build a BillingSummary from the inside of a `<content><espi:UsageSummary>` block."""
    billing_period_elem = payload.find(_TAG_BILLING_PERIOD)
    if billing_period_elem is None:
        return None
    start_text = billing_period_elem.findtext(_TAG_START)
    duration_text = billing_period_elem.findtext(_TAG_DURATION)
    if start_text is None or duration_text is None:
        return None
    try:
        start_epoch = int(start_text)
        duration_seconds = int(duration_text)
    except ValueError:
        return None

    # Currency is occasionally surfaced on UsageSummary directly; otherwise the consumer
    # falls back to whatever the linked ReadingType carries.
    currency = _int_text(payload.find(_TAG_CURRENCY))

    detail_elems = payload.findall(_TAG_COST_ADDITIONAL_DETAIL_LAST_PERIOD)
    return BillingSummary(
        billing_period_start=datetime.fromtimestamp(start_epoch, tz=UTC),
        billing_period_duration_seconds=duration_seconds,
        bill_last_period_raw=_int_text(payload.find(_TAG_BILL_LAST_PERIOD)),
        cost_additional_last_period_raw=_int_text(payload.find(_TAG_COST_ADDITIONAL_LAST_PERIOD)),
        cost_details=[_parse_cost_detail(d, invert_cost=invert_cost) for d in detail_elems],
        currency_numeric_code=currency,
        meter_reads=(
            _parse_meter_reads(
                detail_elems,
                _int_text(payload.find(_TAG_QUALITY_OF_READING)),
                invert=invert_cost,
            )
            if meter_reads
            else None
        ),
    )


# Detail-line notes (normalized as [CostDetail.normalized_note]) carrying the meter's register on
# an Enbridge Gas bill. Each line's value sits in its <measurement>, not its <amount>.
_NOTE_PREVIOUS_READ = "previous meter read"
_NOTE_CURRENT_READ = "current meter read"
_NOTE_PREVIOUS_READ_DATE = "billing period - previous read date"
_NOTE_CURRENT_READ_DATE = "billing period - current read date"
_NOTE_BILL_DATE = "bill date"
_NOTE_ADJUSTMENT_FACTOR = "adjustment factor (atmospheric)"
_NOTE_USAGE_UNADJUSTED = "usage (unadjusted)"


def _parse_meter_reads(
    details: list[ET.Element], quality_of_reading: int | None, *, invert: bool
) -> BillMeterReads | None:
    """The meter's register as a bill states it, or None when the bill doesn't carry it whole.

    Values are scaled by their own ``powerOfTenMultiplier``, read under the same sign correction
    as the bill's cost lines ([invert] — Enbridge sends a 32,771 m³ register as ``32771000`` at
    ``3``). Read dates are ``uom`` 27 epoch seconds at UTC midnight, taken as calendar dates.

    A line's ``uom`` says nothing about the register's unit: Enbridge sends 114 on the meter
    reads, the adjustment factor and the day count alike, for a register in cubic metres and one
    in hundreds of cubic feet. The unit is worked out from "Usage (unadjusted)" instead, which is
    always cubic metres ([meter_reads.register_unit]).
    """
    reads: dict[str, list[float]] = {}
    for elem in details:
        note = " ".join((elem.findtext(_TAG_NOTE) or "").lower().split())
        measurement = elem.find(_TAG_MEASUREMENT)
        if measurement is None:
            continue
        raw = _int_text(measurement.find(_TAG_VALUE))
        if raw is None:
            continue
        power = _power_of_ten(measurement.find(_TAG_POW10), invert_if_positive=invert) or 0
        reads.setdefault(note, []).append(raw * 10.0**power)

    def read_date(note: str) -> date | None:
        values = reads.get(note)
        return datetime.fromtimestamp(values[0], tz=UTC).date() if values else None

    previous_date = read_date(_NOTE_PREVIOUS_READ_DATE)
    current_date = read_date(_NOTE_CURRENT_READ_DATE)
    current_reads = tuple(reads.get(_NOTE_CURRENT_READ, ()))
    factor = reads.get(_NOTE_ADJUSTMENT_FACTOR)
    if previous_date is None or current_date is None or not current_reads or not factor:
        return None
    usage_unadjusted = reads.get(_NOTE_USAGE_UNADJUSTED)
    return BillMeterReads(
        bill_date=read_date(_NOTE_BILL_DATE),
        previous_read_date=previous_date,
        current_read_date=current_date,
        previous_reads=tuple(reads.get(_NOTE_PREVIOUS_READ, ())),
        current_reads=current_reads,
        adjustment_factor=factor[0],
        quality_of_reading=quality_of_reading,
        usage_unadjusted=usage_unadjusted[0] if usage_unadjusted else None,
    )


def _parse_cost_detail(elem: ET.Element, *, invert_cost: bool = False) -> CostDetail:
    """One <espi:costAdditionalDetailLastPeriod> → CostDetail.

    savagedata/Elexicon feeds nest a ``<measurement><powerOfTenMultiplier>`` that scales the
    line's ``<amount>`` (Delivery at -6, TOU peaks at -3, …); Burlington-style feeds omit it
    and use bare 1/100,000 amounts. Capture the multiplier when present so [CostDetail.amount]
    scales correctly and [BillingSummary.total_cost] can tell the two encodings apart.

    Only a currency measurement (uom 80) scales the amount. UtilityAPI (El Paso Electric) attaches
    the line's billed *quantity* as a kWh measurement beside a bare 1/100,000 amount, and taking
    that multiplier as the amount's scale prices a day's usage in the hundreds of thousands of
    dollars (open-green-button issues/99).
    """
    measurement = elem.find(_TAG_MEASUREMENT)
    measurement_uom = _int_text(measurement.find(_TAG_UOM)) if measurement is not None else None
    amount_power_of_ten = (
        _power_of_ten(measurement.find(_TAG_POW10), invert_if_positive=invert_cost)
        if measurement is not None and measurement_uom == UOM_CURRENCY
        else None
    )
    return CostDetail(
        amount_raw=_int_text(elem.find(_TAG_AMOUNT)) or 0,
        note=elem.findtext(_TAG_NOTE),
        item_kind=_int_text(elem.find(_TAG_ITEM_KIND)),
        unit_cost_raw=_int_text(elem.find(_TAG_UNIT_COST)),
        amount_power_of_ten=amount_power_of_ten,
        measurement_uom=measurement_uom,
    )


def _parse_interval_readings(block: ET.Element, cost_scale: float = _ESPI_COST_SCALE):
    """Yield UsageReading objects from an IntervalBlock, ``<cost>`` divided by [cost_scale]."""
    for r in block.findall(_TAG_INTERVAL_READING):
        time_period = r.find(_TAG_TIME_PERIOD)
        if time_period is None:
            continue
        start_text = time_period.findtext(_TAG_START)
        duration_text = time_period.findtext(_TAG_DURATION)
        value_text = r.findtext(_TAG_VALUE)
        if start_text is None or duration_text is None or value_text is None:
            continue
        try:
            start_epoch = int(start_text)
            duration_seconds = int(duration_text)
            value = float(value_text)
        except (TypeError, ValueError):
            continue
        yield UsageReading(
            start=datetime.fromtimestamp(start_epoch, tz=UTC),
            duration_seconds=duration_seconds,
            value=value,
            cost=_cost_amount(r.findtext(_TAG_COST), cost_scale),
        )


def _cost_amount(text: str | None, scale: float = _ESPI_COST_SCALE) -> float | None:
    """Per-interval `<cost>` (ESPI 1/100,000 currency units, unless [scale] says otherwise) →
    float currency amount, or None."""
    if text is None:
        return None
    try:
        return int(text) / scale
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------
# Cross-entry assembly — collapse the link graph into UsagePoint → MeterReadingSeries trees.
# ---------------------------------------------------------------------------------------


def _assemble(
    raw_usage_points: dict[str, _RawUsagePoint],
    raw_meter_readings: dict[str, _RawMeterReading],
    raw_reading_types: dict[str, _RawReadingType],
    raw_interval_blocks: list[_RawIntervalBlock],
    raw_summaries: list[_RawUsageSummary],
) -> list[UsagePoint]:
    # Group IntervalBlocks by their parent MeterReading id.
    blocks_by_mr: dict[str, list[_RawIntervalBlock]] = {}
    for block in raw_interval_blocks:
        if block.meter_reading_id is None:
            continue
        blocks_by_mr.setdefault(block.meter_reading_id, []).append(block)

    # Group billing summaries by their parent UsagePoint id (resolved from the "related" link).
    summaries_by_up: dict[str, list[BillingSummary]] = {}
    for raw_summary in raw_summaries:
        if raw_summary.usage_point_id is None:
            continue
        summaries_by_up.setdefault(raw_summary.usage_point_id, []).append(raw_summary.summary)

    # The currency on a UsageSummary occasionally falls back to the ReadingType's currency
    # — pre-compute the first non-null currency we see per UsagePoint so we can fill it in.
    currency_by_up: dict[str, int | None] = {}
    for raw_mr in raw_meter_readings.values():
        up_id = raw_mr.usage_point_id
        if up_id is None or up_id in currency_by_up:
            continue
        rt = raw_reading_types.get(raw_mr.reading_type_id or "")
        if rt and rt.currency is not None:
            currency_by_up[up_id] = rt.currency

    out: list[UsagePoint] = []
    for up_id, raw_up in raw_usage_points.items():
        series: list[MeterReadingSeries] = []
        for mr_id, raw_mr in raw_meter_readings.items():
            if raw_mr.usage_point_id != up_id:
                continue
            rt = raw_reading_types.get(raw_mr.reading_type_id or "")
            scale = 10 ** (rt.power_of_ten_multiplier if rt else 0)
            readings = [
                UsageReading(
                    start=r.start,
                    duration_seconds=r.duration_seconds,
                    value=r.value * scale,
                    cost=r.cost,
                )
                for block in blocks_by_mr.get(mr_id, [])
                for r in block.readings
            ]
            readings.sort(key=lambda r: r.start)
            reading_type = _normalize_reading_type(rt)
            one = MeterReadingSeries(
                meter_reading_id=mr_id, reading_type=reading_type, readings=readings
            )
            _warn_if_cost_looks_scaled(one)
            series.append(one)
        # Fill in the parent UsagePoint's currency on each summary that didn't carry one of
        # its own.
        fallback_currency = currency_by_up.get(up_id)
        summaries = [
            _with_currency_default(s, fallback_currency) for s in summaries_by_up.get(up_id, [])
        ]
        summaries.sort(key=lambda s: s.billing_period_start)
        out.append(
            UsagePoint(
                usage_point_id=up_id,
                service_kind=_service_kind(raw_up.kind),
                series=series,
                summaries=summaries,
            )
        )
    return out


def _warn_if_cost_looks_scaled(series: MeterReadingSeries) -> None:
    """Warn when a series' interval cost prices its energy below any real tariff.

    That's the signature of a custodian reporting ``<cost>`` in another scale than the one we read
    it in — Alectra's 1/1,000 before the server's ``intervalCostInThousandths`` quirk (issue #33).
    Only a hint for the maintainers: the scale is never changed here, because a guess that misfires
    would silently restate someone's cost. Judged on [MeterReadingSeries.implied_price_per_kwh],
    so a few free or credited hours can't trip it. An all-free series (Milton's register
    placeholder) prices at zero and is left alone.
    """
    price = series.implied_price_per_kwh
    if price is None or not 0 < price < _IMPLAUSIBLE_PRICE_PER_KWH:
        return
    if series.meter_reading_id in _WARNED_COST_SCALE:
        return
    _WARNED_COST_SCALE.add(series.meter_reading_id)
    _LOGGER.warning(
        "MeterReading %s prices its energy at %.4f per kWh, far below any real tariff — its "
        "utility probably reports interval <cost> in a non-standard scale and needs a server "
        "quirk. Please report this at "
        "https://github.com/rocketraman/open-green-button-homeassistant/issues",
        series.meter_reading_id,
        price,
    )


def _with_currency_default(s: BillingSummary, fallback: int | None) -> BillingSummary:
    if s.currency_numeric_code is not None or fallback is None:
        return s
    return replace(s, currency_numeric_code=fallback)


def _normalize_reading_type(rt: _RawReadingType | None) -> NormalizedReadingType:
    """ESPI integer codes → string enum names. Mirrors the Kotlin reference parser's mapping.

    Defaults preserve the shape when a MeterReading has no linked ReadingType (which
    happens with mocked / partial feeds) so the downstream stats writer can still skip
    cleanly via its `unit_of_measure` lookup.
    """
    if rt is None:
        return NormalizedReadingType(
            commodity="OTHER",
            flow_direction="OTHER",
            accumulation_behaviour="OTHER",
            interval_length_seconds=0,
            unit_of_measure="OTHER",
            unit_of_measure_symbol="?",
            power_of_ten_multiplier=0,
            currency_numeric_code=None,
        )
    uom_name, uom_symbol = _uom(rt.uom)
    return NormalizedReadingType(
        commodity=_commodity(rt.commodity),
        flow_direction=_flow_direction(rt.flow_direction),
        accumulation_behaviour=_accumulation(rt.accumulation_behaviour),
        interval_length_seconds=rt.interval_length_seconds,
        unit_of_measure=uom_name,
        unit_of_measure_symbol=uom_symbol,
        power_of_ten_multiplier=rt.power_of_ten_multiplier,
        currency_numeric_code=rt.currency,
    )


# ---------------------------------------------------------------------------------------
# ESPI code → enum-string mappers. Integer literals are the NAESB ESPI spec; suppressing
# the "magic number" lint is reasonable here because *they are* the magic.
# ---------------------------------------------------------------------------------------


# NOTE: each lookup uses `if kind is None else kind` rather than the seductive `kind or -1`
# — ESPI's electricity code IS zero (and so is uom=0 for currency-only ReadingTypes), so the
# truthy-zero trap silently routes them to "UNKNOWN" / "OTHER".


def _service_kind(kind: int | None) -> str:
    # NAESB ESPI ServiceKind. NOTE: 5 is refuse — this map previously had it as COLD.
    return {
        0: "ELECTRICITY",
        1: "GAS",
        2: "WATER",
        4: "HEAT",
        5: "REFUSE",
        6: "SEWERAGE",
    }.get(-1 if kind is None else kind, "UNKNOWN")


def _commodity(c: int | None) -> str:
    # NAESB ESPI CommodityKind. Only the commodities [statistics] gives a statistic series to;
    # everything else (0 = not applicable, steam, emissions, ...) is "OTHER", and the series
    # falls back to its UsagePoint's ServiceCategory to decide what it measures.
    return {
        1: "ELECTRICITY_SECONDARY_METERED",
        2: "ELECTRICITY_PRIMARY_METERED",
        7: "NATURAL_GAS",
        8: "PROPANE",
        9: "WATER",
        14: "NONPOTABLE_WATER",
        26: "ELECTRICITY_TRANSMISSION_METERED",
    }.get(-1 if c is None else c, "OTHER")


def _flow_direction(f: int | None) -> str:
    # Codes per NAESB ESPI FlowDirectionKind (espi.xsd <xs:appinfo>): 1=forward, 4=net (forward −
    # reverse), 19=reverse, 20=total (forward + reverse). NOTE: 4/net and 20/total were previously
    # swapped here, so a "net" register showed as "Total" (and vice versa).
    return {1: "FORWARD", 4: "NET", 19: "REVERSE", 20: "TOTAL"}.get(-1 if f is None else f, "OTHER")


def _accumulation(a: int | None) -> str:
    # Full NAESB ESPI AccumulationKind. Completeness matters here, unlike the other mappers:
    # [statistics] decides whether a series is per-interval consumption or a cumulative meter
    # register by *name*, so a cumulative code left falling through to "OTHER" would be summed
    # into the consumption statistic as if it were a delta (see issue #6). NOTE: 11 is
    # instantaneous and 12 is latchingQuantity — this map previously had 12 as INSTANTANEOUS.
    return {
        0: "NONE",
        1: "BULK_QUANTITY",
        2: "CONTINUOUS_CUMULATIVE",
        3: "CUMULATIVE",
        4: "DELTA_DATA",
        6: "INDICATING",
        9: "SUMMATION",
        10: "TIME_OF_USE",
        11: "INSTANTANEOUS",
        12: "LATCHING_QUANTITY",
        13: "BOUNDED_QUANTITY",
    }.get(-1 if a is None else a, "OTHER")


def _uom(u: int | None) -> tuple[str, str]:
    # NAESB ESPI UnitSymbolKind (espi.xsd). NOTE: 119 is cubic FEET — this map previously had it
    # as CUBIC_METERS, which is 42. The weather-compensated and uncompensated variants of a gas
    # volume are folded onto the plain unit: they say how the meter arrived at the number, not
    # what the number is a quantity of.
    return {
        31: ("JOULES", "J"),
        38: ("WATTS", "W"),
        42: ("CUBIC_METERS", "m³"),
        72: ("WATT_HOURS", "Wh"),
        119: ("CUBIC_FEET", "ft³"),
        120: ("CUBIC_FEET", "ft³"),
        128: ("US_GALLONS", "gal"),
        130: ("IMPERIAL_GALLONS", "imp gal"),
        132: ("BTU", "BTU"),
        134: ("LITRES", "L"),
        156: ("LITRES", "L"),
        157: ("LITRES", "L"),
        166: ("CUBIC_METERS", "m³"),
        167: ("CUBIC_METERS", "m³"),
        169: ("THERMS", "thm"),
    }.get(-1 if u is None else u, ("OTHER", "?"))


# ---------------------------------------------------------------------------------------
# Atom link / element helpers.
# ---------------------------------------------------------------------------------------


def _link(entry: ET.Element, rel: str) -> str | None:
    for link in entry.findall(_TAG_LINK):
        if link.get("rel") == rel:
            return link.get("href")
    return None


def _related_id(entry: ET.Element, link_type: str, segment: str) -> str | None:
    for link in entry.findall(_TAG_LINK):
        if link.get("rel") == "related" and link.get("type") == link_type:
            return _id_from(link.get("href"), segment)
    return None


def _id_from(url: str | None, segment: str) -> str | None:
    """Extract the path component immediately following ``/<segment>/`` in ``url``.

    ESPI URLs follow ``.../resource/<Type>/<id>`` or
    ``.../resource/Parent/<pId>/<Type>/<cId>`` — pulling the trailing id by string match is
    stable across vendors because the resource hierarchy is fixed by the spec.
    """
    if url is None:
        return None
    marker = f"/{segment}/"
    idx = url.find(marker)
    if idx < 0:
        return None
    after = url[idx + len(marker) :]
    end = after.find("/")
    return after if end < 0 else after[:end]


def _child_int(parent: ET.Element, *path: str) -> int | None:
    cur: ET.Element | None = parent
    for tag in path:
        if cur is None:
            return None
        cur = cur.find(tag)
    return _int_text(cur)


def _power_of_ten(elem: ET.Element | None, *, invert_if_positive: bool) -> int | None:
    """A ``powerOfTenMultiplier``, corrected when the custodian sends it with the wrong sign.

    ESPI's real quantity is value × 10^n. Enbridge Gas scales the raw value UP instead and puts
    the scale in n with the sign flipped — a 538 m³ month is ``538000`` at ``3``, a $35.03 bill
    ``35030`` at ``3`` — so ``invert_if_positive`` reads a positive n as −n and leaves the rest.
    That stays right if the custodian fixes its feed (sending ``-3``) before the server's quirk is
    switched off; the one thing it gets wrong is a genuinely positive multiplier, which no feed
    with the quirk sends.
    """
    n = _int_text(elem)
    return -n if invert_if_positive and n is not None and n > 0 else n


def _int_text(elem: ET.Element | None) -> int | None:
    if elem is None or elem.text is None:
        return None
    try:
        return int(elem.text.strip())
    except ValueError:
        return None


def _parse_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
