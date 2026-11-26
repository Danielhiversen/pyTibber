"""Tests for TibberHome."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
import pytest

import tibber
from tibber.data_api import PriceDetails, PriceInterval, Prices
from tibber.exceptions import (
    FatalHttpExceptionError,
    InsufficientScopeError,
    InvalidLoginError,
    LiveStreamError,
    PricesNotAvailableError,
    RateLimitExceededError,
    RealTimeConsumptionDisabledError,
    RetryableHttpExceptionError,
)
from tibber.home import REAL_TIME_CONSUMPTION_DISABLED_GRACE
from tibber.live_events import LiveEventDevice, LiveMeasurement

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Sequence

    from .conftest import FixedDateTime

HOME_ID = "test-home-id"


def _prices_payload() -> dict[str, Any]:
    """Return a Data API prices payload."""
    return {
        "currency": "NOK",
        "items": [{"time": "2026-05-06T00:00:00+02:00", "consumption": {"price": 1.0}}],
    }


@pytest.fixture
def tibber_connection(mock_websession: MagicMock) -> tibber.Tibber:
    tibber_client = tibber.Tibber(
        access_token="test-token",
        websession=mock_websession,
        user_agent="test",
    )
    tibber_client._user_agent = "test"  # noqa: SLF001
    return tibber_client


@pytest.fixture
def mock_websession() -> MagicMock:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = AsyncMock()
    session.request = AsyncMock(return_value=_json_response(_prices_payload()))
    return session


@pytest.fixture
async def home(tibber_connection: tibber.Tibber, mock_websession: MagicMock) -> tibber.TibberHome:
    """Return a home that already believes real time consumption is enabled.

    The status is seeded through the public API rather than by assigning to the private attribute,
    so the fixture keeps working across refactors. The post mock is replaced afterwards, so that
    tests start from a clean call count.
    """
    home = tibber.TibberHome(HOME_ID, tibber_connection)
    mock_websession.post = _make_status_response(rt_enabled=True)
    await home.update_real_time_consumption_enabled()
    mock_websession.post = AsyncMock()
    return home


def _status_payload(rt_enabled: bool | None, *, with_features: bool = True) -> dict[str, Any]:
    """Return a REAL_TIME_CONSUMPTION_ENABLED payload reporting the given status."""
    home_payload: dict[str, Any] = {"id": HOME_ID}
    if with_features:
        home_payload["features"] = {"realTimeConsumptionEnabled": rt_enabled}
    return {"data": {"viewer": {"home": home_payload}}}


def _json_response(payload: dict[str, Any]) -> MagicMock:
    """Return a mocked 200 JSON response carrying the given payload."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value=payload)
    return mock_response


def _make_status_response(rt_enabled: bool) -> AsyncMock:
    """Return a post mock whose response reports the given real time consumption status."""
    return AsyncMock(return_value=_json_response(_status_payload(rt_enabled)))


async def test_rt_unsubscribe_noop_when_not_subscribed(home: tibber.TibberHome) -> None:
    """Calling rt_unsubscribe on a fresh home must not raise."""
    assert not home.rt_subscription_running
    home.rt_unsubscribe()  # should be a no-op
    assert not home.rt_subscription_running


@pytest.mark.parametrize("enabled", [True, False])
async def test_update_real_time_consumption_enabled_without_prior_info(
    mock_websession: MagicMock,
    tibber_connection: tibber.Tibber,
    enabled: bool,
) -> None:
    """Updating the flag must not require info to be populated first."""
    # A freshly constructed home has a never-read status and no info.
    home = tibber.TibberHome(HOME_ID, tibber_connection)
    assert home.info == {}

    mock_websession.post = _make_status_response(rt_enabled=enabled)

    await home.update_real_time_consumption_enabled()

    assert home.has_real_time_consumption is enabled
    # The method must not mutate info as a side effect.
    assert home.info == {}


