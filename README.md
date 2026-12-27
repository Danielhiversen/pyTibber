# pyTibber

[![PyPI version](https://badge.fury.io/py/pyTibber.svg)](https://badge.fury.io/py/pyTibber)
<a href="https://github.com/astral-sh/ruff">
  <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff">
</a>
<a href="https://github.com/pre-commit/pre-commit">
  <img src="https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit&logoColor=white&style=flat-square" alt="pre-commit">
</a>


Python3 library for [Tibber](https://tibber.com/).

Get electricity price and consumption.

If you have a Tibber Pulse or Watty you can see your consumption in real time.

[Buy me a coffee :)](http://paypal.me/dahoiv)


Go to [developer.tibber.com/](https://developer.tibber.com/) to get your API token.

## Install
```
pip3 install pyTibber
```

## Example:

```python
import tibber.const
import tibber
import asyncio


async def start():
  tibber_connection = tibber.Tibber(tibber.const.DEMO_TOKEN, user_agent="change_this")
  await tibber_connection.update_info()
  print(tibber_connection.name)

  home = tibber_connection.get_homes()[0]
  await home.fetch_consumption_data()
  await home.update_info()
  print(home.address1)

  # Prices come from the Tibber Data API, which needs an OAuth access token with the
  # data-api-prices-read scope (https://data-api.tibber.com/docs/prices/), not the demo token.
  # await home.update_prices()  # today and, from about 13:00 CET, tomorrow
  # print(home.current_price_data())  # (price, start time, rank among today's prices)
  # print(home.current_price_interval)  # consumption and production prices, incl. subsidized price
  # await home.get_historic_price_data(start, end, tibber.const.RESOLUTION_DAILY)  # mean price per day

  # await tibber_connection.close_connection()

loop = asyncio.run(start())
```

## Prices and upgrading to 0.40

Prices come from the [Tibber Data API](https://data-api.tibber.com/docs/prices/) instead of GraphQL.
This breaks code that used the GraphQL prices:

- You need an OAuth access token with the `data-api-prices-read` scope. A personal GraphQL token or the demo token
  makes `update_prices()` raise `InvalidLoginError`, and a token without the scope `InsufficientScopeError`.
  A home that has no prices raises nothing, it just has no `prices`.
- `update_info()` no longer fetches prices. Call `update_prices()`. Until you do, there is no error:
  `current_price_data()` returns `(None, None, None)` and `current_attributes()` returns `{}`.
- Removed: `current_price_rank()`. Use `current_price_data()` instead.
- Deprecated: `update_info_and_price_info()` and `price_total`. They keep working on top of the Data API prices, so
  you can upgrade first and migrate after. Use `update_prices()`, `prices`, `prices_for_day()` and
  `current_price_interval` instead. `price_total` has the 15-minute consumption prices, and its keys are
  `datetime.isoformat()` strings in the home's time zone, without the milliseconds GraphQL sent. It can't be assigned
  anymore.
- The prices are 15-minute `PriceInterval`s with `PriceDetails` for consumption and production: `price`,
  `subsidized_price`, `third_party_price` and `vat_percent`. The GraphQL `level`, `energy` and `tax` are gone.
- `get_historic_price_data(start, end, resolution)` takes a time range now, and averages the 15-minute prices per hour,
  day or month. Weekly and annual resolutions are not supported.
- `currency` is the currency of the prices, or until they are fetched the currency of the home's country.
- `current_attributes()` returns `{}` instead of zeros when there are no prices today.


## Example realtime data:

Realtime data (Pulse/Watty) is streamed from the [Tibber Data API](https://data-api.tibber.com/docs/)
as Server-Sent Events. It needs an OAuth access token with the `data-api-meters-read` scope. The demo token
and personal access tokens do not work with the Data API. Without the scope, no live devices are found.

```python
import asyncio

import aiohttp
import tibber

ACCESS_TOKEN = "oauth-access-token-with-data-api-meters-read"


def _callback(measurement: tibber.LiveMeasurement) -> None:
    print(measurement.device_id, measurement.timestamp, measurement.power, measurement.accumulated_consumption)


def _on_error(error: Exception) -> None:
    # For example RealTimeConsumptionDisabledError when the home has no streamable devices.
    # The stream is reconnected automatically.
    print("Live data error:", error)


async def run():
    async with aiohttp.ClientSession() as session:
        tibber_connection = tibber.Tibber(ACCESS_TOKEN, websession=session, user_agent="change_this")
        await tibber_connection.update_info()
        home = tibber_connection.get_homes()[0]

        devices = await home.update_live_event_devices()
        print(devices)

        # Starts a background task and returns immediately.
        await home.subscribe_live_measurements(_callback, on_error=_on_error)
        await asyncio.sleep(60)

        await tibber_connection.rt_disconnect()

asyncio.run(run())
```

Without a `refresh_access_token` callback, the static access token expires after about an hour, and live data
then stops reconnecting successfully.

`rt_subscribe()` and `has_real_time_consumption` are deprecated. They keep working on top of the Data API,
so you can upgrade first and migrate after:

- `rt_subscribe()` streams one meter and still calls back with `{"data": {"liveMeasurement": {...}}}` and the
  GraphQL field names. The timestamp is a `datetime.isoformat()` string in the time zone of the `Tibber`
  object, `powerReactive` is always None, and a measurement without a timestamp is dropped. Use
  `subscribe_live_measurements()` instead, which calls back with a `LiveMeasurement`.
- `has_real_time_consumption` is the GraphQL status of the home after `update_info()`. Use
  `await home.update_live_event_devices()` instead. An empty list means no devices are available to this
  token, which can also indicate a missing `data-api-meters-read` scope.

When discovery returns multiple devices, the home peak comes from hourly consumption data. Individual live
measurements still include the device's own estimate.

`rt_subscription_running` is True only after the first measurement of a connection, and False again
during each reconnect. Before, it was True while the websocket subscription was up.
The Data API's live measurement has no `powerReactive`, so `LiveMeasurement` has no field for it.

Each connection discovers the home's live devices and subscribes to the first five, in the order of their
IDs. Pass `max_devices` to `subscribe_live_measurements` to stream fewer: with `max_devices=1` a home with several meters
always streams the same one, also while that meter is not streamable. The subscription reconnects if the
stream ends or goes two minutes without a measurement. The optional `on_error` callback receives discovery
and stream errors; two minutes without a measurement is a `NoLiveMeasurementError`, which is also a
`TimeoutError`. A connection that ends without an error and before its first measurement is only logged,
at debug level.

The optional `on_state_change` callback receives a `LiveStreamState`: `STREAMING` when a connection delivers
its first measurement, `CONNECTING` when that connection ends, also without an error, and `STOPPED` when the
subscription ends for good. It is not called when you end the subscription yourself.

- A 403 stops the subscription. A first 401 retries immediately so the library can fetch a fresh token.
  Repeated 401s and other permanent client errors retry after 15 minutes.
- Empty discovery and permanent stream errors such as `device_not_streamable` retry after 15 minutes
  by default. If another client takes over the stream (`evicted`), the library waits at least five minutes.
- When `device_not_streamable` names one of several devices, the library reconnects without that device
  and tries it again after 15 minutes, or later if the server asks for it, which briefly interrupts the stream.
- A meter that is offline keeps its connection open without measurements. From the third such connection
  in a row, the library waits 15 minutes before it connects again.
- A 200 response that is not an event stream, such as a proxy's HTML page, is reported as a transient error.
- Transient failures use exponential backoff with jitter. A rate-limited request waits at least as long
  as the reconnect backoff. The library honors positive stream `retryAfter` values within 1 second to 1 hour,
  and also waits at least as long as the reconnect backoff.

The library is used as part of Home Assistant.


