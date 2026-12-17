"""Coordinator behaviour tests.

We mock the API client at the boundary (its async methods) and `import_usage_statistics`
so these tests don't need a running recorder — that keeps them fast and the assertions
focused on the lifecycle decisions the coordinator makes (which error → which HA failure
mode, when to persist rotated credentials, etc.).
"""

from __future__ import annotations

import logging
import zoneinfo
from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.greenbutton.api import (
    BillingSummary,
    BillMeterReads,
    CustomerInfo,
    CustomerResponse,
    MeterReadingSeries,
    NewCredentials,
    NormalizedReadingType,
    OpenGbApi,
    OpenGbApiError,
    OpenGbAuthExpiredError,
    OpenGbPermanentError,
    UsagePoint,
    UsageReading,
    UsageResponse,
)
from custom_components.greenbutton.const import (
    CONF_APPLIED_QUIRKS,
    CONF_BILL_READING_MISMATCHES,
    CONF_CUSTOMER_LABEL,
    CONF_ENCRYPTED_REFRESH_BLOB,
    CONF_FINE_READING_USAGE_POINTS,
    CONF_IMPORT_LOGIC_REVISION,
    CONF_INTERVAL_FLOWS,
    CONF_LAST_FETCHED_AT,
    CONF_METER_READ_ANCHORS,
    CONF_PENDING_PUBLISHED_MAX,
    CONF_PENDING_PUBLISHED_MIN,
    CONF_POLL_INTERVAL_SECONDS,
    CONF_PROXY_TOKEN,
    CONF_RECENT_POLLS,
    CONF_USAGE_POINT_CURSORS,
    CONF_UTILITY_ID,
    CONF_UTILITY_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    IMPORT_LOGIC_REVISION,
    INITIAL_FETCH_LOOKBACK,
    POLL_HISTORY_RETENTION,
    QUIRK_ENBRIDGE_METER_READS,
    QUIRK_INVERT_COST_IF_POSITIVE_MULTIPLIER,
    QUIRK_INVERT_USAGE_IF_POSITIVE_MULTIPLIER,
)
from custom_components.greenbutton.coordinator import GreenButtonCoordinator
from custom_components.greenbutton.meter_reads import Mismatch
from custom_components.greenbutton.statistics import UsagePointImport
from custom_components.greenbutton.storage import xml_cache_path

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_UTILITY_ID: "example_utility",
            CONF_UTILITY_NAME: "Example Utility",
            CONF_ENCRYPTED_REFRESH_BLOB: "original_blob",
            CONF_PROXY_TOKEN: "original_token",
            # Mark customer-labeling as already resolved so the shared entry doesn't trigger a
            # (real) fetch_customer during these lifecycle tests. The dedicated customer-label
            # tests use a fresh entry without this key.
            CONF_CUSTOMER_LABEL: "",
        },
    )
    entry.add_to_hass(hass)
    return entry


def _empty_response() -> UsageResponse:
    """A valid-shape UsageResponse with no readings — keeps stats writes trivial in tests."""
    return UsageResponse(updated=None, usage_points=[], new_credentials=None)


def _reading_type() -> NormalizedReadingType:
    return NormalizedReadingType(
        commodity="ELECTRICITY_SECONDARY_METERED",
        flow_direction="FORWARD",
        accumulation_behaviour="DELTA_DATA",
        interval_length_seconds=3600,
        unit_of_measure="WATT_HOURS",
        unit_of_measure_symbol="Wh",
        power_of_ten_multiplier=0,
        currency_numeric_code=124,
    )


def _response_with_readings(*starts: datetime, cost: float | None = None) -> UsageResponse:
    """A UsageResponse carrying one FORWARD series with a reading at each given start."""
    readings = [
        UsageReading(start=s, duration_seconds=3600, value=1000.0, cost=cost) for s in starts
    ]
    series = MeterReadingSeries(
        meter_reading_id="mr1", reading_type=_reading_type(), readings=readings
    )
    up = UsagePoint(usage_point_id="up1", service_kind="electricity", series=[series])
    return UsageResponse(updated=None, usage_points=[up], new_credentials=None)


def _response_with_meters(meters: dict[str, list[datetime]]) -> UsageResponse:
    """A UsageResponse carrying one FORWARD series per named UsagePoint (one meter each)."""
    usage_points = [
        UsagePoint(
            usage_point_id=up_id,
            service_kind="electricity",
            series=[
                MeterReadingSeries(
                    meter_reading_id=f"mr-{up_id}",
                    reading_type=_reading_type(),
                    readings=[
                        UsageReading(start=s, duration_seconds=3600, value=1000.0, cost=None)
                        for s in starts
                    ],
                )
            ],
        )
        for up_id, starts in meters.items()
    ]
    return UsageResponse(updated=None, usage_points=usage_points, new_credentials=None)


async def test_first_refresh_calls_api_and_imports_stats(hass: HomeAssistant) -> None:
    """Happy path: coordinator fetches, then hands the response to the stats importer."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    response = _empty_response()
    api.fetch_usage = AsyncMock(return_value=response)  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ) as import_mock:
        await coordinator.async_refresh()

    # Recorded for diagnostics: when we last asked and how much came back.
    assert [poll["reading_count"] for poll in entry.data[CONF_RECENT_POLLS]] == [
        sum(len(s.readings) for up in coordinator.data.usage_points for s in up.series)
    ]

    # Both window params are always set — sending neither makes the GBA test-lab harness
    # omit IntervalBlocks. On a first refresh (no CONF_LAST_FETCHED_AT), published_min looks
    # back INITIAL_FETCH_LOOKBACK (2 years); published_max is always now + a small buffer.
    api.fetch_usage.assert_awaited_once()
    call = api.fetch_usage.await_args
    assert call.kwargs["encrypted_refresh_blob"] == "original_blob"
    assert call.kwargs["proxy_token"] == "original_token"  # noqa: S105

    from custom_components.greenbutton.const import INITIAL_FETCH_LOOKBACK

    now = datetime.now(UTC)
    expected_min = now - INITIAL_FETCH_LOOKBACK
    # `published_max` is plain `now` — no forward buffer. A future bound never survived the proxy's
    # clamp anyway, and savagedata rejects one outright.
    expected_max = now
    # Tolerate the few seconds of clock drift between the coordinator and the assertion.
    assert abs((call.kwargs["published_min"] - expected_min).total_seconds()) < 60
    assert abs((call.kwargs["published_max"] - expected_max).total_seconds()) < 60
    import_mock.assert_awaited_once()
    call_args = import_mock.await_args
    assert call_args.args[1] is entry
    assert call_args.args[2] is response
    assert call_args.kwargs == {"utility_display_name": "Example Utility"}
    assert coordinator.last_exception is None


async def test_auth_expired_becomes_config_entry_auth_failed(hass: HomeAssistant) -> None:
    """OpenGbAuthExpiredError → ConfigEntryAuthFailed (triggers HA reauth flow).

    Calls the internal update method directly: ``async_config_entry_first_refresh`` enforces
    an entry-state precondition that we don't satisfy in unit tests (we never call
    ``async_setup_entry``), and ``async_refresh`` swallows exceptions into ``last_exception``
    instead of re-raising. The mapping logic lives in ``_async_update_data`` either way.
    """
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(side_effect=OpenGbAuthExpiredError("expired"))  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ) as import_mock,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()
    import_mock.assert_not_awaited()


async def test_generic_api_error_becomes_update_failed(hass: HomeAssistant) -> None:
    """Non-auth API errors → UpdateFailed (HA retries with backoff, no reauth)."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(side_effect=OpenGbApiError("upstream 502"))  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


async def test_rotated_credentials_persisted_on_upstream_error(hass: HomeAssistant) -> None:
    """A post-refresh upstream failure still rotates a one-time refresh token. The coordinator
    must persist the rotated blob (carried on the error) even though it raises UpdateFailed —
    otherwise the retry reuses the burned token and cascades into a spurious reauth.
    """
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbApiError(
            "upstream 502",
            new_credentials=NewCredentials(
                encrypted_refresh_blob="rotated_blob",
                proxy_token="rotated_token",  # noqa: S106
            ),
        ),
    )

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    # The burned token was replaced despite the failed refresh, so the next poll uses the fresh one.
    assert entry.data[CONF_ENCRYPTED_REFRESH_BLOB] == "rotated_blob"
    assert entry.data[CONF_PROXY_TOKEN] == "rotated_token"


async def test_data_pending_raises_repair_issue_and_update_failed(hass: HomeAssistant) -> None:
    """A fresh 202 → UpdateFailed, plus a *warning* repair issue that asks nothing of the user.

    A custodian saying "collecting it now" is working as designed for some utilities — an error
    there is a false alarm that makes a normal mode look like a broken integration. The refresh
    still fails (there's no data to import), but the user-facing surface stays calm.
    """
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.api import OpenGbDataPendingError
    from custom_components.greenbutton.const import BACKGROUND_LOAD_ISSUE_URL

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("data pending (202)"),
    )

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ) as import_mock,
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    import_mock.assert_not_awaited()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}")
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == "background_load_pending"
    assert issue.learn_more_url == BACKGROUND_LOAD_ISSUE_URL
    assert issue.translation_placeholders == {"utility": "Example Utility"}
    coordinator.cancel_pending_retry()


async def test_data_pending_escalates_to_an_error_after_a_day(hass: HomeAssistant) -> None:
    """Once the wait passes PENDING_ESCALATE_AFTER the issue becomes an error worth reporting.

    Same issue_id throughout, so the entry upgrades in place rather than showing two notices.
    """
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.api import OpenGbDataPendingError
    from custom_components.greenbutton.const import CONF_PENDING_SINCE, PENDING_ESCALATE_AFTER

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("data pending (202)"),
    )

    entry = _entry(hass)
    stale = datetime.now(UTC) - PENDING_ESCALATE_AFTER - timedelta(minutes=1)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PENDING_PUBLISHED_MIN: "2024-08-06T20:19:00+00:00",
            CONF_PENDING_PUBLISHED_MAX: "2026-08-06T20:19:00+00:00",
            CONF_PENDING_SINCE: stale.isoformat(),
        },
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_key == "background_load_stuck"
    # Past the deadline we stop the five-minute cadence and let the ordinary poll timer carry it,
    # so a custodian that never delivers isn't polled forever.
    assert coordinator._pending_retry_unsub is None


