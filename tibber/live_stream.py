"""Manage a home's live measurement subscription."""

from __future__ import annotations

import asyncio
import logging
import random
import time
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
        self._device_ids: list[str] = []
        # Unstreamable devices that are left out of the stream, with the `time.monotonic()` when they are tried again.
        self._excluded_until: dict[str, float] = {}
        self.streaming = False
        self._callback = callback
        self._on_error = on_error
        self._stopping = False
        self.task: asyncio.Task[None] | None = None

    @property
    def stopping(self) -> bool:
        """Return whether the subscriber requested shutdown."""
        return self._stopping

    def start(self) -> None:
        """Start this subscription once."""
        if self.task is not None or self._stopping:
            raise RuntimeError("Subscription already started or stopped")
        self.task = asyncio.create_task(self._run())

    def cancel(self) -> None:
        """Request shutdown independently of watchdog cancellation."""
        if self._stopping:
            return
        self._stopping = True
        self.streaming = False
        if self.task is not None:
            self.task.cancel()

    async def stop(self) -> None:
        """Cancel and wait for the stream to release its connection."""
        self.cancel()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self) -> None:
        """Reconnect until cancelled or a permanent authorization error occurs."""
        while not self._stopping:
            try:
                await self._stream_once()
            except Exception as error:  # noqa: BLE001
                delay = self._retry_delay(error)
                self._previous_unauthorized = isinstance(error, InvalidLoginError)
                self._report(error, stopping=delay is None)
                if delay is None:
                    return
            else:
                self._previous_unauthorized = False
                delay = _reconnect_delay(self._attempt)
            if self._stopping:
                return
            if delay > 0:
                await asyncio.sleep(delay)
            self._attempt += 1

    async def _stream_once(self) -> None:
        """Discover the current devices and dispatch measurements until the connection ends."""
        devices = await self._home.update_live_event_devices()
        if not devices:
            raise RealTimeConsumptionDisabledError(
                f"Home {self._home.home_id} has no live devices, or the token lacks the data-api-meters-read scope",
            )
        now = time.monotonic()
        self._excluded_until = {
            device_id: retry_at for device_id, retry_at in self._excluded_until.items() if retry_at > now
        }
        # If only excluded devices are left, they are tried again early.
        devices = [device for device in devices if device.id not in self._excluded_until] or devices
        if len(devices) > MAX_LIVE_EVENT_DEVICES:
            _LOGGER.warning(
                "Home %s has %d live devices, streaming the first %d",
                self._home.home_id,
                len(devices),
                MAX_LIVE_EVENT_DEVICES,
            )
        self._device_ids = [device.id for device in devices[:MAX_LIVE_EVENT_DEVICES]]
        stream = self._data_api.stream_live_events(self._home.home_id, self._device_ids)
        try:
            async with aclosing(stream):
                while not self._stopping:
                    try:
                        measurement = await self._next_live_measurement(stream)
                    except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError) as error:
                        if not self.streaming:
                            raise
                        # The server cuts long-lived connections, so this ends the connection like a close does.
                        _LOGGER.debug("Live stream of home %s was cut: %r", self._home.home_id, error)
                        break
                    if measurement is None and not self.streaming:
                        _LOGGER.debug("Live stream of home %s ended without a measurement", self._home.home_id)
                    if measurement is None or self._stopping:
                        break
                    self._attempt = 0
                    self.streaming = True
                    self._dispatch(measurement)
                    if self._excluded_until and time.monotonic() >= min(self._excluded_until.values()):
                        # Reconnect to try the excluded device again.
                        break
        finally:
            self.streaming = False

    def _dispatch(self, measurement: LiveMeasurement) -> None:
        """Deliver the original measurement if enrichment fails."""
        try:
            measurement = self._enrich(measurement)
        except Exception:
            _LOGGER.exception("Error enriching a live measurement of home %s", self._home.home_id)
        try:
            self._callback(measurement)
        except Exception:
            _LOGGER.exception("Error in rt_subscribe callback")

    def _retry_delay(self, error: Exception) -> float | None:
        """Return seconds until the next discovery, or None to stop."""
        if isinstance(error, InvalidLoginError):
            return LIVE_SLOW_RETRY_DELAY if self._previous_unauthorized else 0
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
        if error.code == "device_not_streamable" and self._exclude_device(error):
            return _reconnect_delay(self._attempt)
        if error.retry_after is not None:
            return max(error.retry_after, _reconnect_delay(self._attempt))
        if error.transient and error.code != "device_not_streamable":
            return _reconnect_delay(self._attempt)
        return LIVE_SLOW_RETRY_DELAY

    def _exclude_device(self, error: LiveStreamError) -> bool:
        """Leave the device of `error` out of the stream for a while, and return whether other devices remain."""
        if error.device_id not in self._device_ids or len(self._device_ids) == 1:
            return False
        delay = LIVE_SLOW_RETRY_DELAY if error.retry_after is None else error.retry_after
        self._excluded_until[error.device_id] = time.monotonic() + delay
        return True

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
        *,
        stopping: bool,
    ) -> None:
        """Pass a live stream error to `on_error`, or log it when there is none.

        Unexpected errors are always logged, with their traceback.
        """
        if not isinstance(error, _EXPECTED_LIVE_ERRORS):
            _LOGGER.error("Unexpected error in the live stream of home %s", self._home.home_id, exc_info=error)
        elif self._on_error is None:
            _LOGGER.log(
                logging.ERROR if stopping else logging.WARNING,
                "Live stream of home %s: %s: %s, %s",
                self._home.home_id,
                type(error).__name__,
                error,
                "stopping" if stopping else "retrying",
            )
        if self._on_error is not None:
            try:
                self._on_error(error)
            except Exception:
                _LOGGER.exception("Error in rt_subscribe on_error callback")
