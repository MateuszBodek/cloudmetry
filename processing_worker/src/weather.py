from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import requests
from deltalake import DeltaTable
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Settings, create_duckdb_connection
from .delta_ops import is_delta_table, merge_delta

LOGGER = logging.getLogger("processing_worker")
WEATHER_URL = "https://archive-api.open-meteo.com/v1/archive"
RECENT_WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
WARSAW_TIMEZONE = ZoneInfo("Europe/Warsaw")
TODAY_WEATHER_CACHE_TTL = timedelta(minutes=60)
WEATHER_KEYS = ["lat_grid", "lon_grid", "hour_bucket"]


def create_weather_session(settings: Settings) -> requests.Session:
    retry = Retry(
        total=settings.weather_attempts,
        connect=settings.weather_attempts,
        read=settings.weather_attempts,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def fetch_weather(
    locations: pa.Table, settings: Settings, session: requests.Session
) -> pa.Table:
    weather_by_key: dict[
        tuple[float, float, datetime], tuple[Any, Any, Any, Any, Any]
    ] = {}
    failed_requests: list[str] = []
    for location in locations.to_pylist():
        latitude = float(location["lat_grid"])
        longitude = float(location["lon_grid"])
        start_date = location["min_date"]
        end_date = location["max_date"]
        if isinstance(start_date, datetime):
            start_date = start_date.date()
        if isinstance(end_date, datetime):
            end_date = end_date.date()

        today = datetime.now(WARSAW_TIMEZONE).date()
        recent_forecast_start = today - timedelta(days=5)
        use_recent_forecast = (
            recent_forecast_start <= start_date <= today and end_date <= today
        )
        params: dict[str, Any] = {
            "latitude": latitude,
            "longitude": longitude,
            "hourly": (
                "temperature_2m,precipitation,surface_pressure,"
                "relative_humidity_2m,wind_speed_10m"
            ),
            "wind_speed_unit": "ms",
            "timezone": "Europe/Warsaw",
        }
        if use_recent_forecast:
            params["past_days"] = (today - start_date).days + 1
            params["forecast_days"] = 1
            url = RECENT_WEATHER_URL
        else:
            params["start_date"] = start_date.isoformat()
            params["end_date"] = end_date.isoformat()
            url = WEATHER_URL
        try:
            response = session.get(url, params=params, timeout=settings.weather_timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            failed_requests.append(
                f"{latitude},{longitude} {start_date}..{end_date}: {exc}"
            )
            continue
        body = response.json()
        hourly = body.get("hourly")
        if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
            raise ValueError(
                f"Open-Meteo returned an invalid hourly response for "
                f"{latitude}, {longitude}"
            )

        times = hourly["time"]
        temperatures = hourly.get("temperature_2m", [])
        precipitation = hourly.get("precipitation", [])
        surface_pressures = hourly.get("surface_pressure", [])
        relative_humidity = hourly.get("relative_humidity_2m", [])
        wind_speeds = hourly.get("wind_speed_10m", [])
        if not (
            len(times)
            == len(temperatures)
            == len(precipitation)
            == len(surface_pressures)
            == len(relative_humidity)
            == len(wind_speeds)
        ):
            raise ValueError(
                f"Open-Meteo returned mismatched hourly arrays for "
                f"{latitude}, {longitude}"
            )

        for index, timestamp in enumerate(times):
            hour = datetime.fromisoformat(timestamp)
            if hour.tzinfo is None:
                hour = hour.replace(tzinfo=WARSAW_TIMEZONE)
            else:
                hour = hour.astimezone(WARSAW_TIMEZONE)
            hour_bucket = hour.replace(minute=0, second=0, microsecond=0, tzinfo=None)
            weather_by_key[(latitude, longitude, hour_bucket)] = (
                temperatures[index],
                precipitation[index],
                surface_pressures[index],
                relative_humidity[index],
                wind_speeds[index],
            )

    if failed_requests:
        examples = "; ".join(failed_requests[:3])
        omitted = len(failed_requests) - min(len(failed_requests), 3)
        if omitted:
            examples += f"; and {omitted} more"
        LOGGER.warning(
            "Open-Meteo request failed for %d location/date range(s); "
            "continuing without weather for those ranges. Examples: %s",
            len(failed_requests),
            examples,
        )

    keys = list(weather_by_key)
    fetched_at = datetime.now(UTC)
    return pa.table(
        {
            "lat_grid": pa.array([key[0] for key in keys], type=pa.float64()),
            "lon_grid": pa.array([key[1] for key in keys], type=pa.float64()),
            "hour_bucket": pa.array([key[2] for key in keys], type=pa.timestamp("us")),
            "temperature_2m": pa.array(
                [weather_by_key[key][0] for key in keys], type=pa.float64()
            ),
            "precipitation": pa.array(
                [weather_by_key[key][1] for key in keys], type=pa.float64()
            ),
            "surface_pressure_hpa": pa.array(
                [weather_by_key[key][2] for key in keys], type=pa.float64()
            ),
            "relative_humidity_2m": pa.array(
                [weather_by_key[key][3] for key in keys], type=pa.float64()
            ),
            "wind_speed_10m": pa.array(
                [weather_by_key[key][4] for key in keys], type=pa.float64()
            ),
            "fetched_at": pa.array(
                [fetched_at] * len(keys), type=pa.timestamp("us", tz="UTC")
            ),
        }
    )


def _gps_locations(bronze_files: list[str], settings: Settings) -> pa.Table:
    connection = create_duckdb_connection(settings)
    try:
        return connection.execute(
            """
            WITH gps AS (
                SELECT
                    ROUND(
                        TRY_CAST(
                            json_extract_string(data_json, '$.latitude') AS DOUBLE
                        ),
                        2
                    ) AS lat_grid,
                    ROUND(
                        TRY_CAST(
                            json_extract_string(data_json, '$.longitude') AS DOUBLE
                        ),
                        2
                    ) AS lon_grid,
                    CAST(
                        timezone(
                            'Europe/Warsaw',
                            to_timestamp(
                                TRY_CAST(
                                    json_extract_string(
                                        data_json, '$.recorded_at_epoch_s'
                                    ) AS DOUBLE
                                )
                            )
                        ) AS DATE
                    ) AS local_date
                FROM read_parquet(
                    $1,
                    filename = true,
                    union_by_name = true
                )
                WHERE stream = 'gps'
            )
            SELECT
                lat_grid,
                lon_grid,
                MIN(local_date) AS min_date,
                MAX(local_date) AS max_date
            FROM gps
            WHERE lat_grid IS NOT NULL
              AND lon_grid IS NOT NULL
              AND local_date IS NOT NULL
            GROUP BY lat_grid, lon_grid
            """,
            [bronze_files],
        ).to_arrow_table()
    finally:
        connection.close()


def _cached_weather_dates(
    locations: pa.Table, settings: Settings, now: datetime | None = None
) -> set[tuple[float, float, date]]:
    if not locations.num_rows or not is_delta_table(settings.weather_table, settings):
        return set()

    if now is None:
        now_utc = datetime.now(UTC)
    elif now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    else:
        now_utc = now.astimezone(UTC)
    today = now_utc.astimezone(WARSAW_TIMEZONE).date()

    cached_weather = DeltaTable(
        settings.weather_table, storage_options=settings.delta_storage_options
    )
    cached_dataset = cached_weather.to_pyarrow_dataset()
    has_fetched_at = "fetched_at" in cached_dataset.schema.names
    connection = create_duckdb_connection(settings)
    try:
        connection.register("cached_weather", cached_dataset)
        connection.register("requested_locations", locations)
        if has_fetched_at:
            query = """
            SELECT
                requested.lat_grid,
                requested.lon_grid,
                CAST(cached.hour_bucket AS DATE) AS local_date,
                MAX(cached.fetched_at) AS max_fetched_at
            FROM cached_weather AS cached
            INNER JOIN requested_locations AS requested
              ON cached.lat_grid = requested.lat_grid
             AND cached.lon_grid = requested.lon_grid
             AND CAST(cached.hour_bucket AS DATE)
                 BETWEEN requested.min_date AND requested.max_date
            GROUP BY
                requested.lat_grid,
                requested.lon_grid,
                CAST(cached.hour_bucket AS DATE)
            """
        else:
            query = """
            SELECT DISTINCT
                requested.lat_grid,
                requested.lon_grid,
                CAST(cached.hour_bucket AS DATE) AS local_date,
                NULL AS max_fetched_at
            FROM cached_weather AS cached
            INNER JOIN requested_locations AS requested
              ON cached.lat_grid = requested.lat_grid
             AND cached.lon_grid = requested.lon_grid
             AND CAST(cached.hour_bucket AS DATE)
                 BETWEEN requested.min_date AND requested.max_date
            """
        rows = connection.execute(query).fetchall()
    finally:
        connection.close()

    cached_dates = set()
    for latitude, longitude, local_date, max_fetched_at in rows:
        key = (float(latitude), float(longitude), local_date)
        if local_date < today:
            cached_dates.add(key)
        elif local_date == today and max_fetched_at is not None:
            if max_fetched_at.tzinfo is None:
                max_fetched_at = max_fetched_at.replace(tzinfo=UTC)
            else:
                max_fetched_at = max_fetched_at.astimezone(UTC)
            if now_utc - max_fetched_at < TODAY_WEATHER_CACHE_TTL:
                cached_dates.add(key)

    return cached_dates


def _missing_weather_ranges(
    locations: pa.Table, cached_dates: set[tuple[float, float, date]]
) -> pa.Table:
    missing_ranges = []
    for location in locations.to_pylist():
        latitude = float(location["lat_grid"])
        longitude = float(location["lon_grid"])
        first_date = location["min_date"]
        last_date = location["max_date"]
        if isinstance(first_date, datetime):
            first_date = first_date.date()
        if isinstance(last_date, datetime):
            last_date = last_date.date()

        current_date = first_date
        while current_date <= last_date:
            if (latitude, longitude, current_date) in cached_dates:
                current_date += timedelta(days=1)
                continue

            range_start = current_date
            while (
                current_date <= last_date
                and (latitude, longitude, current_date) not in cached_dates
            ):
                current_date += timedelta(days=1)
            missing_ranges.append(
                {
                    "lat_grid": latitude,
                    "lon_grid": longitude,
                    "min_date": range_start,
                    "max_date": current_date - timedelta(days=1),
                }
            )

    return pa.Table.from_pylist(missing_ranges, schema=locations.schema)


def enrich_weather_for_batch(bronze_files: list[str], settings: Settings) -> None:
    locations = _gps_locations(bronze_files, settings)
    if not locations.num_rows:
        LOGGER.info("No GPS locations found for weather enrichment")
        return

    locations = _missing_weather_ranges(
        locations, _cached_weather_dates(locations, settings)
    )
    if not locations.num_rows:
        LOGGER.info("Weather is already cached for all requested location/date ranges")
        return

    session = create_weather_session(settings)
    try:
        weather = fetch_weather(locations, settings, session)
    finally:
        session.close()

    if weather.num_rows:
        LOGGER.info("Upserting %d hourly weather rows", weather.num_rows)
    merge_delta(weather, settings.weather_table, WEATHER_KEYS, [], settings)