async def test_data_pending_freezes_the_window_and_retries_replay_it(
    hass: HomeAssistant,
) -> None:
    """After a 202, every retry re-asks with the IDENTICAL window.

    This is the Alectra bug in issues/10. A custodian doing ESPI asynchronous batch delivery
    prepares the dataset under the URL it was asked for, so only an identical request can collect
    it. The ordinary window is computed from `now`, so without the freeze each retry moves both
    bounds, enqueues a fresh job, and gets a fresh 202 — forever.
    """
    from custom_components.greenbutton.api import OpenGbDataPendingError

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("data pending (202)"),
    )

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    # The subscription-level poll, not the collection attempt that follows a 202: only the former
    # is frozen (the collection deliberately reads up to now).
    first = next(
        c.kwargs for c in api.fetch_usage.await_args_list if c.kwargs.get("resource_path") is None
    )
    assert entry.data[CONF_PENDING_PUBLISHED_MIN] == first["published_min"].isoformat()

    # What we sent is what gets frozen, and it is never in the future — the proxy clamps a future
    # `published-max` down to its own `now`, so a forward-dated bound would be rewritten to a fresh
    # instant on every retry, pinning `published-min` while the custodian still sees a brand-new
    # URL each time. See test_a_future_published_max_is_frozen_clamped_to_now.
    frozen_max = datetime.fromisoformat(entry.data[CONF_PENDING_PUBLISHED_MAX])
    assert frozen_max == first["published_max"]
    assert frozen_max <= datetime.now(UTC)

    # Two more retries — wall-clock moves on, so an unfrozen window would differ each time.
    for _ in range(2):
        with (
            patch(
                "custom_components.greenbutton.coordinator.import_usage_statistics",
                new=AsyncMock(return_value={}),
            ),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        retry = [
            c.kwargs
            for c in api.fetch_usage.await_args_list
            if c.kwargs.get("resource_path") is None
        ][-1]
        assert retry["published_min"] == first["published_min"]
        # Identical AND not in the future: the value the proxy forwards is the value we sent.
        assert retry["published_max"] == frozen_max


async def test_data_pending_logs_the_custodian_detail(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 202's forwarded detail reaches the log: INFO on the first, DEBUG on retries.

    Nothing downstream prints the exception — setup logs its own generic line, and HA's
    coordinator only logs UpdateFailed on a success→failure transition, which a 202 before any
    success never produces. Issues/10 went two weeks without the custodian's response headers
    because of exactly that. The affected user's HA log is the only place this detail can be
    collected from, so losing it means losing the investigation.
    """
    from custom_components.greenbutton.api import OpenGbDataPendingError

    detail = "data pending (202) (response-headers: [X-Powered-By: ASP.NET])"
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError(detail),
    )

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        caplog.at_level(logging.DEBUG, logger="custom_components.greenbutton"),
    ):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        # Match the deferral line specifically: the opportunistic batch-collection attempt also
        # fails with this same exception and logs its own (DEBUG) line carrying the same text.
        first_records = [
            r for r in caplog.records if "utility deferred the fetch" in r.getMessage()
        ]
        assert [r.levelno for r in first_records] == [logging.INFO]
        assert detail in first_records[0].getMessage()

        caplog.clear()
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    retry_records = [r for r in caplog.records if "utility deferred the fetch" in r.getMessage()]
    assert [r.levelno for r in retry_records] == [logging.DEBUG]
    coordinator.cancel_pending_retry()


async def test_successful_fetch_clears_the_frozen_pending_window(hass: HomeAssistant) -> None:
    """Once the deferred batch lands, polling returns to a `now`-relative window."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PENDING_PUBLISHED_MIN: "2024-08-06T20:19:00+00:00",
            CONF_PENDING_PUBLISHED_MAX: "2026-08-06T20:19:00+00:00",
        },
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The frozen window was replayed for the fetch that succeeded...
    assert api.fetch_usage.await_args.kwargs["published_min"] == datetime(
        2024, 8, 6, 20, 19, tzinfo=UTC
    )
    # ...and is gone afterwards, so the next poll asks for whatever is new.
    assert CONF_PENDING_PUBLISHED_MIN not in entry.data
    assert CONF_PENDING_PUBLISHED_MAX not in entry.data


async def test_rebuild_ignores_a_frozen_pending_window(hass: HomeAssistant) -> None:
    """A rebuild means "re-fetch everything", not "resume the deferred slice"."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PENDING_PUBLISHED_MIN: "2024-08-06T20:19:00+00:00",
            CONF_PENDING_PUBLISHED_MAX: "2026-08-06T20:19:00+00:00",
        },
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.greenbutton.coordinator.async_clear_statistics_for_entry",
            new=AsyncMock(return_value=[]),
        ),
    ):
        await coordinator.async_rebuild_statistics(publish=False)

    # The full-history window, not the frozen 2024-08-06 one.
    assert api.fetch_usage.await_args.kwargs["published_min"] != datetime(
        2024, 8, 6, 20, 19, tzinfo=UTC
    )


async def test_successful_refresh_clears_background_load_issue(hass: HomeAssistant) -> None:
    """Once a fetch succeeds, any previously-raised background-load issue is cleared."""
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(hass)
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    coordinator = GreenButtonCoordinator(hass, api, entry)

    # Pre-seed the issue as if a prior poll had hit a 202.
    coordinator._async_create_background_load_issue()
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}") is not None
    )

    # A fetch that actually carries data — a *clean* fetch that carries nothing keeps the issue
    # up (as `no_data_yet`), which is the whole point of the empty-feed path.
    coordinator.api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        return_value=_response_with_readings(datetime(2026, 7, 5, 5, tzinfo=UTC))
    )
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}") is None


async def test_clean_fetch_with_no_data_at_all_explains_itself_and_retries_soon(
    hass: HomeAssistant,
) -> None:
    """A brand-new account whose utility returns nothing must not go quiet for a day.

    The issues/43 report. A custodian that assembles data on demand (UtilityAPI, and everything
    behind it) answers the first request after authorization with an ordinary HTTP 200 carrying no
    readings. Nothing is imported, so no statistic metadata is registered, so the Energy dashboard
    offers the user literally nothing — and the only thing that used to happen next was the
    ordinary poll, a day later. The user reads that as a broken integration.
    """
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.const import BACKGROUND_LOAD_ISSUE_URL, CONF_EMPTY_SINCE

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The fetch SUCCEEDED — this is not a failed refresh, and must not be reported as one.
    assert coordinator.last_update_success is True
    assert CONF_EMPTY_SINCE in entry.data

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == "no_data_yet"
    assert issue.learn_more_url == BACKGROUND_LOAD_ISSUE_URL
    assert issue.translation_placeholders == {"utility": "Example Utility"}

    assert coordinator._pending_retry_unsub is not None
    coordinator.cancel_pending_retry()


async def test_empty_wait_widens_and_is_capped_by_the_poll_interval(hass: HomeAssistant) -> None:
    """Each re-check waits as long again as we've already waited, up to the poll cadence.

    Unlike the 202 path — where we're collecting a batch the custodian has already prepared and
    told us about — every attempt here re-asks for the whole initial-history window on nothing more
    than a suspicion. A flat five minutes would mean ~288 full-history queries a day against a
    utility that may simply have nothing to give us.
    """
    from custom_components.greenbutton.const import CONF_EMPTY_SINCE, EMPTY_RETRY_INITIAL

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    async def _delay_for(
        coord: GreenButtonCoordinator, target: MockConfigEntry, waited: timedelta | None
    ) -> timedelta:
        data = {**target.data}
        data.pop(CONF_EMPTY_SINCE, None)
        if waited is not None:
            data[CONF_EMPTY_SINCE] = (datetime.now(UTC) - waited).isoformat()
        hass.config_entries.async_update_entry(target, data=data)
        coord.cancel_pending_retry()
        with (
            patch(
                "custom_components.greenbutton.coordinator.import_usage_statistics",
                new=AsyncMock(return_value={}),
            ),
            patch("custom_components.greenbutton.coordinator.async_call_later") as call_later,
        ):
            await coord._async_update_data()
        return call_later.call_args.args[1]

    # First empty poll: the floor.
    assert await _delay_for(coordinator, entry, None) == EMPTY_RETRY_INITIAL
    # Mid-backoff: doubling falls out of "wait as long again", with no attempt counter to persist
    # (so it survives a restart and can't drift out of step with the stamp driving escalation).
    # Approximate because the elapsed time is read off the wall clock inside the call.
    delay = await _delay_for(coordinator, entry, timedelta(minutes=40))
    assert delay.total_seconds() == pytest.approx(2400, abs=5)

    # Capped at the entry's own cadence: re-checking more slowly than the ordinary poll would be a
    # regression, not a backoff. Only reachable on a utility whose server-supplied cadence is
    # shorter than the wait — a daily cadence escalates out first.
    fast_entry = MockConfigEntry(
        domain=DOMAIN,
        data={**entry.data, CONF_POLL_INTERVAL_SECONDS: 6 * 3600, CONF_CUSTOMER_LABEL: ""},
    )
    fast_entry.add_to_hass(hass)
    fast = GreenButtonCoordinator(hass, api, fast_entry)
    assert await _delay_for(fast, fast_entry, timedelta(hours=8)) == timedelta(hours=6)
    fast.cancel_pending_retry()


async def test_a_day_without_data_escalates_and_drops_the_fast_cadence(
    hass: HomeAssistant,
) -> None:
    """Past PENDING_ESCALATE_AFTER: an error worth reporting, and no more extra polling."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.const import CONF_EMPTY_SINCE, PENDING_ESCALATE_AFTER

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    stale = datetime.now(UTC) - PENDING_ESCALATE_AFTER - timedelta(minutes=1)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_EMPTY_SINCE: stale.isoformat()}
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The stamp must NOT restart on every empty poll — it's what decides when to stop.
    assert entry.data[CONF_EMPTY_SINCE] == stale.isoformat()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_key == "no_data_yet_stuck"
    assert coordinator._pending_retry_unsub is None


