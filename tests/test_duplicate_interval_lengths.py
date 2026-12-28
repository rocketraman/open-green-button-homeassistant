"""One consumption published as a 15-minute and an hourly series (LG&E, issue #47)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from homeassistant.core import CoreState
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.greenbutton.api import OpenGbApi, UsageReading
from custom_components.greenbutton.const import (
    CONF_APPLIED_QUIRKS,
    CONF_IMPORT_LOGIC_REVISION,
    IMPORT_LOGIC_REVISION,
    QUIRK_DUPLICATE_INTERVAL_LENGTHS,
)
from custom_components.greenbutton.coordinator import GreenButtonCoordinator
from custom_components.greenbutton.statistics import (
    _hourly_totals,
    import_usage_statistics,
    response_has_duplicate_interval_lengths,
    statistic_id_for_series,
)

from .const import PROXY_USAGE_URL, SERVER_BASE_URL
from .test_coordinator import _api_returning, _entry, _migration_patches, _stamp
from .test_statistics import _add_usage_rows, _one_usage_point, _series, _usage_deltas

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

    from custom_components.greenbutton.api import MeterReadingSeries, UsageResponse

_T0 = datetime(2026, 11, 28, tzinfo=UTC)
_H = timedelta(hours=1)
_QUARTER = timedelta(minutes=15)
_FORWARD = statistic_id_for_series("01TESTENTRY", "up1", "FORWARD")
_REVERSE = statistic_id_for_series("01TESTENTRY", "up1", "REVERSE")


def _kwh(*hours: int) -> list[float]:
    """The true usage of each hour, different in every one so a wrong hour shows."""
    return [round(1 + h / 10, 3) for h in hours]


def _quarters(
    hours: range, *, missing: tuple[tuple[int, int], ...] = (), flow: str = "FORWARD", mr: str = "q"
) -> MeterReadingSeries:
    readings = [
        UsageReading(_T0 + h * _H + i * _QUARTER, 900, _kwh(h)[0] * 250)
        for h in hours
        for i in range(4)
        if (h, i) not in missing
    ]
    return _series("DELTA_DATA", flow, meter_reading_id=mr, readings=readings)


def _hours(
    hours: range, *, flow: str = "FORWARD", mr: str = "h", duration: int = 3600
) -> MeterReadingSeries:
    readings = [UsageReading(_T0 + h * _H, duration, _kwh(h)[0] * 1000) for h in hours]
    return _series("DELTA_DATA", flow, meter_reading_id=mr, readings=readings)


def _totals(*group: MeterReadingSeries, quirk: bool = True) -> list[float]:
    by_hour, _, _ = _hourly_totals(list(group), duplicate_lengths=quirk)
    return [round(by_hour[hour], 3) for hour in sorted(by_hour)]


def _response(*series: MeterReadingSeries, quirk: bool = True) -> UsageResponse:
    quirks = frozenset({QUIRK_DUPLICATE_INTERVAL_LENGTHS} if quirk else ())
    return replace(_one_usage_point(*series), quirks=quirks)


async def _import(hass: HomeAssistant, response: UsageResponse, *, fresh: bool = False) -> None:
    entry = MagicMock()
    entry.entry_id = "01TESTENTRY"
    entry.data = {}
    await import_usage_statistics(hass, entry, response, "X", fresh=fresh)
    await async_wait_recording_done(hass)


# --- folding to hours ---------------------------------------------------------------------------


@pytest.mark.parametrize("hourly_first", [False, True])
@pytest.mark.parametrize("duration", [3600, 3599])
def test_an_hour_takes_one_length_whatever_the_feed_order(
    duration: int, hourly_first: bool
) -> None:
    group = [_quarters(range(4)), _hours(range(4), duration=duration)]
    if hourly_first:
        group.reverse()
    by_hour, covered, measured = _hourly_totals(group, duplicate_lengths=True)
    assert [round(by_hour[h], 3) for h in sorted(by_hour)] == _kwh(0, 1, 2, 3)
    assert set(covered.values()) == {3600}
    assert measured == set(by_hour)


def test_without_the_quirk_series_of_different_length_still_add() -> None:
    """Two channels metered at different lengths look the same, and those do add up."""
    group = (_quarters(range(4)), _hours(range(4)))
    assert _totals(*group, quirk=False) == [2 * v for v in _kwh(0, 1, 2, 3)]


def test_an_hour_missing_a_quarter_takes_the_hourly_reading() -> None:
    assert _totals(_quarters(range(4), missing=((2, 1),)), _hours(range(4))) == _kwh(0, 1, 2, 3)


def test_a_repeated_quarter_does_not_make_up_for_a_missing_one() -> None:
    """The first half hour, sent in two MeterReadings, isn't a whole hour of quarters."""
    half = [UsageReading(_T0, 900, 100.0), UsageReading(_T0 + _QUARTER, 900, 300.0)]
    group = [
        _series("DELTA_DATA", meter_reading_id="a", readings=half),
        _series("DELTA_DATA", meter_reading_id="b", readings=half),
        _hours(range(1)),
    ]
    assert _totals(*group) == [1.0]


