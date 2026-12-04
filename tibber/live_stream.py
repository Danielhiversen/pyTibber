"""Manage a home's live measurement subscription."""

from __future__ import annotations

import asyncio
import logging
import random
from asyncio import sleep as _sleep
from contextlib import aclosing
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import aiohttp

from .exceptions import (
    FatalHttpExceptionError,
    HttpExceptionError,
    InvalidLoginError,
    LiveStreamError,
    RateLimitExceededError,
    RealTimeConsumptionDisabledError,
)
from .live_events import LIVE_RECONNECT_MIN_DELAY, MAX_LIVE_EVENT_DEVICES

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from .data_api import TibberDataAPI
    from .home import TibberHome
    from .live_events import LiveMeasurement

_LOGGER = logging.getLogger(__name__)

LIVE_RECONNECT_MAX_DELAY: Final = 60
EVICTED_RETRY_DELAY: Final = 300
LIVE_SLOW_RETRY_DELAY: Final = 900
# Server pings can keep the connection open after the Pulse goes offline.
LIVE_NO_MEASUREMENT_TIMEOUT: Final = 120

# Errors the live stream is expected to raise. Anything else is logged with its traceback.
_EXPECTED_LIVE_ERRORS: Final = (
    aiohttp.ClientError,
    TimeoutError,
    HttpExceptionError,
    LiveStreamError,
    RealTimeConsumptionDisabledError,
)


def _reconnect_delay(attempt: int) -> float:
    """Return a random backoff for reconnect `attempt`: 1 s plus up to 2**attempt s, at most 1 + 60 s."""
    return LIVE_RECONNECT_MIN_DELAY + random.uniform(0, min(2**attempt, LIVE_RECONNECT_MAX_DELAY))  # noqa: S311