async def test_first_data_clears_the_empty_wait(hass: HomeAssistant) -> None:
    """The moment a reading lands, the stamp, the notice and the fast retry all go away."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.const import CONF_EMPTY_SINCE

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
        assert CONF_EMPTY_SINCE in entry.data

        coordinator.api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
            return_value=_response_with_readings(datetime(2026, 7, 5, 5, tzinfo=UTC))
        )
        await coordinator._async_update_data()

    assert CONF_EMPTY_SINCE not in entry.data
    assert entry.data[CONF_LAST_FETCHED_AT] == "2026-07-05T05:00:00+00:00"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}") is None
    assert coordinator._pending_retry_unsub is None


async def test_an_established_entry_polling_into_a_quiet_window_stays_silent(
    hass: HomeAssistant,
) -> None:
    """An empty poll is only remarkable for an account that has NEVER had data.

    Utilities publish on a lag — weekly, or in batches — so an entry that already holds history
    returns empty routinely. Warning about that, or re-polling it every few minutes, would turn
    normal operation into a permanent repair notice.
    """
    from homeassistant.helpers import issue_registry as ir

    from custom_components.greenbutton.const import CONF_EMPTY_SINCE

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_LAST_FETCHED_AT: "2026-07-04T05:00:00+00:00"}
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert CONF_EMPTY_SINCE not in entry.data
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"background_load_{entry.entry_id}") is None
    assert coordinator._pending_retry_unsub is None


async def test_rotated_credentials_are_persisted_before_stats_import(
    hass: HomeAssistant,
) -> None:
    """New credentials must land in entry.data BEFORE the stats import runs.

    Otherwise a stats-write failure mid-refresh leaves HA with the stale token,
    which the next poll then sends to the utility → spurious reauth flow.
    """
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    response = UsageResponse(
        updated=None,
        usage_points=[],
        new_credentials=NewCredentials(
            encrypted_refresh_blob="rotated_blob",
            proxy_token="rotated_token",  # noqa: S106
        ),
    )
    api.fetch_usage = AsyncMock(return_value=response)  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    observed: dict[str, str] = {}

    async def capture_entry_at_import_time(*args, **kwargs):
        observed["blob"] = entry.data[CONF_ENCRYPTED_REFRESH_BLOB]
        observed["token"] = entry.data[CONF_PROXY_TOKEN]
        return {}

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(side_effect=capture_entry_at_import_time),
    ):
        await coordinator.async_refresh()

    # Entry sees the rotated values both at import time and after the refresh completes.
    assert observed == {"blob": "rotated_blob", "token": "rotated_token"}
    assert entry.data[CONF_ENCRYPTED_REFRESH_BLOB] == "rotated_blob"
    assert entry.data[CONF_PROXY_TOKEN] == "rotated_token"


async def test_rebuild_refetches_full_history_then_purges(hass: HomeAssistant) -> None:
    """Rebuild re-fetches the FULL window (ignoring the cursor), then clears + re-imports.

    A stored `last_fetched_at` would normally scope the next fetch to a small incremental
    slice — the rebuild must override that and pull the whole initial-history window so the
    recomputed statistics cover all history, not just since the last poll. The fetch happens
    before the purge (see test_rebuild_leaves_stats_intact_when_refetch_fails).
    """
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    # Simulate an established entry mid-way through incremental polling.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_LAST_FETCHED_AT: "2026-06-01T00:00:00+00:00"},
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.async_clear_statistics_for_entry",
            new=AsyncMock(return_value=[f"{DOMAIN}:x_cost", f"{DOMAIN}:x_forward"]),
        ) as clear_mock,
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ) as import_mock,
    ):
        await coordinator.async_rebuild_statistics()

    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    api.fetch_usage.assert_awaited_once()
    import_mock.assert_awaited_once()
    # Rebuild imports from a zero baseline — fresh=True bypasses the resume-point read that a
    # rebuild raced against (stale cursor → every reading skipped → empty store).
    assert import_mock.await_args.kwargs["fresh"] is True

    # published_min looks back the full initial window, NOT to the 2026-06-01 cursor.
    now = datetime.now(UTC)
    expected_min = now - INITIAL_FETCH_LOOKBACK
    published_min = api.fetch_usage.await_args.kwargs["published_min"]
    assert abs((published_min - expected_min).total_seconds()) < 120

    # The one-shot flag is cleared after success → the next scheduled poll is incremental again.
    assert coordinator._force_full_history is False


async def test_rebuild_leaves_stats_intact_when_refetch_fails(hass: HomeAssistant) -> None:
    """A failed re-fetch must NOT purge — the existing statistics stay put.

    Regression guard for the destructive-rebuild bug: the utility's resource server is
    intermittently flaky, and clearing before a fetch that then fails wiped the user's
    history with no way to recover (the incremental window sits ahead of the utility's
    lagged data). Fetching first makes a failed rebuild a no-op, and the caller still gets a
    clear error.
    """
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(side_effect=OpenGbApiError("upstream 502"))  # type: ignore[method-assign]

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.async_clear_statistics_for_entry",
            new=AsyncMock(return_value=[f"{DOMAIN}:x_cost"]),
        ) as clear_mock,
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ) as import_mock,
        pytest.raises(HomeAssistantError),
    ):
        await coordinator.async_rebuild_statistics()

    clear_mock.assert_not_awaited()  # fetch failed first → nothing purged
    import_mock.assert_not_awaited()
    # The one-shot flag is cleared even on the failure path.
    assert coordinator._force_full_history is False


async def test_cursor_advances_to_newest_reading_not_wall_clock(hass: HomeAssistant) -> None:
    """The incremental cursor is anchored to the newest reading, never to wall-clock `now`.

    Regression guard for the window-outruns-data bug: if the cursor advanced to `now`, then
    `published-min` (= cursor − overlap) would march past a utility that publishes on a lag,
    and every later poll would return nothing.
    """
    newest = datetime(2026, 7, 4, 5, 0, tzinfo=UTC)
    older = datetime(2026, 7, 3, 5, 0, tzinfo=UTC)
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        return_value=_response_with_readings(older, newest)
    )

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    # Cursor is the newest reading start — well behind wall-clock now (2026-07-06).
    assert entry.data[CONF_LAST_FETCHED_AT] == newest.isoformat()


async def test_cursor_not_advanced_on_empty_response(hass: HomeAssistant) -> None:
    """An empty (0-reading) response must leave the cursor pinned to the last real data.

    Otherwise the window would creep forward on every empty poll and permanently outrun a
    lagging utility's not-yet-published data.
    """
    prior = "2026-06-01T00:00:00+00:00"
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]

    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_LAST_FETCHED_AT: prior})
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    assert entry.data[CONF_LAST_FETCHED_AT] == prior  # unchanged


async def test_cursor_never_regresses_on_late_partial_window(hass: HomeAssistant) -> None:
    """A window that only returns older readings must not pull the cursor backwards."""
    prior_dt = datetime(2026, 7, 4, 5, 0, tzinfo=UTC)
    older = datetime(2026, 7, 2, 5, 0, tzinfo=UTC)
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        return_value=_response_with_readings(older)
    )

    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_LAST_FETCHED_AT: prior_dt.isoformat()}
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    assert entry.data[CONF_LAST_FETCHED_AT] == prior_dt.isoformat()  # held, not regressed


# ---------------------------------------------------------------------------------------
# Customer-labeling: give two otherwise-identical entries a distinguishable title.
# These use a fresh entry WITHOUT CONF_CUSTOMER_LABEL so the one-time fetch actually runs.
# ---------------------------------------------------------------------------------------


def _fresh_entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry with no customer label yet — triggers the one-time customer fetch."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Milton Hydro (SANDBOX for testing only)",
        data={
            CONF_UTILITY_ID: "milton_hydro",
            CONF_UTILITY_NAME: "Milton Hydro (SANDBOX for testing only)",
            CONF_ENCRYPTED_REFRESH_BLOB: "original_blob",
            CONF_PROXY_TOKEN: "original_token",
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_customer_label_retitles_entry_and_persists_details(hass: HomeAssistant) -> None:
    """First successful refresh fetches customer data and folds a distinguisher into the title."""
    from custom_components.greenbutton.const import (
        CONF_CUSTOMER_ACCOUNT_ID,
        CONF_CUSTOMER_ADDRESS,
    )

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        return_value=CustomerResponse(
            customer=CustomerInfo(
                account_id="100001-0000001",
                service_address="123 EXAMPLE ST, MILTON ON, L0L 0L0",
                customer_name=None,
            ),
            new_credentials=None,
        )
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    api.fetch_customer.assert_awaited_once()
    # Title gains the service address (the label's first preference).
    assert entry.title == (
        "Milton Hydro (SANDBOX for testing only) — 123 EXAMPLE ST, MILTON ON, L0L 0L0"
    )
    assert entry.data[CONF_CUSTOMER_LABEL] == "123 EXAMPLE ST, MILTON ON, L0L 0L0"
    assert entry.data[CONF_CUSTOMER_ACCOUNT_ID] == "100001-0000001"
    assert entry.data[CONF_CUSTOMER_ADDRESS] == "123 EXAMPLE ST, MILTON ON, L0L 0L0"


async def test_customer_label_fetched_only_once(hass: HomeAssistant) -> None:
    """Once a label is stored, later refreshes don't refetch customer data."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        return_value=CustomerResponse(
            customer=CustomerInfo(account_id="ACC-1", service_address=None, customer_name=None),
            new_credentials=None,
        )
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()
        await coordinator.async_refresh()

    api.fetch_customer.assert_awaited_once()
    assert entry.title == "Milton Hydro (SANDBOX for testing only) — ACC-1"


async def test_customer_label_permanent_error_marks_unavailable(hass: HomeAssistant) -> None:
    """A permanent (4xx) customer failure records an empty label so it isn't retried every poll.

    Covers both real cases the proxy now surfaces as a propagated 4xx → OpenGbPermanentError:
    the custodian advertising no customer resource (proxy 400 `no_customer_uri`) and refusing one
    our scope can't access (Burlington's upstream 403 `access_denied`).
    """
    for err in (
        OpenGbPermanentError("POST /proxy/customer returned 400 (permanent): no_customer_uri"),
        OpenGbPermanentError("POST /proxy/customer returned 403 (permanent): access_denied"),
    ):
        api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
        api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]
        api.fetch_customer = AsyncMock(side_effect=err)  # type: ignore[method-assign]

        entry = _fresh_entry(hass)
        coordinator = GreenButtonCoordinator(hass, api, entry)

        with patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ):
            await coordinator.async_refresh()
            await coordinator.async_refresh()

        # Attempted once, recorded unavailable, never retried; title unchanged.
        api.fetch_customer.assert_awaited_once()
        assert entry.data[CONF_CUSTOMER_LABEL] == ""
        assert entry.title == "Milton Hydro (SANDBOX for testing only)"