def test_two_channels_that_each_miss_the_same_quarters_take_their_hourly_readings() -> None:
    gap = ((0, 2), (0, 3))
    channels = [_quarters(range(1), missing=gap, mr=mr) for mr in ("qa", "qb")]
    assert _totals(*channels, _hours(range(1), mr="ha"), _hours(range(1), mr="hb")) == [2.0]


def test_quarters_a_second_short_of_the_hour_still_win_it() -> None:
    """ESPI's inclusive ends leave the last reading a second short; that isn't a gap."""
    quarters = [UsageReading(_T0 + i * _QUARTER, 900 - (i == 3), 300.0) for i in range(4)]
    fine = _series("DELTA_DATA", meter_reading_id="q", readings=quarters)
    assert _totals(fine, _hours(range(1))) == [1.2]


def test_an_hour_only_one_length_reaches_is_kept() -> None:
    assert _totals(_quarters(range(2)), _hours(range(2, 4))) == _kwh(0, 1, 2, 3)


def test_series_of_the_same_length_still_add_under_the_quirk() -> None:
    doubled = [2 * v for v in _kwh(0, 1, 2, 3)]
    r = range(4)
    assert _totals(_hours(r, mr="a"), _hours(r, mr="b")) == doubled
    assert _totals(_hours(r, mr="a"), _hours(r, mr="b", duration=3599)) == doubled
    # Two 15-minute channels, each published hourly as well.
    assert _totals(_quarters(r, mr="a"), _quarters(r, mr="b"), _hours(r), _hours(r)) == doubled


# --- importing ----------------------------------------------------------------------------------


async def test_import_counts_each_hour_once_only_under_the_quirk(hass: HomeAssistant) -> None:
    series = [
        *(_quarters(range(4)), _hours(range(4))),
        *(_quarters(range(4), flow="REVERSE", mr="qr"), _hours(range(4), flow="REVERSE", mr="hr")),
    ]
    await _import(hass, _response(*series), fresh=True)
    assert await _usage_deltas(hass, _FORWARD, _T0) == _kwh(0, 1, 2, 3)
    assert await _usage_deltas(hass, _REVERSE, _T0) == _kwh(0, 1, 2, 3)

    await _import(hass, _response(*series, quirk=False), fresh=True)
    assert await _usage_deltas(hass, _FORWARD, _T0) == [2 * v for v in _kwh(0, 1, 2, 3)]


async def test_a_partial_last_hour_is_completed_by_the_next_poll(hass: HomeAssistant) -> None:
    """LG&E's 15-minute series runs into an hour its hourly one hasn't reached."""
    await _import(hass, _response(_quarters(range(4), missing=((3, 2), (3, 3))), _hours(range(3))))
    assert await _usage_deltas(hass, _FORWARD, _T0) == _kwh(0, 1, 2)
    await _import(hass, _response(_quarters(range(2, 6)), _hours(range(2, 6))))
    assert await _usage_deltas(hass, _FORWARD, _T0) == _kwh(0, 1, 2, 3, 4, 5)


async def test_a_window_opening_mid_hour_leaves_the_stored_hour_alone(hass: HomeAssistant) -> None:
    await _import(hass, _response(_quarters(range(4)), _hours(range(4))))
    late = _quarters(range(2, 5), missing=((2, 0),))
    await _import(hass, _response(late, _hours(range(3, 5))))
    assert await _usage_deltas(hass, _FORWARD, _T0) == _kwh(0, 1, 2, 3, 4)