async def test_update_real_time_consumption_enabled_ignores_empty_response(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty response must leave has_real_time_consumption unchanged."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value={})
    mock_websession.post = AsyncMock(return_value=mock_response)

    with caplog.at_level(logging.ERROR):
        await home.update_real_time_consumption_enabled()

    assert home.has_real_time_consumption is True
    assert "Could not get real time consumption enabled status." in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"viewer": {"home": {}}},  # missing "features" -> KeyError
        {"viewer": None},  # not subscriptable -> TypeError
    ],
)
async def test_update_real_time_consumption_enabled_handles_malformed_payload(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
    payload: dict,
) -> None:
    """A malformed payload carries no usable information and must not change the last known status."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value={"data": payload})
    mock_websession.post = AsyncMock(return_value=mock_response)

    await home.update_real_time_consumption_enabled()

    # The `home` fixture starts out with a known True status, which a malformed payload
    # must not overwrite.
    assert home.has_real_time_consumption is True


@pytest.mark.parametrize(
    "payload",
    [
        {"viewer": {"home": {}}},  # missing "features" -> KeyError
        {"viewer": None},  # not subscriptable -> TypeError
    ],
)
async def test_update_real_time_consumption_enabled_malformed_payload_stays_unknown(
    tibber_connection: tibber.Tibber,
    mock_websession: MagicMock,
    payload: dict,
) -> None:
    """A malformed payload must leave a never-read status as unknown (None)."""
    fresh_home = tibber.TibberHome(HOME_ID, tibber_connection)

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value={"data": payload})
    mock_websession.post = AsyncMock(return_value=mock_response)

    await fresh_home.update_real_time_consumption_enabled()

    assert fresh_home.has_real_time_consumption is None


async def test_status_false_without_prior_true_sets_false_immediately(
    tibber_connection: tibber.Tibber,
    mock_websession: MagicMock,
) -> None:
    """A False status with no known True resolves to False directly, with no grace period."""
    fresh_home = tibber.TibberHome(HOME_ID, tibber_connection)
    mock_websession.post = _make_status_response(rt_enabled=False)

    await fresh_home.update_real_time_consumption_enabled()

    assert fresh_home.has_real_time_consumption is False


async def test_status_single_false_keeps_true_within_grace(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """A single False status following a known True must keep reporting the last known True."""
    mock_websession.post = _make_status_response(rt_enabled=False)

    await home.update_real_time_consumption_enabled()

    assert home.has_real_time_consumption is True


async def test_status_repeated_false_within_grace_stays_true(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """Repeated False statuses inside the grace period must keep reporting the last known True."""
    mock_websession.post = _make_status_response(rt_enabled=False)

    for _ in range(5):
        await home.update_real_time_consumption_enabled()

    assert home.has_real_time_consumption is True


async def test_status_flips_false_only_strictly_after_grace(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
    frozen_clock: type[FixedDateTime],
) -> None:
    """The status must flip to False only once the grace period has been strictly exceeded."""
    mock_websession.post = _make_status_response(rt_enabled=False)
    armed = dt.datetime(2026, 5, 6, 0, 0, 0, tzinfo=dt.UTC)

    with patch("tibber.home.dt.datetime", frozen_clock):
        frozen_clock.current = armed
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is True

        # Exactly at the boundary the grace period has not been exceeded yet.
        frozen_clock.current = armed + REAL_TIME_CONSUMPTION_DISABLED_GRACE
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is True

        frozen_clock.current = armed + REAL_TIME_CONSUMPTION_DISABLED_GRACE + dt.timedelta(seconds=1)
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is False


async def test_status_true_reading_restarts_grace_period(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
    frozen_clock: type[FixedDateTime],
) -> None:
    """A True status must clear the grace-period timer so a later, unrelated False starts fresh.

    Regression test: a False -> True -> False sequence must not jump straight to a confirmed
    disable just because a timer from an earlier, already-recovered-from False was never cleared.
    """
    armed = dt.datetime(2026, 5, 6, 0, 0, 0, tzinfo=dt.UTC)
    past_grace = REAL_TIME_CONSUMPTION_DISABLED_GRACE + dt.timedelta(seconds=1)

    with patch("tibber.home.dt.datetime", frozen_clock):
        frozen_clock.current = armed
        mock_websession.post = _make_status_response(rt_enabled=False)
        await home.update_real_time_consumption_enabled()

        mock_websession.post = _make_status_response(rt_enabled=True)
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is True

        # Long after the original timer would have expired, a brand new False must get a full
        # fresh grace period rather than flipping on the stale timer.
        mock_websession.post = _make_status_response(rt_enabled=False)
        frozen_clock.current = armed + past_grace
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is True

        frozen_clock.current = armed + past_grace + past_grace
        await home.update_real_time_consumption_enabled()
        assert home.has_real_time_consumption is False


def _info_payload(rt_enabled: bool | None, *, with_features: bool = True) -> dict[str, Any]:
    """Return an UPDATE_INFO payload reporting the given real time consumption status."""
    home_payload: dict[str, Any] = {
        "id": HOME_ID,
        "currentSubscription": {"status": "running"},
    }
    if with_features:
        home_payload["features"] = {"realTimeConsumptionEnabled": rt_enabled}
    return {"data": {"viewer": {"home": home_payload}}}


async def test_update_info_false_status_keeps_true_within_grace(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """A False status from the info query must only arm the timer."""
    mock_websession.post = AsyncMock(return_value=_json_response(_info_payload(rt_enabled=False)))

    await home.update_info()

    assert home.has_real_time_consumption is True


async def test_update_info_malformed_status_is_a_no_op(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """An info payload without a usable status must not change the last known status."""
    mock_websession.post = AsyncMock(
        return_value=_json_response(_info_payload(None, with_features=False)),
    )

    await home.update_info()

    assert home.has_real_time_consumption is True


@pytest.fixture
def home_in_utc_plus_two(home: tibber.TibberHome, tibber_connection: tibber.Tibber) -> tibber.TibberHome:
    tibber_connection.time_zone = dt.timezone(dt.timedelta(hours=2))
    return home


@pytest.fixture
def home_in_oslo(home: tibber.TibberHome, tibber_connection: tibber.Tibber) -> tibber.TibberHome:
    try:
        tibber_connection.time_zone = ZoneInfo("Europe/Oslo")
    except ZoneInfoNotFoundError:
        pytest.skip("No time zone database")
    return home


def _price_item(time: str, price: float | None, **details: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return a Data API price item."""
    return {"time": time, "consumption": {"price": price, **details}}


def _interval(time: str, price: float) -> PriceInterval:
    return PriceInterval(start=dt.datetime.fromisoformat(time), consumption=PriceDetails(price=price))


def _price_intervals(start: str, count: int) -> list[PriceInterval]:
    """Return `count` consecutive 15-minute intervals from `start`, priced by their position."""
    first = dt.datetime.fromisoformat(start)
    return [_interval((first + dt.timedelta(minutes=15 * index)).isoformat(), float(index)) for index in range(count)]