async def test_customer_label_transient_error_is_retried(hass: HomeAssistant) -> None:
    """A transient customer-fetch failure leaves no label stored, so the next poll retries."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            OpenGbApiError("POST /proxy/customer returned 502: utility_upstream_error"),
            CustomerResponse(
                customer=CustomerInfo(account_id="ACC-9", service_address=None, customer_name=None),
                new_credentials=None,
            ),
        ]
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()
        assert CONF_CUSTOMER_LABEL not in entry.data  # transient → not marked, will retry
        await coordinator.async_refresh()

    assert api.fetch_customer.await_count == 2
    assert entry.title == "Milton Hydro (SANDBOX for testing only) — ACC-9"


async def test_customer_label_persists_rotated_credentials(hass: HomeAssistant) -> None:
    """The customer fetch can rotate a one-time refresh token; the coordinator must persist it."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=_empty_response())  # type: ignore[method-assign]
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        return_value=CustomerResponse(
            customer=CustomerInfo(account_id="ACC-1", service_address=None, customer_name=None),
            new_credentials=NewCredentials(
                encrypted_refresh_blob="rotated_blob",
                proxy_token="rotated_token",  # noqa: S106
            ),
        )
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    assert entry.data[CONF_ENCRYPTED_REFRESH_BLOB] == "rotated_blob"
    assert entry.data[CONF_PROXY_TOKEN] == "rotated_token"  # noqa: S105


# ---------------------------------------------------------------------------------------
# Single tight incremental window; cost is caught by ordinary polls (no probe/cost cursor).
# ---------------------------------------------------------------------------------------


def _api_returning(response: UsageResponse) -> OpenGbApi:
    """API whose fetch_usage returns `response`."""
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(return_value=response)  # type: ignore[method-assign]
    return api


async def test_update_interval_uses_server_poll_interval(hass: HomeAssistant) -> None:
    """The coordinator polls at the per-utility cadence the server sent in the claim response."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_POLL_INTERVAL_SECONDS: 3600}
    )
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)
    assert coordinator.update_interval == timedelta(seconds=3600)


async def test_update_interval_falls_back_to_default(hass: HomeAssistant) -> None:
    """An entry without the server-supplied cadence uses the local default (daily)."""
    entry = _entry(hass)  # no CONF_POLL_INTERVAL_SECONDS
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)
    assert coordinator.update_interval == DEFAULT_SCAN_INTERVAL


async def test_incremental_poll_uses_one_tight_window_at_usage_frontier(
    hass: HomeAssistant,
) -> None:
    """A routine poll issues a single fetch anchored at the usage frontier — no probe, no widen.

    Cost rides the same window: `published-min` filters by publication date, so a bill published
    late is caught here when it appears, and the importer distributes it over recorded usage.
    """
    usage_frontier = datetime(2026, 7, 18, 5, 0, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_LAST_FETCHED_AT: usage_frontier.isoformat()}
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()  # exactly one fetch — no probe
    # The frontier less the overlap (Jul 16 22:00 PDT), back to its local midnight (Jul 16 00:00
    # PDT): the harness runs in US/Pacific.
    assert api.fetch_usage.await_args.kwargs["published_min"] == datetime(
        2026, 7, 16, 7, tzinfo=UTC
    )


@pytest.fixture
def toronto() -> Generator[None]:
    original = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(zoneinfo.ZoneInfo("America/Toronto"))
    yield
    dt_util.set_default_time_zone(original)


async def _published_min_after_poll(hass: HomeAssistant, newest_reading: datetime) -> datetime:
    """The `published_min` a routine poll sends when one meter's newest reading starts here."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_LAST_FETCHED_AT: newest_reading.isoformat(),
            CONF_USAGE_POINT_CURSORS: {"electric": newest_reading.isoformat()},
        },
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
    return api.fetch_usage.await_args.kwargs["published_min"]


async def test_window_starts_at_local_midnight_when_the_newest_reading_is_23h(
    hass: HomeAssistant, toronto: None
) -> None:
    """Elexicon starts its day blocks at `published-min`.

    From 23:00 local it returns 23:00-to-23:00 blocks and sends the local day's last hour as a
    zero-duration reading stamped at the next midnight, which lands in the wrong day. So the
    window starts at a local midnight. Newest reading Nov 9 23:00 EST → Nov 8 00:00 EST.
    """
    published_min = await _published_min_after_poll(hass, datetime(2026, 11, 10, 4, tzinfo=UTC))

    assert published_min == datetime(2026, 11, 8, 5, tzinfo=UTC)


async def test_window_from_a_midnight_reading_starts_one_local_day_back(
    hass: HomeAssistant, toronto: None
) -> None:
    """A newest reading already on a local midnight keeps the one-day overlap, no more.

    Newest reading Nov 11 00:00 EST → Nov 10 00:00 EST.
    """
    published_min = await _published_min_after_poll(hass, datetime(2026, 11, 11, 5, tzinfo=UTC))

    assert published_min == datetime(2026, 11, 10, 5, tzinfo=UTC)


async def test_window_on_a_clock_change_day_starts_at_that_days_own_midnight(
    hass: HomeAssistant, toronto: None
) -> None:
    """Nov 1, 2026 falls back at 02:00, so its midnight is still EDT: 04:00Z, not 05:00Z.

    Newest reading Nov 2 00:00 EST → one day back is Nov 1 01:00 EDT → Nov 1 00:00 EDT.
    """
    published_min = await _published_min_after_poll(hass, datetime(2026, 11, 2, 5, tzinfo=UTC))

    assert published_min == datetime(2026, 11, 1, 4, tzinfo=UTC)


async def test_window_from_the_midnight_after_spring_forward_starts_one_local_day_back(
    hass: HomeAssistant, toronto: None
) -> None:
    """Mar 8, 2026 springs forward and has 23 hours, so 24 hours before Mar 9 00:00 EDT is
    Mar 7 23:00 EST. The window still goes back one local day, to Mar 8 00:00 EST, not to Mar 7.
    """
    published_min = await _published_min_after_poll(hass, datetime(2026, 3, 9, 4, tzinfo=UTC))

    assert published_min == datetime(2026, 3, 8, 5, tzinfo=UTC)


# ---------------------------------------------------------------------------------------
# One-time statistics repair after an import-logic change (issues #6 / #7).
#
# Rows are written once as they're fetched, so a fix to how usage or cost is *computed* never
# reaches data already in the recorder. `rebuild_statistics` has always been the cure, but only
# for a user who notices the bad data and knows the action exists — so an affected entry repairs
# itself on the first poll after the update. These cover which entries qualify.
# ---------------------------------------------------------------------------------------


def _response_with_cumulative_register() -> UsageResponse:
    """Milton's shape: hourly deltas beside a daily cumulative meter register, both FORWARD.

    The register is the marker that this entry's stored statistics were corrupted by the old
    logic — it's the series that used to be summed into consumption (#6) and whose `cost=0`
    hijacked cost-source selection (#7).
    """
    # The hourly series itemizes per-interval <cost>, as savagedata really does. That's also what
    # settles the revision-3 check for this feed without a UsageSummary in the poll: an account on
    # the per-interval cost path never ran billing-summary selection, so it has nothing to repair.
    delta = MeterReadingSeries(
        meter_reading_id="hourly",
        reading_type=_reading_type(),
        readings=[UsageReading(datetime(2026, 7, 5, 5, tzinfo=UTC), 3600, 1000.0, cost=0.21)],
    )
    bulk_type = NormalizedReadingType(
        commodity="ELECTRICITY_SECONDARY_METERED",
        flow_direction="FORWARD",
        accumulation_behaviour="BULK_QUANTITY",
        interval_length_seconds=86400,
        unit_of_measure="WATT_HOURS",
        unit_of_measure_symbol="Wh",
        power_of_ten_multiplier=0,
        currency_numeric_code=124,
    )
    register = MeterReadingSeries(
        meter_reading_id="register",
        reading_type=bulk_type,
        readings=[UsageReading(datetime(2026, 7, 5, tzinfo=UTC), 86400, 9_876_543.0, cost=0.0)],
    )
    up = UsagePoint(usage_point_id="up1", service_kind="electricity", series=[delta, register])
    return UsageResponse(updated=None, usage_points=[up], new_credentials=None)


def _migration_patches(*, had_statistics: bool):
    """Patch the recorder boundary for a migration test; the decision logic stays real."""
    return (
        patch(
            "custom_components.greenbutton.coordinator.async_entry_has_statistics",
            new=AsyncMock(return_value=had_statistics),
        ),
        patch(
            "custom_components.greenbutton.coordinator.async_clear_statistics_for_entry",
            new=AsyncMock(return_value=[f"{DOMAIN}:x_forward"]),
        ),
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
    )


async def test_import_migration_rebuilds_entry_with_cumulative_register(
    hass: HomeAssistant,
) -> None:
    """An entry whose feed carries a cumulative register repairs itself on the next poll.

    Its stored rows were computed by the old logic, which summed the register into consumption —
    a spike no incremental poll can undo, because the cumulative sum carries it forward forever.
    """
    hass.set_state(CoreState.running)  # migration runs inline once HA is up
    entry = _entry(hass)
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_exception is None
    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


def _summary_costed_response() -> UsageResponse:
    """Burlington's shape: hourly readings with no per-interval cost, billed by UsageSummary."""
    from custom_components.greenbutton.api import BillingSummary, CostDetail

    series = MeterReadingSeries(
        meter_reading_id="hourly",
        reading_type=_reading_type(),
        readings=[UsageReading(datetime(2026, 7, 5, 5, tzinfo=UTC), 3600, 1000.0)],
    )
    summary = BillingSummary(
        billing_period_start=datetime(2026, 6, 2, tzinfo=UTC),
        billing_period_duration_seconds=30 * 86400,
        bill_last_period_raw=None,
        cost_additional_last_period_raw=0,
        cost_details=[
            CostDetail(amount_raw=18_773_000, note="Energy", item_kind=None, unit_cost_raw=0)
        ],
        currency_numeric_code=124,
    )
    up = UsagePoint(
        usage_point_id="up1",
        service_kind="electricity",
        series=[series],
        summaries=[summary],
    )
    return UsageResponse(updated=None, usage_points=[up], new_credentials=None)