_FEED_HEAD = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">
  <updated>2026-11-28T06:00:00Z</updated>
  <entry>
    <link rel="self" href="https://x/UsagePoint/up1"/>
    <content><espi:UsagePoint>
      <espi:ServiceCategory><espi:kind>0</espi:kind></espi:ServiceCategory>
    </espi:UsagePoint></content>
  </entry>"""


def _feed_series(mr: str, seconds: int, hours: int) -> bytes:
    """A MeterReading, its ReadingType and one IntervalBlock of [seconds]-long readings."""
    base = f"https://x/UsagePoint/up1/MeterReading/{mr}"
    start = int(_T0.timestamp())
    per_hour = 3600 // seconds
    readings = "".join(
        f"<espi:IntervalReading><espi:timePeriod><espi:duration>{seconds}</espi:duration>"
        f"<espi:start>{start + i * seconds}</espi:start></espi:timePeriod>"
        f"<espi:value>{round(_kwh(i // per_hour)[0] * 1000 / per_hour)}</espi:value>"
        "</espi:IntervalReading>"
        for i in range(hours * per_hour)
    )
    return f"""
  <entry><link rel="self" href="{base}"/>
    <link rel="related" type="espi-entry/UsagePoint" href="https://x/UsagePoint/up1"/>
    <link rel="related" type="espi-entry/ReadingType" href="https://x/ReadingType/{mr}"/>
    <content><espi:MeterReading/></content></entry>
  <entry><link rel="self" href="https://x/ReadingType/{mr}"/>
    <content><espi:ReadingType>
      <espi:accumulationBehaviour>4</espi:accumulationBehaviour>
      <espi:commodity>1</espi:commodity><espi:flowDirection>1</espi:flowDirection>
      <espi:intervalLength>{seconds}</espi:intervalLength>
      <espi:powerOfTenMultiplier>0</espi:powerOfTenMultiplier><espi:uom>72</espi:uom>
    </espi:ReadingType></content></entry>
  <entry><link rel="self" href="{base}/IntervalBlock/1"/>
    <link rel="up" type="espi-feed/IntervalBlock" href="{base}/IntervalBlock"/>
    <content><espi:IntervalBlock>
      <espi:interval><espi:duration>{hours * 3600}</espi:duration>
        <espi:start>{start}</espi:start></espi:interval>{readings}
    </espi:IntervalBlock></content></entry>""".encode()


@pytest.mark.parametrize("quirk", [True, False])
async def test_the_servers_header_decides_from_feed_to_statistic(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, quirk: bool
) -> None:
    """End to end: the proxy's response, header included, through the parser to the recorder."""
    headers = {"Content-Type": "application/atom+xml"}
    if quirk:
        headers["OpenGB-Quirks"] = "duplicateIntervalLengths"
    feed = _FEED_HEAD + _feed_series("q", 900, 4) + _feed_series("h", 3600, 4) + b"</feed>"
    aioclient_mock.post(PROXY_USAGE_URL, content=feed, headers=headers)
    api = OpenGbApi(session=async_get_clientsession(hass), server_base_url=SERVER_BASE_URL)

    response = await api.fetch_usage("blob_value", "token_value")  # noqa: S106

    assert [len(s.readings) for up in response.usage_points for s in up.series] == [16, 4]
    await _import(hass, response, fresh=True)
    expected = _kwh(0, 1, 2, 3) if quirk else [2 * v for v in _kwh(0, 1, 2, 3)]
    assert await _usage_deltas(hass, _FORWARD, _T0) == expected


# --- repairing stored rows ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stamped_quirks", "revision"),
    [
        # The server starts sending the quirk to an up-to-date integration.
        ([], IMPORT_LOGIC_REVISION),
        # The quirk came first: an older integration recorded it, but still doubled the rows.
        ([QUIRK_DUPLICATE_INTERVAL_LENGTHS], 10),
    ],
)
async def test_doubled_rows_are_rebuilt_whichever_side_updates_first(
    hass: HomeAssistant, stamped_quirks: list[str], revision: int
) -> None:
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, revision)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_APPLIED_QUIRKS: stamped_quirks}
    )
    api = _api_returning(_response(_quarters(range(4)), _hours(range(4))))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, imported = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, imported:
        await coordinator.async_refresh()
        assert coordinator.last_exception is None
        assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full history
        clear_mock.assert_awaited_once_with(hass, entry.entry_id)
        assert entry.data[CONF_APPLIED_QUIRKS] == [QUIRK_DUPLICATE_INTERVAL_LENGTHS]
        assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION

        await coordinator.async_refresh()
        assert api.fetch_usage.await_count == 3  # just the next poll: the repair ran once


async def test_a_rebuild_replaces_doubled_history(hass: HomeAssistant) -> None:
    _add_usage_rows(hass, _T0, [2 * v for v in _kwh(*range(8))])
    await async_wait_recording_done(hass)
    await _import(hass, _response(_quarters(range(8)), _hours(range(8))), fresh=True)
    assert await _usage_deltas(hass, _FORWARD, _T0) == _kwh(*range(8))


def test_the_repair_needs_the_quirk_and_both_lengths() -> None:
    both = (_quarters(range(4)), _hours(range(4)))
    assert response_has_duplicate_interval_lengths(_response(*both)) is True
    assert response_has_duplicate_interval_lengths(_response(*both, quirk=False)) is False
    # One length, or both but never for one hour: this poll can't tell.
    assert response_has_duplicate_interval_lengths(_response(both[0])) is None
    apart = (_quarters(range(2)), _hours(range(2, 4)))
    assert response_has_duplicate_interval_lengths(_response(*apart)) is None
    # 3599 s is an inclusive-end hour, not another length.
    same = (_hours(range(4)), _hours(range(4), mr="b", duration=3599))
    assert response_has_duplicate_interval_lengths(_response(*same)) is None
    # A cumulative register is never imported, so it can't have doubled anything.
    register = replace(
        both[1], reading_type=replace(both[1].reading_type, accumulation_behaviour="BULK_QUANTITY")
    )
    assert response_has_duplicate_interval_lengths(_response(both[0], register)) is None