async def test_update_prices_fetches_today_and_tomorrow(
    home_in_utc_plus_two: tibber.TibberHome,
    mock_websession: MagicMock,
    frozen_clock: type[FixedDateTime],
) -> None:
    """Prices are fetched from the start of today, in the home's time zone, and parsed."""
    mock_websession.request = AsyncMock(
        return_value=_json_response(
            {
                "currency": "EUR",
                "items": [
                    {
                        "time": "2026-05-06T00:00:00+02:00",
                        "consumption": {"price": 0.45, "subsidizedPrice": 0.0, "vatPercent": 25},
                        "production": {"price": -0.1, "thirdPartyPrice": 0.02},
                    },
                    _price_item("2026-05-06T00:15:00+02:00", 0.5),
                    _price_item("2026-05-08T00:00:00+02:00", 9.0),
                ],
                "next": None,
            },
        ),
    )

    with patch("tibber.home.dt.datetime", frozen_clock):
        await home_in_utc_plus_two.update_prices()

    assert mock_websession.request.await_args.kwargs["params"] == {"since": "2026-05-05T22:00:00Z"}
    assert home_in_utc_plus_two.prices == [
        PriceInterval(
            start=dt.datetime.fromisoformat("2026-05-06T00:00:00+02:00"),
            consumption=PriceDetails(price=0.45, subsidized_price=0.0, vat_percent=25.0),
            production=PriceDetails(price=-0.1, third_party_price=0.02),
        ),
        _interval("2026-05-06T00:15:00+02:00", 0.5),
    ]
    assert home_in_utc_plus_two.currency == "EUR"
    assert home_in_utc_plus_two.price_unit == "EUR/kWh"


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientError("Network error"),
        InvalidLoginError(401, "Invalid token"),
        RateLimitExceededError(429, "Rate limited", "RATE_LIMITED", 1.0),
    ],
)
async def test_update_prices_raises_and_keeps_prices(
    home: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """A failed price fetch must reach the caller, so it can retry, and keep the known prices."""
    known_prices = [_interval("2026-11-24T00:00:00+01:00", 0.25)]
    home.prices = known_prices
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", AsyncMock(side_effect=error))

    with pytest.raises(type(error)):
        await home.update_prices()

    assert home.prices == known_prices


async def test_update_prices_only_fetches_the_unknown_prices(
    home_in_utc_plus_two: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
    frozen_clock: type[FixedDateTime],
) -> None:
    """Published prices never change, so a later update asks for what follows the known ones."""
    today = _price_intervals("2026-05-06T00:00:00+02:00", 4)
    yesterday = [_interval("2026-05-05T23:45:00+02:00", 9.0)]
    home_in_utc_plus_two.prices = yesterday + today
    new = [_interval("2026-05-06T01:00:00+02:00", 5.0)]
    get_prices = AsyncMock(return_value=Prices(currency="NOK", intervals=new))
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", get_prices)
    since = dt.datetime(2026, 5, 5, 23, 0, tzinfo=dt.UTC)
    end = dt.datetime.fromisoformat("2026-05-08T00:00:00+02:00")

    with patch("tibber.home.dt.datetime", frozen_clock):
        await home_in_utc_plus_two.update_prices()

    get_prices.assert_awaited_once_with(HOME_ID, since, end)
    assert home_in_utc_plus_two.prices == today + new


async def test_update_prices_fetches_nothing_when_the_prices_are_complete(
    home_in_utc_plus_two: tibber.TibberHome,
    mock_websession: MagicMock,
    frozen_clock: type[FixedDateTime],
) -> None:
    """With today's and tomorrow's prices known there is nothing to fetch, but yesterday's prices go."""
    complete = _price_intervals("2026-05-06T00:00:00+02:00", 192)
    home_in_utc_plus_two.prices = [_interval("2026-05-05T23:45:00+02:00", 9.0), *complete]

    with patch("tibber.home.dt.datetime", frozen_clock):
        await home_in_utc_plus_two.update_prices()

    mock_websession.request.assert_not_called()
    assert home_in_utc_plus_two.prices == complete


async def test_update_prices_fetches_a_hole_in_the_known_prices_again(
    home_in_utc_plus_two: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
    frozen_clock: type[FixedDateTime],
) -> None:
    """A price that was missed once is fetched again, together with what follows it."""
    known = _price_intervals("2026-05-06T00:00:00+02:00", 3)
    after_hole = [_interval("2026-05-06T01:00:00+02:00", 7.0)]
    home_in_utc_plus_two.prices = known + after_hole
    new = [_interval("2026-05-06T00:45:00+02:00", 3.0), *after_hole]
    get_prices = AsyncMock(return_value=Prices(currency="NOK", intervals=new))
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", get_prices)

    with patch("tibber.home.dt.datetime", frozen_clock):
        await home_in_utc_plus_two.update_prices()

    assert get_prices.await_args.args[1] == dt.datetime(2026, 5, 5, 22, 45, tzinfo=dt.UTC)
    assert home_in_utc_plus_two.prices == known + new


async def test_update_prices_counts_the_intervals_of_a_summer_time_change(
    home_in_oslo: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
    frozen_clock: type[FixedDateTime],
) -> None:
    """The day that summer time ends has 100 intervals, and the next one to fetch comes after them."""
    day = _price_intervals("2026-10-24T22:00:00+00:00", 100)
    home_in_oslo.prices = day
    get_prices = AsyncMock(return_value=Prices(currency="NOK", intervals=[]))
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", get_prices)

    with patch("tibber.home.dt.datetime", frozen_clock):
        frozen_clock.current = dt.datetime(2026, 10, 25, 12, 0, tzinfo=dt.UTC)
        await home_in_oslo.update_prices()

    assert get_prices.await_args.args[1] == dt.datetime(2026, 10, 25, 23, 0, tzinfo=dt.UTC)
    assert home_in_oslo.prices == day


async def test_update_prices_clears_prices_when_not_available(
    home: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A home without prices gets no prices instead of an error."""
    home.prices = [_interval("2026-11-24T00:00:00+01:00", 0.25)]
    error = PricesNotAvailableError(403, "No prices", "prices-not-available")
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", AsyncMock(side_effect=error))

    await home.update_prices()

    assert home.prices == []


async def test_get_prices_between_the_two_occurrences_of_the_same_hour(
    home_in_oslo: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    mock_websession: MagicMock,
) -> None:
    """The two local 02:00s when summer time ends are an hour apart."""
    start = dt.datetime(2026, 10, 25, 2, tzinfo=tibber_connection.time_zone)
    end = start.replace(fold=1)
    items = [_price_item(f"2026-10-25T02:00:00{offset}", 1.0) for offset in ("+02:00", "+01:00")]
    mock_websession.request = AsyncMock(return_value=_json_response({"items": items}))

    assert await home_in_oslo.get_prices(start, end) == [_interval("2026-10-25T02:00:00+02:00", 1.0)]
    assert mock_websession.request.await_args.kwargs["params"] == {"since": "2026-10-25T00:00:00Z"}


async def test_get_prices_does_not_change_prices(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """Fetching a range of prices returns them without replacing the cached prices."""
    mock_websession.request = AsyncMock(
        return_value=_json_response({"items": [_price_item("2026-01-01T00:00:00+00:00", 1.0)], "next": None}),
    )
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)

    assert await home.get_prices(start, start + dt.timedelta(days=1)) == [
        _interval("2026-01-01T00:00:00+00:00", 1.0),
    ]
    assert home.prices == []


async def test_get_prices_answers_from_the_known_prices(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
) -> None:
    """A range that `prices` has completely is answered without a request, as published prices never change."""
    home.prices = _price_intervals("2026-01-01T00:00:00+00:00", 8)
    start = dt.datetime(2026, 1, 1, 0, 20, tzinfo=dt.UTC)

    assert await home.get_prices(start, start + dt.timedelta(minutes=40)) == home.prices[2:4]
    mock_websession.request.assert_not_awaited()


@pytest.mark.parametrize(
    ("known", "end"),
    [
        (slice(0, 8), dt.datetime(2026, 1, 1, 2, 15, tzinfo=dt.UTC)),
        (slice(2, 8), dt.datetime(2026, 1, 1, 2, tzinfo=dt.UTC)),
        (slice(0, 8, 2), dt.datetime(2026, 1, 1, 2, tzinfo=dt.UTC)),
    ],
    ids=["ends_after_the_known_prices", "starts_before_the_known_prices", "hole_in_the_known_prices"],
)
async def test_get_prices_fetches_a_range_that_the_known_prices_lack(
    home: tibber.TibberHome,
    mock_websession: MagicMock,
    known: slice,
    end: dt.datetime,
) -> None:
    """A range that `prices` doesn't have completely is fetched from the Data API."""
    home.prices = _price_intervals("2026-01-01T00:00:00+00:00", 8)[known]
    fetched = _price_item("2026-01-01T00:00:00+00:00", 9.0)
    mock_websession.request = AsyncMock(return_value=_json_response({"items": [fetched], "next": None}))

    assert await home.get_prices(dt.datetime(2026, 1, 1, tzinfo=dt.UTC), end) == [
        _interval("2026-01-01T00:00:00+00:00", 9.0),
    ]
    mock_websession.request.assert_awaited_once()


async def test_get_prices_rejects_naive_times(home: tibber.TibberHome) -> None:
    """The known prices don't hide the error that the Data API client raises for naive times."""
    home.prices = _price_intervals("2026-01-01T00:00:00+00:00", 8)

    with pytest.raises(ValueError, match="timezone aware"):
        await home.get_prices(dt.datetime(2026, 1, 1), dt.datetime(2026, 1, 1, 1))  # noqa: DTZ001


async def test_current_price_data(
    home: tibber.TibberHome,
    frozen_clock: type[FixedDateTime],
) -> None:
    """The current price and its rank among today's prices, where equal prices share a rank."""
    home.prices = [
        _interval(f"2026-05-06T{time}:00+00:00", price)
        for time, price in {
            "00:00": 0.0,
            "02:00": 1.0,
            "02:15": 3.0,
            "02:30": 2.0,
            "02:45": 2.0,
            "03:00": 4.0,
        }.items()
    ] + [
        PriceInterval(start=dt.datetime(2026, 5, 6, 4, tzinfo=dt.UTC), production=PriceDetails(price=0.2)),
        _interval("2026-05-07T02:30:00+00:00", 0.1),
    ]

    with patch("tibber.home.dt.datetime", frozen_clock):
        price, price_time, price_rank = home.current_price_data()
        current = home.current_price_interval

    assert current == home.prices[3]
    assert price == 2.0
    assert price_time == dt.datetime(2026, 5, 6, 2, 30, tzinfo=dt.UTC)
    assert price_rank == 3 / 6


async def test_current_price_data_without_current_interval(home: tibber.TibberHome) -> None:
    """No current interval gives no price."""
    home.prices = [_interval("2020-01-01T00:00:00+00:00", 1.0)]

    assert home.current_price_interval is None
    assert home.current_price_data() == (None, None, None)


async def test_current_attributes(
    home: tibber.TibberHome,
    frozen_clock: type[FixedDateTime],
) -> None:
    """Today's statistics, also for negative prices, and only for today."""
    home.prices = [
        _interval("2026-05-06T01:00:00+00:00", -2.0),
        _interval("2026-05-06T09:00:00+00:00", -1.0),
        _interval("2026-05-06T21:00:00+00:00", -0.5),
        _interval("2026-05-07T09:00:00+00:00", 5.0),
    ]

    with patch("tibber.home.dt.datetime", frozen_clock):
        attributes = home.current_attributes()

    assert attributes == {
        "max_price": -0.5,
        "avg_price": round(-3.5 / 3, 4),
        "min_price": -2.0,
        "off_peak_1": -2.0,
        "peak": -1.0,
        "off_peak_2": -0.5,
    }


async def test_current_attributes_without_prices(
    home: tibber.TibberHome,
    frozen_clock: type[FixedDateTime],
) -> None:
    """No prices today gives nothing, as zeros would look like real prices."""
    assert home.current_attributes() == {}

    home.prices = [PriceInterval(start=frozen_clock.current, production=PriceDetails(price=1.0))]
    with patch("tibber.home.dt.datetime", frozen_clock):
        assert home.current_attributes() == {}


async def test_price_total_has_the_consumption_prices_by_local_start(home_in_utc_plus_two: tibber.TibberHome) -> None:
    """The deprecated price_total keeps the shape of the GraphQL prices."""
    home_in_utc_plus_two.prices = [
        _interval("2026-05-05T22:00:00+00:00", 0.45),
        PriceInterval(start=dt.datetime.fromisoformat("2026-05-06T00:15:00+02:00"), production=PriceDetails(price=1.0)),
        _interval("2026-05-06T00:30:00+02:00", 0.5),
    ]

    with pytest.deprecated_call(match="price_total"):
        price_total = home_in_utc_plus_two.price_total

    assert price_total == {"2026-05-06T00:00:00+02:00": 0.45, "2026-05-06T00:30:00+02:00": 0.5}


async def test_update_info_and_price_info_updates_the_info_and_the_prices(
    home_in_utc_plus_two: tibber.TibberHome,
    mock_websession: MagicMock,
    frozen_clock: type[FixedDateTime],
) -> None:
    """The deprecated update_info_and_price_info still updates both."""
    info = {"viewer": {"home": {"appNickname": "Home"}}}
    mock_websession.post = AsyncMock(return_value=_json_response({"data": info}))

    with (
        patch("tibber.home.dt.datetime", frozen_clock),
        pytest.deprecated_call(match="update_info_and_price_info"),
    ):
        await home_in_utc_plus_two.update_info_and_price_info()

    assert home_in_utc_plus_two.info == info
    assert home_in_utc_plus_two.prices == [_interval("2026-05-06T00:00:00+02:00", 1.0)]


@pytest.mark.parametrize(
    ("resolution", "prices", "expected"),
    [
        (
            "HOURLY",
            [
                ("2026-05-05T22:00:00Z", 1.0),
                ("2026-05-05T22:15:00Z", 2.0),
                ("2026-05-05T22:30:00Z", 3.0),
                ("2026-05-05T22:45:00Z", 4.0),
                ("2026-05-05T23:00:00Z", 6.0),
            ],
            [("2026-05-06T00:00:00+02:00", 2.5), ("2026-05-06T01:00:00+02:00", 6.0)],
        ),
        (
            "daily",
            [("2026-05-05T21:45:00Z", 1.0), ("2026-05-05T22:00:00Z", 3.0), ("2026-05-05T22:15:00Z", 5.0)],
            [("2026-05-05T00:00:00+02:00", 1.0), ("2026-05-06T00:00:00+02:00", 4.0)],
        ),
        (
            "MONTHLY",
            [("2026-04-30T21:45:00Z", 1.0), ("2026-04-30T22:00:00Z", 3.0), ("2026-05-01T22:00:00Z", 5.0)],
            [("2026-04-01T00:00:00+02:00", 1.0), ("2026-05-01T00:00:00+02:00", 4.0)],
        ),
    ],
)
async def test_get_historic_price_data_averages_the_prices_of_each_period(
    home_in_utc_plus_two: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
    *,
    resolution: str,
    prices: list[tuple[str, float]],
    expected: list[tuple[str, float]],
) -> None:
    """The 15-minute prices are averaged per period of the home's time zone, and a period needs a price."""
    intervals = [_interval(time, price) for time, price in prices]
    # A production price alone isn't a price to pay, so it doesn't make a period of its own.
    intervals.append(PriceInterval(start=dt.datetime(2026, 7, 1, tzinfo=dt.UTC), production=PriceDetails(price=9.0)))
    get_prices = AsyncMock(return_value=Prices(currency="NOK", intervals=intervals))
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", get_prices)
    start = dt.datetime(2026, 4, 1, tzinfo=dt.UTC)
    end = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)

    entries = await home_in_utc_plus_two.get_historic_price_data(start, end, resolution)

    get_prices.assert_awaited_once_with(HOME_ID, start, end)
    assert entries == [{"time": time, "total": total} for time, total in expected]
    assert home_in_utc_plus_two.prices == []


async def test_get_historic_price_data_tells_apart_the_hours_of_a_summer_time_change(
    home_in_oslo: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hour that summer time ends is there twice, and must not become one period."""
    intervals = [_interval("2026-10-25T00:00:00+00:00", 1.0), _interval("2026-10-25T01:00:00+00:00", 3.0)]
    monkeypatch.setattr(
        tibber_connection.data_api,
        "get_prices",
        AsyncMock(return_value=Prices(currency="NOK", intervals=intervals)),
    )
    start = dt.datetime(2026, 10, 25, tzinfo=dt.UTC)

    entries = await home_in_oslo.get_historic_price_data(start, start + dt.timedelta(days=1))

    assert entries == [
        {"time": "2026-10-25T02:00:00+02:00", "total": 1.0},
        {"time": "2026-10-25T02:00:00+01:00", "total": 3.0},
    ]


async def test_get_historic_price_data_rejects_unsupported_resolutions(
    home: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Data API has no weekly or annual prices, so they aren't made up from the 15-minute ones."""
    get_prices = AsyncMock()
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", get_prices)
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)

    with pytest.raises(ValueError, match="Unsupported resolution WEEKLY"):
        await home.get_historic_price_data(start, start + dt.timedelta(days=30), "WEEKLY")

    get_prices.assert_not_awaited()


async def test_get_historic_price_data_raises_when_prices_are_not_available(
    home: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A range before the price history of the home is an error, not an empty list."""
    error = PricesNotAvailableError(403, "Before the history", "prices-not-available")
    monkeypatch.setattr(tibber_connection.data_api, "get_prices", AsyncMock(side_effect=error))
    start = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)

    with pytest.raises(PricesNotAvailableError):
        await home.get_historic_price_data(start, start + dt.timedelta(days=1))


@pytest.mark.parametrize(("country", "currency"), [("SE", "SEK"), ("NO", "NOK"), ("DE", "EUR"), ("XX", "")])
async def test_currency_falls_back_to_country(home: tibber.TibberHome, country: str, currency: str) -> None:
    """The currency is known from the home's country before any prices are fetched."""
    home.info = {"viewer": {"home": {"address": {"country": country}}}}

    assert home.currency == currency


# Live data from the Data API.
#
# `rt_subscribe` runs the live loop in a background task, which waits between connections through
# `tibber.home._sleep`. `_sleeps` replaces that helper with a mock that records the delays without
# waiting and ends the loop by raising CancelledError. Patching `tibber.home.asyncio.sleep` instead
# would replace `asyncio.sleep` everywhere, these tests and pytest-asyncio included. `_sleeps` also
# makes the backoff deterministic by having `random.uniform` return its upper bound.

DEVICE = LiveEventDevice(id="pulse-1", type="tibber pulse")
LIVE_TIME = dt.datetime(2026, 5, 6, 12, 30, tzinfo=dt.UTC)
STAY_OPEN = None
"""A stream script item: the connection stays open without data until it is cancelled."""


def _measurement(**values: Any) -> LiveMeasurement:  # noqa: ANN401
    """Return a 1000 W measurement from the Pulse at 12:30:00Z, with `values` overridden."""
    return LiveMeasurement(**{"device_id": DEVICE.id, "timestamp": LIVE_TIME, "power": 1000.0, **values})


class _ScriptedStream:
    """A fake `stream_live_events` whose connections play scripts.

    A connection yields the measurements of its script and raises its exceptions. It ends normally
    after its last item, unless that item is `STAY_OPEN`. Connections beyond the scripts stay open.
    """

    def __init__(self) -> None:
        self.scripts: list[list[LiveMeasurement | Exception | None]] = []
        self.device_ids: list[list[str]] = []

    async def __call__(self, home_id: str, device_ids: Sequence[str]) -> AsyncIterator[LiveMeasurement]:
        assert home_id == HOME_ID
        self.device_ids.append(list(device_ids))
        connection = len(self.device_ids) - 1
        for item in self.scripts[connection] if connection < len(self.scripts) else [STAY_OPEN]:
            if item is STAY_OPEN:
                await asyncio.Event().wait()
            elif isinstance(item, Exception):
                raise item
            else:
                yield item


@pytest.fixture
def discover(tibber_connection: tibber.Tibber, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Fake the live device discovery, which finds the Pulse."""
    mock = AsyncMock(return_value=[DEVICE])
    monkeypatch.setattr(tibber_connection.data_api, "get_live_event_devices", mock)
    return mock


@pytest.fixture
def stream(tibber_connection: tibber.Tibber, monkeypatch: pytest.MonkeyPatch) -> _ScriptedStream:
    """Fake the live stream with scripted connections."""
    fake = _ScriptedStream()
    monkeypatch.setattr(tibber_connection.data_api, "stream_live_events", fake)
    return fake


@contextlib.contextmanager
def _sleeps(stop_at: int) -> Iterator[AsyncMock]:
    """Record the live loop's sleeps without waiting, and end the loop at sleep number `stop_at`."""
    sleep = AsyncMock(side_effect=[*[None] * (stop_at - 1), asyncio.CancelledError])
    with patch("tibber.home._sleep", sleep), patch("tibber.home.random.uniform", lambda _low, high: high):
        yield sleep


def _delays(sleep: AsyncMock) -> list[float]:
    return [awaited.args[0] for awaited in sleep.await_args_list]


async def _run_live_loop(
    home: tibber.TibberHome,
    callback: Callable[[LiveMeasurement], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> asyncio.Task[None]:
    """Subscribe, wait until the live loop has ended, and return its task."""
    await home.rt_subscribe(callback or MagicMock(), on_error=on_error)
    task = home._rt_task  # noqa: SLF001
    await asyncio.wait([task], timeout=1)
    assert task.done()
    return task


@pytest.mark.usefixtures("discover")
async def test_rt_subscribe_delivers_enriched_measurement(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """The callback gets the enriched measurement, and the subscription is running meanwhile."""
    measurement = _measurement(accumulated_consumption_last_hour=0.5)
    stream.scripts = [[measurement]]
    received: list[tuple[LiveMeasurement, bool]] = []

    def callback(delivered: LiveMeasurement) -> None:
        received.append((delivered, home.rt_subscription_running))

    with _sleeps(stop_at=1):
        task = await _run_live_loop(home, callback)

    enriched = replace(measurement, power_production=0.0, estimated_hour_consumption=1.0)
    assert received == [(enriched, True)]
    assert stream.device_ids == [[DEVICE.id]]
    assert home.live_event_devices == [DEVICE]
    assert task.cancelled()
    assert not home.rt_subscription_running


@pytest.mark.usefixtures("discover", "stream")
async def test_rt_subscribe_twice_raises(home: tibber.TibberHome) -> None:
    """Subscribing while subscribed raises, and after rt_unsubscribe a new subscription starts at once."""
    await home.rt_subscribe(MagicMock())

    with pytest.raises(RuntimeError, match="rt_unsubscribe"):
        await home.rt_subscribe(MagicMock())

    first = home._rt_task  # noqa: SLF001
    home.rt_unsubscribe()
    await home.rt_subscribe(MagicMock())
    second = home._rt_task  # noqa: SLF001
    home.rt_unsubscribe()
    await asyncio.wait([first, second], timeout=1)
    assert first.cancelled()
    assert second.cancelled()


@pytest.mark.usefixtures("discover")
async def test_rt_unsubscribe_cancels_task(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """rt_unsubscribe stops a running subscription at once and ends the live loop."""
    delivered = asyncio.Event()
    stream.scripts = [[_measurement(), STAY_OPEN]]
    await home.rt_subscribe(lambda _: delivered.set())
    await asyncio.wait_for(delivered.wait(), timeout=1)
    assert home.rt_subscription_running
    task = home._rt_task  # noqa: SLF001

    home.rt_unsubscribe()

    assert not home.rt_subscription_running
    await asyncio.wait([task], timeout=1)
    assert task.cancelled()


async def test_rt_loop_caps_devices_at_five(
    home: tibber.TibberHome,
    discover: AsyncMock,
    stream: _ScriptedStream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only the first five live devices are streamed, with a warning about the rest."""
    devices = [LiveEventDevice(id=f"pulse-{n}", type="tibber pulse") for n in range(7)]
    discover.return_value = devices
    stream.scripts = [[]]

    with caplog.at_level(logging.WARNING), _sleeps(stop_at=1):
        await _run_live_loop(home)

    assert stream.device_ids == [[device.id for device in devices[:5]]]
    assert home.live_event_devices == devices
    assert "has 7 live devices, streaming the first 5" in caplog.text


async def test_rt_loop_reconnects_after_stream_end(
    home: tibber.TibberHome,
    discover: AsyncMock,
    stream: _ScriptedStream,
) -> None:
    """A stream that ends is discovered and connected again, with a growing backoff."""
    stream.scripts = [[], []]

    with _sleeps(stop_at=2) as sleep:
        await _run_live_loop(home)

    assert _delays(sleep) == [1 + 1, 1 + 2]
    assert discover.await_count == 2
    assert len(stream.device_ids) == 2


@pytest.mark.usefixtures("discover")
@pytest.mark.parametrize(
    "error",
    [TimeoutError(), aiohttp.ClientConnectionError(), RetryableHttpExceptionError(503, "Service Unavailable")],
    ids=["timeout", "connection", "5xx"],
)
async def test_rt_loop_reconnects_after_timeout(
    home: tibber.TibberHome,
    stream: _ScriptedStream,
    error: Exception,
) -> None:
    """A timeout, connection error or 5xx is reported, and the loop backs off and reconnects."""
    stream.scripts = [[error], [_measurement()]]
    callback = MagicMock()
    errors: list[Exception] = []

    with _sleeps(stop_at=2) as sleep:
        await _run_live_loop(home, callback, errors.append)

    assert errors == [error]
    callback.assert_called_once()
    # The measurement of the second connection resets the backoff.
    assert _delays(sleep) == [1 + 1, 1 + 1]


@pytest.mark.usefixtures("discover")
async def test_rt_loop_evicted_waits_long(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """An evicted stream waits five minutes before it connects again."""
    evictions = [LiveStreamError("evicted", transient=False), LiveStreamError("evicted", transient=False)]
    stream.scripts = [[evictions[0]], [evictions[1]]]
    errors: list[Exception] = []

    with _sleeps(stop_at=2) as sleep:
        await _run_live_loop(home, on_error=errors.append)

    assert _delays(sleep) == [300, 300]
    assert errors == evictions


@pytest.mark.usefixtures("discover")
async def test_rt_loop_transient_uses_retry_after(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """A transient stream error waits as long as the server asks."""
    error = LiveStreamError("upstream_unavailable", transient=True, retry_after=7)
    stream.scripts = [[error]]
    errors: list[Exception] = []

    with _sleeps(stop_at=1) as sleep:
        await _run_live_loop(home, on_error=errors.append)

    assert _delays(sleep) == [7]
    assert errors == [error]


@pytest.mark.parametrize(
    "error",
    [
        LiveStreamError("upstream_unavailable", transient=True),
        LiveStreamError("device_not_streamable", transient=False, device_id=DEVICE.id),
    ],
    ids=["transient", "device_not_streamable"],
)
async def test_rt_loop_stream_error_backs_off(
    home: tibber.TibberHome,
    discover: AsyncMock,
    stream: _ScriptedStream,
    error: LiveStreamError,
) -> None:
    """A transient error without retry_after, or an unstreamable device, backs off and discovers again."""
    stream.scripts = [[error], []]
    errors: list[Exception] = []

    with _sleeps(stop_at=2) as sleep:
        await _run_live_loop(home, on_error=errors.append)

    assert _delays(sleep) == [1 + 1, 1 + 2]
    assert discover.await_count == 2
    assert errors == [error]


@pytest.mark.usefixtures("discover")
async def test_rt_loop_rate_limited_uses_retry_after(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """A rate limited connect waits as long as the rate limit asks."""
    error = RateLimitExceededError(429, "Rate limited", "RATE_LIMITED", 12.5)
    stream.scripts = [[error]]
    errors: list[Exception] = []

    with _sleeps(stop_at=1) as sleep:
        await _run_live_loop(home, on_error=errors.append)

    assert _delays(sleep) == [12.5]
    assert errors == [error]


async def test_rt_loop_no_devices_reports_and_retries(
    home: tibber.TibberHome,
    discover: AsyncMock,
    stream: _ScriptedStream,
) -> None:
    """A home without live devices is reported, and discovery is tried again after 15 minutes."""
    discover.side_effect = [[], [DEVICE]]
    stream.scripts = [[]]
    errors: list[Exception] = []

    with _sleeps(stop_at=2) as sleep:
        await _run_live_loop(home, on_error=errors.append)

    assert [type(error) for error in errors] == [RealTimeConsumptionDisabledError]
    assert _delays(sleep)[0] == 900
    assert discover.await_count == 2
    assert stream.device_ids == [[DEVICE.id]]


@pytest.mark.usefixtures("discover")
async def test_rt_loop_401_retries_once_then_stops(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """A 401 is retried at once with a fresh token, and a second 401 in a row stops the loop."""
    rejections = [InvalidLoginError(401, "Invalid token"), InvalidLoginError(401, "Invalid token")]
    stream.scripts = [[rejections[0]], [rejections[1]]]
    errors: list[Exception] = []

    with _sleeps(stop_at=1) as sleep:
        task = await _run_live_loop(home, on_error=errors.append)

    assert not task.cancelled()
    assert task.exception() is None
    assert len(stream.device_ids) == 2
    sleep.assert_not_awaited()
    assert errors == rejections
    assert not home.rt_subscription_running

    # The stopped loop doesn't count as subscribed, so a new one can start.
    await home.rt_subscribe(MagicMock())
    restarted = home._rt_task  # noqa: SLF001
    home.rt_unsubscribe()
    await asyncio.wait([restarted], timeout=1)
    assert restarted.cancelled()


@pytest.mark.usefixtures("discover")
async def test_rt_loop_401_after_reconnect_retries_again(home: tibber.TibberHome, stream: _ScriptedStream) -> None:
    """Only 401s in a row stop the loop, a connection in between starts the count again."""
    stream.scripts = [
        [InvalidLoginError(401, "Invalid token")],
        [_measurement()],
        [InvalidLoginError(401, "Invalid token")],
        [],
    ]

    with _sleeps(stop_at=2):
        task = await _run_live_loop(home, on_error=MagicMock())

    assert task.cancelled()
    assert len(stream.device_ids) == 4


@pytest.mark.usefixtures("discover")
@pytest.mark.parametrize(
    "error",
    [InsufficientScopeError(403, "Forbidden", "HTTP_403"), FatalHttpExceptionError(404, "Not Found", "NOT_FOUND")],
    ids=["403", "404"],
)
async def test_rt_loop_403_stops(home: tibber.TibberHome, stream: _ScriptedStream, error: Exception) -> None:
    """A missing scope, or another error that retrying can't fix, is reported and stops the loop."""
    stream.scripts = [[error]]
    errors: list[Exception] = []

    with _sleeps(stop_at=1) as sleep:
        task = await _run_live_loop(home, on_error=errors.append)

    assert not task.cancelled()
    assert task.exception() is None
    assert len(stream.device_ids) == 1
    sleep.assert_not_awaited()
    assert errors == [error]


@pytest.mark.usefixtures("discover")
async def test_rt_loop_logs_errors_without_on_error(
    home: tibber.TibberHome,
    stream: _ScriptedStream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without on_error, errors the loop recovers from are warnings, and errors that stop it are errors."""
    stream.scripts = [[TimeoutError()], [InsufficientScopeError(403, "Forbidden", "HTTP_403")]]

    with caplog.at_level(logging.WARNING), _sleeps(stop_at=2):
        task = await _run_live_loop(home)

    assert not task.cancelled()
    assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.ERROR]
    assert "TimeoutError" in caplog.records[0].getMessage()
    assert "InsufficientScopeError" in caplog.records[1].getMessage()


async def test_rt_loop_unexpected_error_backs_off(
    home: tibber.TibberHome,
    discover: AsyncMock,
    stream: _ScriptedStream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error in discovery or the stream is logged with its traceback, reported and backed off."""
    discovery_error = AttributeError("malformed discovery payload")
    stream_error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    discover.side_effect = [discovery_error, [DEVICE], [DEVICE]]
    stream.scripts = [[stream_error], []]
    errors: list[Exception] = []

    with caplog.at_level(logging.ERROR), _sleeps(stop_at=3) as sleep:
        task = await _run_live_loop(home, on_error=errors.append)

    assert task.cancelled()
    assert errors == [discovery_error, stream_error]
    assert _delays(sleep) == [1 + 1, 1 + 2, 1 + 4]
    assert [record.exc_info[1] for record in caplog.records] == [discovery_error, stream_error]


@pytest.mark.usefixtures("discover")
async def test_rt_loop_enrichment_error_backs_off(
    home: tibber.TibberHome,
    stream: _ScriptedStream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A measurement that fails enrichment doesn't reset the backoff, so repeated failures back off further."""
    enrichment_errors = [ValueError("enrichment boom"), ValueError("enrichment boom")]
    monkeypatch.setattr(home, "_enrich_measurement", MagicMock(side_effect=enrichment_errors))
    stream.scripts = [[_measurement()], [_measurement()]]
    callback = MagicMock()
    errors: list[Exception] = []

    with _sleeps(stop_at=2) as sleep:
        task = await _run_live_loop(home, callback, errors.append)

    assert task.cancelled()
    assert errors == enrichment_errors
    callback.assert_not_called()
    assert _delays(sleep) == [1 + 1, 1 + 2]


@pytest.mark.usefixtures("discover")
async def test_rt_callback_exception_does_not_stop_loop(
    home: tibber.TibberHome,
    stream: _ScriptedStream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in the callback is logged, and the next measurements still arrive."""
    stream.scripts = [[_measurement(), _measurement(power=2000.0)]]
    powers: list[float | None] = []

    def callback(measurement: LiveMeasurement) -> None:
        powers.append(measurement.power)
        if len(powers) == 1:
            raise ValueError("callback boom")

    with caplog.at_level(logging.ERROR), _sleeps(stop_at=1):
        task = await _run_live_loop(home, callback)

    assert powers == [1000.0, 2000.0]
    assert task.cancelled()
    assert "Error in rt_subscribe callback" in caplog.text


@pytest.mark.usefixtures("discover")
async def test_rt_on_error_exception_does_not_stop_loop(
    home: tibber.TibberHome,
    stream: _ScriptedStream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in on_error is logged, and the loop carries on."""
    stream.scripts = [[TimeoutError()], []]

    with caplog.at_level(logging.ERROR), _sleeps(stop_at=2):
        task = await _run_live_loop(home, on_error=MagicMock(side_effect=ValueError("on_error boom")))

    assert task.cancelled()
    assert len(stream.device_ids) == 2
    assert "Error in rt_subscribe on_error callback" in caplog.text


def _sse_response(*events: bytes) -> MagicMock:
    """Return a 200 response that streams the given Server-Sent Events."""

    async def content() -> AsyncIterator[bytes]:
        for event in events:
            for line in event.splitlines(keepends=True):
                yield line

    return MagicMock(status=200, content=content(), release=MagicMock())


async def test_rt_loop_refetches_token_each_connect(
    mock_websession: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every connect of the real stream gets a fresh token from the token manager."""
    refresh = AsyncMock(side_effect=["token-1", "token-2"])
    connection = tibber.Tibber(websession=mock_websession, user_agent="test", refresh_access_token=refresh)
    monkeypatch.setattr(connection.data_api, "get_live_event_devices", AsyncMock(return_value=[DEVICE]))
    event = b'event: measurement\ndata: {"deviceId": "pulse-1", "power": 100}\n\n'
    mock_websession.request = AsyncMock(side_effect=lambda *_args, **_kwargs: _sse_response(event))
    home = tibber.TibberHome(HOME_ID, connection)
    callback = MagicMock()

    with _sleeps(stop_at=2):
        await _run_live_loop(home, callback)

    assert refresh.await_count == 2
    authorizations = [awaited.kwargs["headers"]["Authorization"] for awaited in mock_websession.request.await_args_list]
    assert authorizations == ["Bearer token-1", "Bearer token-2"]
    assert callback.call_count == 2


@pytest.mark.parametrize(
    ("time_zone", "expected"),
    [(dt.UTC, 1.499), (dt.timezone(dt.timedelta(hours=5, minutes=30)), 2.499)],
    ids=["utc", "utc+0530"],
)
async def test_enrich_estimated_hour_consumption(
    home: tibber.TibberHome,
    tibber_connection: tibber.Tibber,
    time_zone: dt.tzinfo,
    expected: float,
) -> None:
    """The estimate adds the 5-minute average power for the rest of the hour in the client time zone."""
    tibber_connection.time_zone = time_zone
    home._enrich_measurement(_measurement(power=1000.0))  # noqa: SLF001
    later = _measurement(
        power=3000.0,
        timestamp=LIVE_TIME + dt.timedelta(seconds=2),
        accumulated_consumption_last_hour=0.5,
    )

    assert home._enrich_measurement(later).estimated_hour_consumption == expected  # noqa: SLF001


async def test_enrich_power_zero_when_producing(home: tibber.TibberHome) -> None:
    """A measurement that only reports production consumes nothing."""
    enriched = home._enrich_measurement(_measurement(power=None, power_production=500.0))  # noqa: SLF001

    assert enriched.power == 0.0
    assert enriched.power_production == 500.0


async def test_enrich_production_zero_when_consuming(home: tibber.TibberHome) -> None:
    """A measurement that only reports consumption produces nothing."""
    enriched = home._enrich_measurement(_measurement(power=800.0, power_production=None))  # noqa: SLF001

    assert enriched.power == 800.0
    assert enriched.power_production == 0.0


@pytest.mark.parametrize(("reported", "expected"), [(-3.0, 0.0), (12.5, 12.5), (None, None)])
async def test_enrich_clamps_last_meter_production(
    home: tibber.TibberHome,
    reported: float | None,
    expected: float | None,
) -> None:
    """A negative meter production reading becomes zero."""
    enriched = home._enrich_measurement(_measurement(last_meter_production=reported))  # noqa: SLF001

    assert enriched.last_meter_production == expected


async def test_enrich_power_window_is_per_device(home: tibber.TibberHome) -> None:
    """The estimate of a device averages only the power of that device."""
    home._enrich_measurement(_measurement(device_id="watty-1", power=1000.0))  # noqa: SLF001
    pulse = _measurement(
        power=3000.0,
        timestamp=LIVE_TIME + dt.timedelta(seconds=2),
        accumulated_consumption_last_hour=0.5,
    )

    assert home._enrich_measurement(pulse).estimated_hour_consumption == 1.998  # noqa: SLF001


async def test_enrich_power_window_drops_old_power(home: tibber.TibberHome) -> None:
    """Power older than five minutes drops out of the estimate."""
    home._enrich_measurement(_measurement(power=1000.0))  # noqa: SLF001
    later = _measurement(
        power=3000.0,
        timestamp=LIVE_TIME + dt.timedelta(minutes=5, seconds=1),
        accumulated_consumption_last_hour=0.5,
    )

    assert home._enrich_measurement(later).estimated_hour_consumption == 1.749  # noqa: SLF001


async def test_enrich_updates_peak_hour(home: tibber.TibberHome) -> None:
    """A current hour above the month's peak hour becomes the peak hour."""
    home._hourly_consumption_data.peak_hour = 1.0  # noqa: SLF001

    home._enrich_measurement(_measurement(accumulated_consumption_last_hour=1.234))  # noqa: SLF001
    assert home.peak_hour == 1.23
    assert home.peak_hour_time == LIVE_TIME

    home._enrich_measurement(  # noqa: SLF001
        _measurement(accumulated_consumption_last_hour=0.5, timestamp=LIVE_TIME + dt.timedelta(minutes=1)),
    )
    assert home.peak_hour == 1.23
    assert home.peak_hour_time == LIVE_TIME