async def test_import_migration_rebuilds_a_summary_costed_entry(hass: HomeAssistant) -> None:
    """Revision 3: an account billed through UsageSummary repairs its cost without being asked.

    Selection used to drop every bill that overlapped the previous one at the meter-read day,
    which is most of them, so the cost statistic was built from about half the money. Nothing
    about the stored rows looks wrong — cost is simply too low — so nobody would think to run
    `rebuild_statistics`, which is exactly why this has to happen on its own.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 2)  # current before this fix; only the revision-3 check should fire
    api = _api_returning(_summary_costed_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_exception is None
    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_will_not_clear_an_entry_it_could_not_judge(
    hass: HomeAssistant,
) -> None:
    """A poll carrying no cost of any kind leaves the entry unstamped, not cleared.

    The trap this guards. Bills only appear in the poll that publishes them, and a monthly utility
    hands over one at a time — so most Burlington polls carry readings and no summary. Treating
    that as "unaffected" would stamp the entry on the first poll after the update and close the
    repair permanently, on evidence we never had. Not deciding costs one cheap re-check a day.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 2)
    api = _api_returning(_response_with_readings(datetime(2026, 7, 5, 5, tzinfo=UTC)))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()  # no rebuild
    clear_mock.assert_not_awaited()
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == 2  # still owed the check


async def test_import_migration_skips_entry_without_cumulative_register(
    hass: HomeAssistant,
) -> None:
    """An unaffected feed is stamped in place — no full-history re-pull from its utility.

    The whole point of gating on the feed's shape: a blanket rebuild would make every user
    re-download their entire history to fix a bug they never had. The readings carry per-interval
    cost so every check can reach a verdict from this one poll — see
    [statistics.response_cost_may_be_missing_bills] for why an entry that can't be judged is left
    unstamped rather than cleared.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    api = _api_returning(
        _response_with_readings(datetime(2026, 7, 5, 5, tzinfo=UTC), cost=0.21),
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()  # no rebuild re-fetch
    clear_mock.assert_not_awaited()
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_skips_entry_with_no_prior_statistics(
    hass: HomeAssistant,
) -> None:
    """A newly-added entry is stamped without a rebuild — its first import is already correct.

    Nothing in the store predates the current logic, so there is nothing to repair, even though
    its feed does carry the cumulative register.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=False)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()
    clear_mock.assert_not_awaited()
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_rebuilds_entry_whose_stored_sum_falls(hass: HomeAssistant) -> None:
    """Revision-5 damage is read from the recorder, so an ordinary-looking poll still repairs it.

    A feed that splits one meter across MeterReadings usually shows just one of them in an
    incremental window, which the feed-shape check alone would stamp as unaffected.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 4)
    api = _api_returning(_response_with_readings(datetime(2026, 7, 5, 5, tzinfo=UTC), cost=0.21))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    resets = patch(
        "custom_components.greenbutton.coordinator.async_stored_usage_shows_resets",
        new=AsyncMock(return_value=True),
    )
    with has_stats, clear as clear_mock, _import, resets:
        await coordinator.async_refresh()

    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_repairs_a_falling_sum_on_an_empty_poll(hass: HomeAssistant) -> None:
    """The stored-row check needs no readings, so an empty poll must not hold the repair back.

    The first poll after an update is usually a slice the previous one already drained. Waiting
    for a poll that carries readings would leave visibly wrong data in place for days.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 3)
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    resets = patch(
        "custom_components.greenbutton.coordinator.async_stored_usage_shows_resets",
        new=AsyncMock(return_value=True),
    )
    with has_stats, clear as clear_mock, _import, resets:
        await coordinator.async_refresh()

    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)


def _billing_period_response() -> UsageResponse:
    """Consumers Energy's shape: one month-long reading, mislabelled BULK_QUANTITY, no sibling."""
    reading_type = NormalizedReadingType(
        commodity="ELECTRICITY_SECONDARY_METERED",
        flow_direction="FORWARD",
        accumulation_behaviour="BULK_QUANTITY",
        interval_length_seconds=2505599,
        unit_of_measure="WATT_HOURS",
        unit_of_measure_symbol="Wh",
        power_of_ten_multiplier=0,
        currency_numeric_code=840,
    )
    series = MeterReadingSeries(
        meter_reading_id="B12888756_kwh_1",
        reading_type=reading_type,
        readings=[UsageReading(datetime(2026, 6, 2, tzinfo=UTC), 2505599, 914_523.0, cost=234.02)],
    )
    up = UsagePoint(usage_point_id="up1", service_kind="electricity", series=[series])
    return UsageResponse(updated=None, usage_points=[up], new_credentials=None)


def _stamp(hass: HomeAssistant, entry: MockConfigEntry, revision: int) -> None:
    """Mark [entry] as holding rows produced by import-logic [revision]."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_IMPORT_LOGIC_REVISION: revision}
    )


async def test_import_migration_rebuilds_entry_wiped_by_revision_1(hass: HomeAssistant) -> None:
    """A billing-only entry emptied by revision 1 repairs itself — despite having no rows.

    Revision 1 classed a month-long reading as a cumulative register, so its repair rebuild
    purged the entry and re-imported nothing, leaving it stamped 1 with an empty store and a
    cursor advanced past its data. "No statistics" must NOT be read as "newly added" here, or
    the account stays permanently blank with nothing left to trigger a re-import.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 1)
    api = _api_returning(_billing_period_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=False)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_exception is None
    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_does_not_rebuild_repaired_entry_twice(
    hass: HomeAssistant,
) -> None:
    """An entry already at revision 1 with an hourly feed is stamped forward, not rebuilt again.

    Milton's register spans 24 hours, but it's excluded in favour of its hourly DELTA_DATA
    sibling — so its stored rows never came from a multi-hour reading and revision 2 doesn't
    apply. Re-pulling its whole history would be pure waste.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 1)
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()  # no rebuild re-fetch
    clear_mock.assert_not_awaited()
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_import_migration_defers_decision_on_empty_response(hass: HomeAssistant) -> None:
    """An empty poll can't clear an entry: "no register" may just mean "nothing published".

    Utilities publish on a multi-day lag, so empty windows are routine. Stamping on one would
    permanently write off an affected entry that simply had a quiet day.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    clear_mock.assert_not_awaited()
    assert CONF_IMPORT_LOGIC_REVISION not in entry.data  # undecided → re-checked next poll


async def test_import_migration_retries_after_a_failed_rebuild(hass: HomeAssistant) -> None:
    """A failed repair must not fail the poll, and must not mark the entry as repaired.

    The poll itself succeeded and its data is sound; taking the entry down over old rows would
    stop new ones arriving too. Leaving the stamp off is what schedules the retry.
    """
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    # First call (the poll) succeeds; the rebuild's re-fetch fails.
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=[_response_with_cumulative_register(), OpenGbApiError("upstream 502")]
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_update_success is True  # the poll stands
    assert coordinator.last_exception is None
    clear_mock.assert_not_awaited()  # fetch failed first → nothing purged
    assert CONF_IMPORT_LOGIC_REVISION not in entry.data  # still marked for repair


async def test_import_migration_not_rechecked_once_stamped(hass: HomeAssistant) -> None:
    """A stamped entry costs nothing on later polls — not even the recorder lookup."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_IMPORT_LOGIC_REVISION: IMPORT_LOGIC_REVISION}
    )
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats as has_stats_mock, clear as clear_mock, _import:
        await coordinator.async_refresh()

    has_stats_mock.assert_not_awaited()  # steady state: no recorder round-trip
    clear_mock.assert_not_awaited()
    api.fetch_usage.assert_awaited_once()


async def test_import_migration_deferred_until_hass_started(hass: HomeAssistant) -> None:
    """Before HA has started, the repair waits for EVENT_HOMEASSISTANT_STARTED.

    Same deadlock as the cost pass: the rebuild awaits `Recorder.async_block_till_done()`, which
    can't complete before HA starts, while HA won't start until config-entry setup returns — and
    the first refresh runs inside that setup. Waiting for the next scheduled poll instead would
    strand the user on visibly wrong data for a full poll interval (a day on most utilities).
    """
    hass.set_state(CoreState.starting)
    entry = _entry(hass)
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

        # Nothing recorder-blocking may run while HA is still starting.
        clear_mock.assert_not_awaited()
        api.fetch_usage.assert_awaited_once()
        assert CONF_IMPORT_LOGIC_REVISION not in entry.data

        # ...and the repair runs as soon as HA is up.
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

        clear_mock.assert_awaited_once_with(hass, entry.entry_id)
        assert api.fetch_usage.await_count == 2
        assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_advance_cursor_writes_one_cursor_per_meter(hass: HomeAssistant) -> None:
    """Each UsagePoint gets its own cursor, anchored to that meter's own newest reading.

    A subscription can carry several meters — commonly different commodities on entirely
    different reading cadences — so one frontier for the whole entry only ever describes
    whichever meter runs furthest ahead.
    """
    fast = datetime(2026, 6, 3, 12, tzinfo=UTC)
    slow = datetime(2026, 4, 1, 0, tzinfo=UTC)
    api = _api_returning(_response_with_meters({"electric": [fast], "gas": [slow]}))

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert entry.data[CONF_USAGE_POINT_CURSORS] == {
        "electric": fast.isoformat(),
        "gas": slow.isoformat(),
    }
    # The entry-wide frontier still tracks the newest across meters: it answers "has this entry
    # ever imported anything", which is not a per-meter question.
    assert entry.data[CONF_LAST_FETCHED_AT] == fast.isoformat()


def _register_only_response(*days: int) -> UsageResponse:
    """Milton at a meter-read rollover: the daily register snapshots, the hourly series absent."""
    register_type = NormalizedReadingType(
        commodity="ELECTRICITY_SECONDARY_METERED",
        flow_direction="FORWARD",
        accumulation_behaviour="BULK_QUANTITY",
        interval_length_seconds=86400,
        unit_of_measure="WATT_HOURS",
        unit_of_measure_symbol="Wh",
        power_of_ten_multiplier=-3,
        currency_numeric_code=124,
    )
    register = MeterReadingSeries(
        meter_reading_id="daily-register",
        reading_type=register_type,
        readings=[
            UsageReading(datetime(2026, 10, day, 5, tzinfo=UTC), 86400, 143_990_215.8 + day * 20.0)
            for day in days
        ],
    )
    return UsageResponse(
        updated=None,
        usage_points=[UsagePoint("up1", "electricity", [register])],
        new_credentials=None,
    )


async def test_register_only_response_does_not_advance_cursor(hass: HomeAssistant) -> None:
    """A skipped cumulative register must not move the cursor past the missing hourly data.

    The meter has published hourly data before (CONF_INTERVAL_FLOWS), so its register is
    excluded on this poll; were it still to set the cursor, the next window would start after
    the hours this poll was missing and they'd never be fetched. (From PR #17, @geophilips.)
    """
    prior = datetime(2026, 10, 5, 3, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_LAST_FETCHED_AT: prior.isoformat(),
            CONF_USAGE_POINT_CURSORS: {"up1": prior.isoformat()},
            CONF_INTERVAL_FLOWS: {"up1": ["FORWARD"]},
        },
    )
    coordinator = GreenButtonCoordinator(hass, _api_returning(_register_only_response(7)), entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ) as import_mock:
        await coordinator._async_update_data()

    assert entry.data[CONF_LAST_FETCHED_AT] == prior.isoformat()
    assert entry.data[CONF_USAGE_POINT_CURSORS] == {"up1": prior.isoformat()}
    # The importer is handed the memory, which is what excludes the register there too.
    (imported_up,) = import_mock.call_args.args[2].usage_points
    assert imported_up.interval_flows_seen == frozenset({"FORWARD"})


async def test_interval_flows_are_remembered_across_polls(hass: HomeAssistant) -> None:
    """A poll showing hourly data beside the register is remembered, so a later register-only
    poll is recognized without its sibling. Remembered flows only ever accumulate."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_INTERVAL_FLOWS: {"other": ["REVERSE"]}}
    )
    coordinator = GreenButtonCoordinator(
        hass, _api_returning(_response_with_cumulative_register()), entry
    )
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert entry.data[CONF_INTERVAL_FLOWS] == {"other": ["REVERSE"], "up1": ["FORWARD"]}