class LiveStream:
    """Discover devices, dispatch measurements and reconnect for one subscription."""

    def __init__(
        self,
        home: TibberHome,
        data_api: TibberDataAPI,
        enrich: Callable[[LiveMeasurement], LiveMeasurement],
        callback: Callable[[LiveMeasurement], None],
        on_error: Callable[[Exception], None] | None,
    ) -> None:
        self._home = home
        self._data_api = data_api
        self._enrich = enrich
        self._attempt = 0
        self._previous_unauthorized = False
        self.streaming = False
        self.task = asyncio.create_task(self._run(callback, on_error))

    def cancel(self) -> None:
        """Request cancellation, including when the task is waiting to reconnect."""
        if not self.task.cancelling():
            self.task.cancel()
        self.streaming = False

    async def stop(self) -> None:
        """Cancel and wait for the stream to release its connection."""
        self.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def _run(
        self,
        callback: Callable[[LiveMeasurement], None],
        on_error: Callable[[Exception], None] | None,
    ) -> None:
        """Reconnect until cancelled or a permanent authorization error occurs."""
        while True:
            try:
                await self._stream_once(callback)
            except Exception as error:  # noqa: BLE001
                delay = self._retry_delay(error)
                self._report(error, on_error, stopping=delay is None)
                if delay is None:
                    return
            else:
                self._previous_unauthorized = False
                delay = _reconnect_delay(self._attempt)
            if delay > 0:
                await _sleep(delay)
            self._attempt = min(self._attempt + 1, LIVE_RECONNECT_MAX_DELAY.bit_length())

    async def _stream_once(self, callback: Callable[[LiveMeasurement], None]) -> None:
        """Discover the current devices and dispatch measurements until the connection ends."""
        devices = await self._home.update_live_event_devices()
        if not devices:
            raise RealTimeConsumptionDisabledError(
                f"Home {self._home.home_id} has no live devices, or the token lacks the data-api-meters-read scope",
            )
        if len(devices) > MAX_LIVE_EVENT_DEVICES:
            _LOGGER.warning(
                "Home %s has %d live devices, streaming the first %d",
                self._home.home_id,
                len(devices),
                MAX_LIVE_EVENT_DEVICES,
            )
        device_ids = [device.id for device in devices[:MAX_LIVE_EVENT_DEVICES]]
        stream = self._data_api.stream_live_events(self._home.home_id, device_ids)
        try:
            async with aclosing(stream):
                while (measurement := await self._next_live_measurement(stream)) is not None:
                    self._attempt = 0
                    self._previous_unauthorized = False
                    self.streaming = True
                    self._dispatch(measurement, callback)
        finally:
            self.streaming = False

    def _dispatch(self, measurement: LiveMeasurement, callback: Callable[[LiveMeasurement], None]) -> None:
        """Deliver the original measurement if enrichment fails."""
        try:
            measurement = self._enrich(measurement)
        except Exception:
            _LOGGER.exception("Error enriching a live measurement of home %s", self._home.home_id)
        try:
            callback(measurement)
        except Exception:
            _LOGGER.exception("Error in rt_subscribe callback")

    def _retry_delay(self, error: Exception) -> float | None:
        """Return seconds until the next discovery, or None to stop."""
        if isinstance(error, InvalidLoginError):
            delay = LIVE_SLOW_RETRY_DELAY if self._previous_unauthorized else 0
            self._previous_unauthorized = True
            return delay
        self._previous_unauthorized = False
        if isinstance(error, HttpExceptionError) and error.status == HTTPStatus.FORBIDDEN:
            return None
        if isinstance(error, RateLimitExceededError):
            return max(error.retry_after, _reconnect_delay(self._attempt))
        if isinstance(error, FatalHttpExceptionError | RealTimeConsumptionDisabledError):
            return LIVE_SLOW_RETRY_DELAY
        if isinstance(error, LiveStreamError):
            return self._stream_error_delay(error)
        return _reconnect_delay(self._attempt)

    def _stream_error_delay(self, error: LiveStreamError) -> float:
        if error.code == "evicted":
            return max(error.retry_after or 0, EVICTED_RETRY_DELAY)
        if error.retry_after is not None:
            return error.retry_after
        if error.transient and error.code != "device_not_streamable":
            return _reconnect_delay(self._attempt)
        return LIVE_SLOW_RETRY_DELAY

    async def _next_live_measurement(self, stream: AsyncGenerator[LiveMeasurement, None]) -> LiveMeasurement | None:
        """Return the next measurement of the stream, or None when the stream has ended.

        :raises TimeoutError: No measurement arrived within `LIVE_NO_MEASUREMENT_TIMEOUT` seconds.
        """
        watchdog = asyncio.timeout(LIVE_NO_MEASUREMENT_TIMEOUT)
        try:
            async with watchdog:
                return await anext(stream, None)
        except TimeoutError:
            if not watchdog.expired():
                # The stream's own timeout, such as the socket read timeout.
                raise
            raise TimeoutError(
                f"No live measurement for home {self._home.home_id} in {LIVE_NO_MEASUREMENT_TIMEOUT} s",
            ) from None

    def _report(
        self,
        error: Exception,
        on_error: Callable[[Exception], None] | None,
        *,
        stopping: bool,
    ) -> None:
        """Pass a live stream error to `on_error`, or log it when there is none.

        Unexpected errors are always logged, with their traceback.
        """
        if not isinstance(error, _EXPECTED_LIVE_ERRORS):
            _LOGGER.error("Unexpected error in the live stream of home %s", self._home.home_id, exc_info=error)
        elif on_error is None:
            _LOGGER.log(
                logging.ERROR if stopping else logging.WARNING,
                "Live stream of home %s: %s: %s, %s",
                self._home.home_id,
                type(error).__name__,
                error,
                "stopping" if stopping else "retrying",
            )
        if on_error is not None:
            try:
                on_error(error)
            except Exception:
                _LOGGER.exception("Error in rt_subscribe on_error callback")