async def test_import_migration_rebuilds_entry_whose_stored_rows_hold_a_register(
    hass: HomeAssistant,
) -> None:
    """Revision-6 damage is read from the recorder: a normal poll can't show that an earlier one
    lacked the register's sibling."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, 5)
    api = _api_returning(_response_with_cumulative_register())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    damaged = patch(
        "custom_components.greenbutton.coordinator.async_stored_usage_shows_register_days",
        new=AsyncMock(return_value=True),
    )
    with has_stats, clear as clear_mock, _import, damaged as damaged_mock:
        await coordinator.async_refresh()

    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION
    # Judged against the register this poll carried, with the memory attached.
    response = damaged_mock.call_args.args[2]
    assert response.usage_points[0].interval_flows_seen == frozenset({"FORWARD"})


async def test_window_scopes_to_the_furthest_behind_meter(hass: HomeAssistant) -> None:
    """`published_min` follows the OLDEST cursor, not the newest.

    One request serves every meter on the subscription. Scoping to the newest would let a daily
    electric meter drag the window past a monthly gas meter's not-yet-published data, and the
    gas readings would never be asked for again.
    """
    fast = datetime(2026, 6, 3, 12, tzinfo=UTC)
    slow = datetime(2026, 4, 1, 0, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_LAST_FETCHED_AT: fast.isoformat(),
            CONF_USAGE_POINT_CURSORS: {
                "electric": fast.isoformat(),
                "gas": slow.isoformat(),
            },
        },
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The slow cursor less the overlap (Mar 30 17:00 PDT), back to its local midnight.
    assert api.fetch_usage.await_args.kwargs["published_min"] == datetime(
        2026, 3, 30, 7, tzinfo=UTC
    )


async def test_a_silent_meter_keeps_its_cursor(hass: HomeAssistant) -> None:
    """A meter absent from a response keeps the cursor it had — absence is not "no data ever".

    A monthly gas meter is silent through most of an electric meter's polls. Dropping or
    resetting its cursor would re-fetch its entire history on the very next poll.
    """
    electric_first = datetime(2026, 6, 1, tzinfo=UTC)
    gas = datetime(2026, 4, 1, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_USAGE_POINT_CURSORS: {
                "electric": electric_first.isoformat(),
                "gas": gas.isoformat(),
            },
        },
    )

    electric_next = datetime(2026, 6, 2, tzinfo=UTC)
    api = _api_returning(_response_with_meters({"electric": [electric_next]}))
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert entry.data[CONF_USAGE_POINT_CURSORS] == {
        "electric": electric_next.isoformat(),
        "gas": gas.isoformat(),
    }


async def test_meter_cursors_never_retreat(hass: HomeAssistant) -> None:
    """A response carrying older readings for a meter leaves that meter's cursor alone."""
    ahead = datetime(2026, 6, 10, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_USAGE_POINT_CURSORS: {"electric": ahead.isoformat()}},
    )

    api = _api_returning(_response_with_meters({"electric": [datetime(2026, 5, 1, tzinfo=UTC)]}))
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert entry.data[CONF_USAGE_POINT_CURSORS] == {"electric": ahead.isoformat()}


async def test_entry_written_before_per_meter_cursors_uses_the_old_frontier(
    hass: HomeAssistant,
) -> None:
    """An entry with only the entry-wide frontier keeps polling incrementally.

    The scalar stands in until the next successful fetch seeds the per-meter map, so upgrading
    costs no migration step and — importantly — no accidental full-history refetch.
    """
    frontier = datetime(2026, 6, 1, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_LAST_FETCHED_AT: frontier.isoformat()},
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The old frontier less the overlap (May 30 17:00 PDT), back to its local midnight.
    assert api.fetch_usage.await_args.kwargs["published_min"] == datetime(
        2026, 5, 30, 7, tzinfo=UTC
    )


async def test_unparseable_meter_cursor_is_skipped_not_fatal(hass: HomeAssistant) -> None:
    """One corrupt cursor widens that meter's window instead of taking the entry down.

    Re-fetched readings are harmless (the import is idempotent on (statistic_id, hour)), so
    skipping is strictly cheaper than failing the refresh.
    """
    good = datetime(2026, 6, 1, tzinfo=UTC)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_USAGE_POINT_CURSORS: {"electric": good.isoformat(), "gas": "not-a-timestamp"},
        },
    )
    api = _api_returning(_empty_response())
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    # The surviving cursor still scopes the window — the corrupt one is simply ignored.
    # The good cursor less the overlap (May 30 17:00 PDT), back to its local midnight.
    assert api.fetch_usage.await_args.kwargs["published_min"] == datetime(
        2026, 5, 30, 7, tzinfo=UTC
    )


async def test_window_compliance_is_logged_per_meter(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every field needed to tell an honoured date filter from an ignored one, per meter.

    Whether an async-batch custodian's per-UsagePoint URL honours `published-min` is unsettled,
    and one poll cannot settle it: `published-min` filters by PUBLICATION date while readings
    carry their own interval start, so a single publication legitimately holds years of data. The
    signature of an ignored filter is only visible across polls — advancing windows returning
    identical counts and spans — so each poll must record the whole comparison.
    """
    api = _api_returning(
        _response_with_meters(
            {
                "electric": [datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 6, 2, tzinfo=UTC)],
                "gas": [datetime(2024, 1, 1, tzinfo=UTC)],
            }
        )
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)
    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        caplog.at_level(logging.INFO, logger="custom_components.greenbutton"),
    ):
        await coordinator._async_update_data()

    lines = [r.getMessage() for r in caplog.records if "Window check" in r.getMessage()]
    assert len(lines) == 2
    electric = next(line for line in lines if "usage_point=electric" in line)
    assert "readings=2" in electric
    assert "span=[2026-06-01T00:00:00+00:00, 2026-06-02T00:00:00+00:00]" in electric
    # The gas meter's lone reading predates a 2-year initial window, which is exactly the kind of
    # divergence the comparison exists to surface.
    gas = next(line for line in lines if "usage_point=gas" in line)
    assert "readings=1" in gas
    assert "before_published_min=1" in gas


async def test_a_future_published_max_is_frozen_clamped_to_now(hass: HomeAssistant) -> None:
    """A forward-dated `published_max` is stored clamped, never as given.

    The client no longer sends a future bound, so this is defence in depth — and a regression
    guard. The proxy clamps a future `published-max` down to its own `now` before the request
    reaches the custodian, so freezing one would have the clamp rewrite it to a fresh instant on
    every retry: the window looks frozen here while the custodian sees a brand-new URL each time,
    which is exactly what a deferring custodian answers with another 202. Re-introducing any
    forward buffer must not silently defeat the freeze again.
    """
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)

    published_min = datetime(2026, 6, 1, tzinfo=UTC)
    far_future = datetime.now(UTC) + timedelta(days=1)
    coordinator._remember_pending_window(published_min, far_future)

    frozen_max = datetime.fromisoformat(entry.data[CONF_PENDING_PUBLISHED_MAX])
    assert frozen_max < far_future
    assert frozen_max <= datetime.now(UTC)
    assert entry.data[CONF_PENDING_PUBLISHED_MIN] == published_min.isoformat()


async def test_deferred_fetch_probes_the_customer_feed_once(hass: HomeAssistant) -> None:
    """A 202 on usage still probes the customer feed — once per deferral, not per retry.

    The customer resource lives on the same custodian under the same /Batch/ tree but is far
    smaller, so its status answers what the usage endpoint cannot: whether this custodian defers
    everything under /Batch/ or only the heavyweight usage export. That question decides how a
    prepared batch can be collected at all (issues/10). It had never been asked, because labeling
    only ever ran after a successful usage fetch — and a deferring entry never has one.
    """
    from custom_components.greenbutton.api import OpenGbDataPendingError

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("data pending (202)"),
    )
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        return_value=CustomerResponse(
            customer=CustomerInfo(
                account_id="100001-0000001",
                service_address="123 EXAMPLE ST",
                customer_name=None,
            ),
            new_credentials=None,
        )
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        api.fetch_customer.assert_awaited_once()

        # The retry replays the frozen window, so it is not a fresh deferral — and the label is
        # resolved by now anyway. Either guard alone should stop a second probe; both must.
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    api.fetch_customer.assert_awaited_once()
    coordinator.cancel_pending_retry()


async def test_a_deferred_customer_feed_is_reported_and_not_recorded(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 202 from the customer feed says the custodian's whole Batch tree is asynchronous.

    Distinct from an ordinary transient failure, so it gets its own INFO line rather than a DEBUG
    shrug — it is a fact about the platform, not a hiccup. No label is stored, so the probe runs
    again rather than being written off as "this utility has no customer data".
    """
    from custom_components.greenbutton.api import OpenGbDataPendingError
    from custom_components.greenbutton.const import CONF_CUSTOMER_LABEL as LABEL_KEY

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("usage pending (202)"),
    )
    api.fetch_customer = AsyncMock(  # type: ignore[method-assign]
        side_effect=OpenGbDataPendingError("customer pending (202)"),
    )

    entry = _fresh_entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        caplog.at_level(logging.INFO, logger="custom_components.greenbutton"),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    api.fetch_customer.assert_awaited_once()
    assert any(
        "customer feed is deferred as well" in r.getMessage() and r.levelno == logging.INFO
        for r in caplog.records
    )
    # Not written off — an unanswered probe must stay unanswered, not become "no customer data".
    assert LABEL_KEY not in entry.data

    # And the retry does NOT probe again. This is the case that isolates the once-per-deferral
    # guard: no label was stored, so the "already resolved" early return cannot be what stops it.
    # Without this, a five-minute retry loop would double every custodian's request volume for the
    # whole 24 hours it runs.
    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    api.fetch_customer.assert_awaited_once()
    coordinator.cancel_pending_retry()


def _deferring_api(
    listing: UsageResponse | None = None,
    per_meter: dict[str, UsageResponse] | None = None,
    announced: tuple[str, ...] = (),
    rejects_date_filter: bool = False,
) -> OpenGbApi:
    """An API whose subscription-level fetch always defers, but whose resources may answer.

    Mirrors the custodians in issues/10: `Batch/Subscription/{sub}` is an enqueue endpoint that
    answers 202 forever, while the batch it prepares is readable underneath it.
    """
    from custom_components.greenbutton.api import OpenGbDataPendingError

    async def _fetch(**kwargs: object) -> UsageResponse:
        path = kwargs.get("resource_path")
        if path is None:
            raise OpenGbDataPendingError("data pending (202)", resource_paths=announced)
        if path == "UsagePoint":
            if listing is None:
                raise OpenGbDataPendingError("listing pending (202)")
            return listing
        assert isinstance(path, str)
        if rejects_date_filter and kwargs.get("published_min") is not None:
            raise OpenGbApiError(f"404 for {path} with a date filter")
        found = (per_meter or {}).get(path.removeprefix("UsagePoint/"))
        if found is None:
            raise OpenGbApiError(f"no such resource: {path}")
        return found

    api = OpenGbApi(session=None, server_base_url="http://test")  # type: ignore[arg-type]
    api.fetch_usage = AsyncMock(side_effect=_fetch)  # type: ignore[method-assign]
    return api


async def test_a_deferred_batch_is_collected_from_its_usage_points(
    hass: HomeAssistant,
) -> None:
    """A 202 turns into a successful poll by reading the batch the custodian prepared.

    The subscription-level URL is an enqueue endpoint: it answers 202 to every request and never
    serves the dataset, however exactly the URL is repeated (issues/10 — 252 byte-identical
    requests, all 202). The data it prepares is readable at a per-UsagePoint URL underneath it,
    which is derivable rather than something we must be told.
    """
    reading = datetime(2026, 6, 1, tzinfo=UTC)
    api = _deferring_api(
        listing=_response_with_meters({"up1": [], "up2": []}),
        per_meter={
            "up1": _response_with_meters({"up1": [reading]}),
            "up2": _response_with_meters({"up2": [reading]}),
        },
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ) as import_mock:
        response = await coordinator._async_update_data()

    # The poll SUCCEEDED — no UpdateFailed — and both meters' data reached the importer.
    assert {up.usage_point_id for up in response.usage_points} == {"up1", "up2"}
    import_mock.assert_awaited_once()
    assert entry.data[CONF_USAGE_POINT_CURSORS] == {
        "up1": reading.isoformat(),
        "up2": reading.isoformat(),
    }
    # Nothing is left pending: the batch landed, so no frozen window and no fast retry.
    assert CONF_PENDING_PUBLISHED_MIN not in entry.data
    coordinator.cancel_pending_retry()


async def test_a_first_sync_collects_from_the_resources_the_utility_announced(
    hass: HomeAssistant,
) -> None:
    """An entry that has never imported learns its meters from the 202 and collects them.

    open-green-button issues/80: Savage Data has no UsagePoint listing (404), so before the proxy
    relayed the custodian's announcement a first sync had no way to find its meters and waited on
    a 202 forever.
    """
    reading = datetime(2026, 6, 1, tzinfo=UTC)
    api = _deferring_api(
        per_meter={
            "up1": _response_with_meters({"up1": [reading]}),
            "up2": _response_with_meters({"up2": [reading]}),
        },
        announced=("UsagePoint/up1", "UsagePoint/up2"),
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        response = await coordinator._async_update_data()

    assert {up.usage_point_id for up in response.usage_points} == {"up1", "up2"}
    requested = [c.kwargs.get("resource_path") for c in api.fetch_usage.await_args_list]
    assert requested == [None, "UsagePoint/up1", "UsagePoint/up2"], "no listing probe is needed"
    assert CONF_PENDING_PUBLISHED_MIN not in entry.data
    coordinator.cancel_pending_retry()


@pytest.mark.parametrize("debug", [True, False])
async def test_a_collected_resource_body_is_cached_for_diagnostics_only_under_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    debug: bool,
) -> None:
    """The per-UsagePoint body reaches the raw-XML cache when debug logging is on.

    For a custodian that defers every subscription-level fetch (issues/10), the resource
    collection is the only response that ever carries readings, so it is the body diagnostics
    needs — the 202 has none.
    """
    reading = datetime(2026, 6, 1, tzinfo=UTC)
    body = b"<?xml version='1.0'?><feed>up1</feed>"
    api = _deferring_api(
        per_meter={"up1": _response_with_meters({"up1": [reading]})},
        announced=("UsagePoint/up1",),
    )
    deferring_fetch = api.fetch_usage.side_effect

    async def _fetch_feeding_the_sink(**kwargs: object) -> UsageResponse:
        response = await deferring_fetch(**kwargs)
        sink = kwargs.get("raw_xml_sink")
        if sink is not None:
            await sink(body)  # type: ignore[operator]
        return response

    api.fetch_usage.side_effect = _fetch_feeding_the_sink
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        caplog.at_level(
            logging.DEBUG if debug else logging.INFO, logger="custom_components.greenbutton"
        ),
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
    ):
        await coordinator._async_update_data()

    path = Path(xml_cache_path(hass, entry.entry_id))
    if debug:
        assert path.read_bytes() == body
    else:
        assert not path.exists()
    coordinator.cancel_pending_retry()


async def test_announced_resources_win_over_the_meters_already_known(
    hass: HomeAssistant,
) -> None:
    """The announcement is the custodian saying where THIS batch is — it beats our own records.

    A meter the utility re-issued under a new id is the case that matters: the cursor map still
    names the old one, which no longer answers.
    """
    reading = datetime(2026, 6, 2, tzinfo=UTC)
    api = _deferring_api(
        per_meter={"new": _response_with_meters({"new": [reading]})},
        announced=("UsagePoint/new",),
    )
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_USAGE_POINT_CURSORS: {"old": datetime(2026, 6, 1, tzinfo=UTC).isoformat()},
        },
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        response = await coordinator._async_update_data()

    assert {up.usage_point_id for up in response.usage_points} == {"new"}
    requested = [c.kwargs.get("resource_path") for c in api.fetch_usage.await_args_list]
    assert "UsagePoint/old" not in requested
    coordinator.cancel_pending_retry()


async def test_an_announced_resource_is_retried_bare_when_it_rejects_the_date_filter(
    hass: HomeAssistant,
) -> None:
    """The custodian announces its URLs with no query, so that form is tried before giving up.

    Whether a per-UsagePoint URL accepts a date filter at all is unverified. Asking first WITH
    the filter keeps an incremental poll incremental where it is honoured; falling back to the
    announced form means an unfiltered custodian still delivers.
    """
    reading = datetime(2026, 6, 3, tzinfo=UTC)
    api = _deferring_api(
        per_meter={"up1": _response_with_meters({"up1": [reading]})},
        announced=("UsagePoint/up1",),
        rejects_date_filter=True,
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        response = await coordinator._async_update_data()

    assert {up.usage_point_id for up in response.usage_points} == {"up1"}
    per_meter_calls = [
        c.kwargs for c in api.fetch_usage.await_args_list if c.kwargs.get("resource_path")
    ]
    assert [c["published_min"] is None for c in per_meter_calls] == [False, True]
    coordinator.cancel_pending_retry()


async def test_known_meters_are_collected_without_a_listing_request(
    hass: HomeAssistant,
) -> None:
    """An entry that has imported before skips discovery — its cursor map already names its meters.

    That also covers a custodian which used to answer synchronously and starts deferring later,
    where a listing endpoint may not exist to ask.
    """
    reading = datetime(2026, 6, 2, tzinfo=UTC)
    api = _deferring_api(per_meter={"up1": _response_with_meters({"up1": [reading]})})
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_USAGE_POINT_CURSORS: {"up1": datetime(2026, 6, 1, tzinfo=UTC).isoformat()},
        },
    )
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    requested = [c.kwargs.get("resource_path") for c in api.fetch_usage.await_args_list]
    assert "UsagePoint" not in requested, "asked for a listing despite already knowing the meters"
    assert "UsagePoint/up1" in requested
    coordinator.cancel_pending_retry()


async def test_one_failing_meter_does_not_sink_the_others(hass: HomeAssistant) -> None:
    """Meters are collected independently — a failure costs that meter, not the poll.

    Safe precisely because cursors are per meter: the meters that answered advance, and the one
    that didn't keeps its old cursor, so its window simply stays open until it does.
    """
    reading = datetime(2026, 6, 3, tzinfo=UTC)
    api = _deferring_api(
        listing=_response_with_meters({"good": [], "bad": []}),
        per_meter={"good": _response_with_meters({"good": [reading]})},  # "bad" errors
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        response = await coordinator._async_update_data()

    assert {up.usage_point_id for up in response.usage_points} == {"good"}
    assert entry.data[CONF_USAGE_POINT_CURSORS] == {"good": reading.isoformat()}
    coordinator.cancel_pending_retry()


async def test_a_listing_that_carries_readings_is_used_directly(hass: HomeAssistant) -> None:
    """If the listing returns the data itself, take it and skip the per-meter round trips."""
    reading = datetime(2026, 6, 4, tzinfo=UTC)
    api = _deferring_api(listing=_response_with_meters({"up1": [reading]}))

    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        response = await coordinator._async_update_data()

    assert {up.usage_point_id for up in response.usage_points} == {"up1"}
    requested = [c.kwargs.get("resource_path") for c in api.fetch_usage.await_args_list]
    assert "UsagePoint/up1" not in requested
    coordinator.cancel_pending_retry()


async def test_a_failed_collection_leaves_the_deferred_handling_untouched(
    hass: HomeAssistant,
) -> None:
    """When nothing can be collected, the poll behaves exactly as it did before.

    The collection attempt is opportunistic: it can turn a failed poll into a successful one, and
    must never do the reverse. So a custodian that defers everything still gets the frozen window,
    the repair issue and the short retry.
    """
    api = _deferring_api()  # listing defers too, so nothing is collectable
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    with (
        patch(
            "custom_components.greenbutton.coordinator.import_usage_statistics",
            new=AsyncMock(return_value={}),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    assert CONF_PENDING_PUBLISHED_MIN in entry.data
    assert CONF_USAGE_POINT_CURSORS not in entry.data
    coordinator.cancel_pending_retry()


async def test_recent_polls_persist_and_drop_entries_past_retention(hass: HomeAssistant) -> None:
    """Poll history lives in entry data so it survives the restart that usually precedes a
    diagnostics download, and keeps only the last few days."""
    entry = _entry(hass)
    stale = datetime.now(UTC) - POLL_HISTORY_RETENTION - timedelta(hours=1)
    recent = datetime.now(UTC) - timedelta(days=1)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_RECENT_POLLS: [
                {"at": stale.isoformat(), "reading_count": 7},
                {"at": "not a timestamp", "reading_count": 1},
                {"at": recent.isoformat(), "reading_count": 3},
            ],
        },
    )
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)

    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator.async_refresh()
    coordinator.cancel_pending_retry()

    polls = entry.data[CONF_RECENT_POLLS]
    assert polls[0] == {"at": recent.isoformat(), "reading_count": 3}
    assert [poll["reading_count"] for poll in polls] == [3, 0]


# --- Server quirks (`OpenGB-Quirks`) ------------------------------------------------------------
#
# A quirk changes how the feed is scaled, so rows stored under a different quirk set than the one
# a poll arrives with are wrong — and the server can switch a quirk at any time, independent of
# this integration's version.


_ENBRIDGE_QUIRKS = (
    QUIRK_INVERT_USAGE_IF_POSITIVE_MULTIPLIER,
    QUIRK_INVERT_COST_IF_POSITIVE_MULTIPLIER,
)
_ENBRIDGE_QUIRK_STAMP = sorted(_ENBRIDGE_QUIRKS)


def _response_with_quirks(*quirks: str) -> UsageResponse:
    from dataclasses import replace

    response = _response_with_readings(datetime(2026, 10, 25, 5, tzinfo=UTC), cost=0.13)
    return replace(response, quirks=frozenset(quirks))


async def test_a_new_server_quirk_rebuilds_an_entry_with_stored_rows(hass: HomeAssistant) -> None:
    """Enbridge's rows were imported before the inverted-multiplier quirk existed: rebuild them."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, IMPORT_LOGIC_REVISION)
    api = _api_returning(_response_with_quirks(*_ENBRIDGE_QUIRKS))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_exception is None
    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_APPLIED_QUIRKS] == _ENBRIDGE_QUIRK_STAMP


async def test_a_removed_server_quirk_rebuilds_too(hass: HomeAssistant) -> None:
    """Switching a quirk off server-side restates rows that were corrected under it."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, IMPORT_LOGIC_REVISION)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_APPLIED_QUIRKS: _ENBRIDGE_QUIRK_STAMP}
    )
    api = _api_returning(_response_with_quirks())
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert api.fetch_usage.await_count == 2
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_APPLIED_QUIRKS] == []


async def test_a_server_quirk_on_a_new_entry_is_stamped_without_a_rebuild(
    hass: HomeAssistant,
) -> None:
    """Nothing stored predates the quirk, so the first import is already right."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    api = _api_returning(_response_with_quirks(*_ENBRIDGE_QUIRKS))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=False)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()
    clear_mock.assert_not_awaited()
    assert entry.data[CONF_APPLIED_QUIRKS] == _ENBRIDGE_QUIRK_STAMP
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_unchanged_server_quirks_cost_nothing(hass: HomeAssistant) -> None:
    """The steady state: same quirks, current revision — no recorder check, no rebuild."""
    hass.set_state(CoreState.running)
    entry = _entry(hass)
    _stamp(hass, entry, IMPORT_LOGIC_REVISION)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_APPLIED_QUIRKS: _ENBRIDGE_QUIRK_STAMP}
    )
    api = _api_returning(_response_with_quirks(*_ENBRIDGE_QUIRKS))
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats as has_stats_mock, clear as clear_mock, _import:
        await coordinator.async_refresh()

    api.fetch_usage.assert_awaited_once()
    has_stats_mock.assert_not_awaited()
    clear_mock.assert_not_awaited()


# --- bills' meter reads (enbridgeMeterReads) ------------------------------------------------------


def _billed_meter(*bills: tuple[tuple[str, float], tuple[str, float], bool]) -> UsageResponse:
    """One gas meter with no readings, only bills: ((prev date, read), (cur date, read), actual)."""
    summaries = []
    for (prev_day, prev), (cur_day, cur), actual in bills:
        prev_date, cur_date = date.fromisoformat(prev_day), date.fromisoformat(cur_day)
        summaries.append(
            BillingSummary(
                billing_period_start=datetime.combine(prev_date, datetime.min.time(), UTC),
                billing_period_duration_seconds=(cur_date - prev_date).days * 86400,
                bill_last_period_raw=0,
                cost_additional_last_period_raw=0,
                cost_details=[],
                currency_numeric_code=124,
                meter_reads=BillMeterReads(
                    bill_date=cur_date + timedelta(days=3),
                    previous_read_date=prev_date,
                    current_read_date=cur_date,
                    previous_reads=(prev,),
                    current_reads=(cur,),
                    adjustment_factor=1.004,
                    quality_of_reading=19 if actual else 12,
                ),
            )
        )
    up = UsagePoint(usage_point_id="gas", service_kind="GAS", series=[], summaries=summaries)
    return UsageResponse(
        updated=None,
        usage_points=[up],
        new_credentials=None,
        quirks=frozenset({QUIRK_ENBRIDGE_METER_READS}),
    )


async def test_a_billed_meter_cursor_follows_its_bills_and_the_window_its_last_actual_read(
    hass: HomeAssistant,
) -> None:
    """With no IntervalReadings, the cursor moves with the newest bill; the window reaches back to
    the newest actual read, since the estimate after it is restated when the next one arrives."""
    response = _billed_meter(
        (("2026-05-29", 35500.0), ("2026-06-29", 35563.0), False),
        (("2026-06-29", 35563.0), ("2026-07-30", 35584.0), True),
        (("2026-07-30", 35584.0), ("2026-08-29", 35645.0), False),
    )
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, _api_returning(response), entry)
    with patch(
        "custom_components.greenbutton.coordinator.import_usage_statistics",
        new=AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    assert entry.data[CONF_USAGE_POINT_CURSORS] == {"gas": "2026-08-29T00:00:00+00:00"}
    assert entry.data[CONF_METER_READ_ANCHORS] == {"gas": "2026-07-30T00:00:00+00:00"}
    assert (
        coordinator._published_min(datetime(2026, 10, 1, tzinfo=UTC))
        # The anchor less the overlap (Jul 28 17:00 PDT), back to its local midnight.
        == datetime(2026, 7, 28, 7, tzinfo=UTC)
    )


async def test_a_billed_meter_in_hundreds_of_cubic_feet_is_rebuilt_from_a_poll_of_bills_alone(
    hass: HomeAssistant,
) -> None:
    """Revision 10 has to be judged from bills: an Enbridge poll carries no readings any more."""
    from dataclasses import replace

    hass.set_state(CoreState.running)
    response = _billed_meter((("2026-09-22", 5000.0), ("2026-10-21", 5010.0), True))
    [bill] = response.usage_points[0].summaries
    imperial = replace(bill, meter_reads=replace(bill.meter_reads, usage_unadjusted=27.888))
    response.usage_points[0].summaries[:] = [imperial]
    entry = _entry(hass)
    _stamp(hass, entry, 9)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_APPLIED_QUIRKS: [QUIRK_ENBRIDGE_METER_READS]}
    )
    api = _api_returning(response)
    coordinator = GreenButtonCoordinator(hass, api, entry)

    has_stats, clear, _import = _migration_patches(had_statistics=True)
    with has_stats, clear as clear_mock, _import:
        await coordinator.async_refresh()

    assert coordinator.last_exception is None
    assert api.fetch_usage.await_count == 2  # the poll, then the rebuild's full-history re-fetch
    clear_mock.assert_awaited_once_with(hass, entry.entry_id)
    assert entry.data[CONF_IMPORT_LOGIC_REVISION] == IMPORT_LOGIC_REVISION


async def test_bill_reading_mismatches_are_kept_across_polls_and_reset_by_a_rebuild(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)
    start, end = datetime(2026, 5, 30, 4, tzinfo=UTC), datetime(2026, 7, 31, 4, tzinfo=UTC)
    dropped = Mismatch("same_response", start, end, reading=40.0, bill=84.0)
    restated = Mismatch("restated", start, end, reading=63.0, bill=42.0)

    coordinator._record_bill_reading_mismatches(
        {"gas": UsagePointImport(mismatches=[dropped], agreeing=[end])}
    )
    # The next poll re-fetches the same reading (a repeat, not a new row) and restates.
    coordinator._record_bill_reading_mismatches(
        {"gas": UsagePointImport(mismatches=[dropped, restated], agreeing=[end])}
    )
    held = entry.data[CONF_BILL_READING_MISMATCHES]["gas"]
    assert [row["kind"] for row in held["rows"]] == ["same_response", "restated"]
    assert held["agreeing"] == [end.isoformat()]

    coordinator._record_bill_reading_mismatches({"gas": UsagePointImport()}, fresh=True)
    assert entry.data[CONF_BILL_READING_MISMATCHES] == {}


async def test_a_meter_with_daily_readings_is_remembered_as_fine(hass: HomeAssistant) -> None:
    """Once a meter has published readings a day or shorter, bills never restate its stored hours
    — even on a later poll that happens to carry none."""
    entry = _entry(hass)
    coordinator = GreenButtonCoordinator(hass, _api_returning(_empty_response()), entry)
    marked = coordinator._apply_interval_flows(
        _response_with_readings(datetime(2026, 7, 1, tzinfo=UTC))
    )
    assert marked.usage_points[0].fine_readings_seen
    assert entry.data[CONF_FINE_READING_USAGE_POINTS] == ["up1"]

    later = coordinator._apply_interval_flows(
        UsageResponse(
            updated=None,
            usage_points=[UsagePoint("up1", "electricity", [])],
            new_credentials=None,
        )
    )
    assert later.usage_points[0].fine_readings_seen
