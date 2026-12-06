from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pyarrow as pa
import pytest
import requests
from deltalake import DeltaTable, write_deltalake

import processing_worker.src.weather as weather_module
from processing_worker.src.weather import (
    TODAY_WEATHER_CACHE_TTL,
    WARSAW_TIMEZONE,
    WEATHER_KEYS,
    _cached_weather_dates,
    _missing_weather_ranges,
    fetch_weather,
)


def _write_weather_cache(path, rows) -> None:
    write_deltalake(
        str(path),
        pa.table(
            {
                "lat_grid": [row[0] for row in rows],
                "lon_grid": [row[1] for row in rows],
                "hour_bucket": pa.array(
                    [row[2] for row in rows], type=pa.timestamp("us")
                ),
                "fetched_at": pa.array(
                    [row[3] for row in rows],
                    type=pa.timestamp("us", tz="UTC"),
                ),
            }
        ),
    )


def _run_enrichment_with_cache(monkeypatch, cache_path, locations, now: datetime):
    cached_weather_dates = weather_module._cached_weather_dates
    monkeypatch.setattr(weather_module, "_gps_locations", lambda *_: locations)
    monkeypatch.setattr(
        weather_module,
        "_cached_weather_dates",
        lambda requested, settings: cached_weather_dates(requested, settings, now=now),
    )
    monkeypatch.setattr(
        weather_module, "create_duckdb_connection", lambda *_: duckdb.connect()
    )

    session = Mock()
    create_session = Mock(return_value=session)
    fetch = Mock(return_value=pa.table({}))
    merge = Mock()
    monkeypatch.setattr(weather_module, "create_weather_session", create_session)
    monkeypatch.setattr(weather_module, "fetch_weather", fetch)
    monkeypatch.setattr(weather_module, "merge_delta", merge)

    settings = SimpleNamespace(
        weather_table=str(cache_path),
        delta_storage_options={},
        weather_timeout=20,
    )
    weather_module.enrich_weather_for_batch(["bronze.parquet"], settings)
    return create_session, fetch, merge


def test_request_failure_skips_location_and_keeps_successful_weather(caplog) -> None:
    locations = pa.table(
        {
            "lat_grid": [51.1, 51.2],
            "lon_grid": [17.09, 17.1],
            "min_date": [date(2020, 1, 1), date(2020, 1, 1)],
            "max_date": [date(2020, 1, 1), date(2020, 1, 1)],
        }
    )
    response = Mock()
    response.json.return_value = {
        "hourly": {
            "time": ["2020-01-01T12:00"],
            "temperature_2m": [4.0],
            "precipitation": [0.0],
            "surface_pressure": [1000.0],
            "relative_humidity_2m": [80.0],
            "wind_speed_10m": [3.0],
        }
    }
    session = Mock()
    session.get.side_effect = [
        requests.exceptions.RetryError("Open-Meteo returned repeated 503s"),
        response,
    ]

    weather = fetch_weather(locations, SimpleNamespace(weather_timeout=20), session)

    assert weather.num_rows == 1  # noqa: S101
    assert weather.column("lat_grid").to_pylist() == [51.2]  # noqa: S101
    fetched_at = weather.column("fetched_at").to_pylist()[0]
    assert fetched_at.utcoffset() == timedelta(0)  # noqa: S101
    assert weather.schema.field("fetched_at").type == pa.timestamp(  # noqa: S101
        "us", tz="UTC"
    )
    assert "continuing without weather" in caplog.text  # noqa: S101


def test_missing_weather_ranges_skip_cached_days() -> None:
    locations = pa.table(
        {
            "lat_grid": [51.1, 51.2],
            "lon_grid": [17.09, 17.1],
            "min_date": [date(2020, 1, 1), date(2020, 1, 1)],
            "max_date": [date(2020, 1, 4), date(2020, 1, 4)],
        }
    )

    missing = _missing_weather_ranges(
        locations,
        {(51.1, 17.09, date(2020, 1, 2)), (51.1, 17.09, date(2020, 1, 3))},
    )

    assert missing.to_pylist() == [  # noqa: S101
        {
            "lat_grid": 51.1,
            "lon_grid": 17.09,
            "min_date": date(2020, 1, 1),
            "max_date": date(2020, 1, 1),
        },
        {
            "lat_grid": 51.1,
            "lon_grid": 17.09,
            "min_date": date(2020, 1, 4),
            "max_date": date(2020, 1, 4),
        },
        {
            "lat_grid": 51.2,
            "lon_grid": 17.1,
            "min_date": date(2020, 1, 1),
            "max_date": date(2020, 1, 4),
        },
    ]


def test_enrichment_skips_current_day_within_ttl(monkeypatch, tmp_path) -> None:
    now = datetime.now(UTC)
    today = now.astimezone(WARSAW_TIMEZONE).date()
    cache_path = tmp_path / "weather"
    _write_weather_cache(
        cache_path,
        [
            (
                51.1,
                17.09,
                datetime.combine(today, datetime.min.time()),
                now - (TODAY_WEATHER_CACHE_TTL - timedelta(minutes=40)),
            )
        ],
    )
    locations = pa.table(
        {
            "lat_grid": [51.1],
            "lon_grid": [17.09],
            "min_date": [today],
            "max_date": [today],
        }
    )

    create_session, fetch, merge = _run_enrichment_with_cache(
        monkeypatch, cache_path, locations, now
    )

    create_session.assert_not_called()  # noqa: S101
    fetch.assert_not_called()  # noqa: S101
    merge.assert_not_called()  # noqa: S101


def test_cached_weather_dates_supports_legacy_schema_without_fetched_at(
    tmp_path, monkeypatch
) -> None:
    cache_path = tmp_path / "weather"
    write_deltalake(
        str(cache_path),
        pa.table(
            {
                "lat_grid": [51.1, 51.1, 51.2],
                "lon_grid": [17.09, 17.09, 17.1],
                "hour_bucket": pa.array(
                    [
                        datetime(2020, 1, 1),
                        datetime(2020, 1, 2),
                        datetime(2020, 1, 1),
                    ],
                    type=pa.timestamp("us"),
                ),
            }
        ),
    )
    locations = pa.table(
        {
            "lat_grid": [51.1],
            "lon_grid": [17.09],
            "min_date": [date(2020, 1, 1)],
            "max_date": [date(2020, 1, 4)],
        }
    )
    monkeypatch.setattr(weather_module, "is_delta_table", lambda *_: True)
    monkeypatch.setattr(
        weather_module, "create_duckdb_connection", lambda *_: duckdb.connect()
    )

    cached_dates = _cached_weather_dates(
        locations,
        SimpleNamespace(
            weather_table=str(cache_path),
            delta_storage_options={},
        ),
        now=datetime(2020, 1, 2, 12, tzinfo=UTC),
    )

    assert cached_dates == {(51.1, 17.09, date(2020, 1, 1))}  # noqa: S101


def test_weather_upsert_adds_fetched_at_to_legacy_delta_schema(tmp_path) -> None:
    cache_path = tmp_path / "weather"
    hour_bucket = datetime(2020, 1, 2, 8)
    write_deltalake(
        str(cache_path),
        pa.table(
            {
                "lat_grid": [51.1],
                "lon_grid": [17.09],
                "hour_bucket": pa.array([hour_bucket], type=pa.timestamp("us")),
                "temperature_2m": [4.0],
            }
        ),
    )
    fetched_at = datetime(2020, 1, 2, 12, tzinfo=UTC)
    weather_module.merge_delta(
        pa.table(
            {
                "lat_grid": [51.1],
                "lon_grid": [17.09],
                "hour_bucket": pa.array([hour_bucket], type=pa.timestamp("us")),
                "temperature_2m": [5.0],
                "fetched_at": pa.array([fetched_at], type=pa.timestamp("us", tz="UTC")),
            }
        ),
        str(cache_path),
        WEATHER_KEYS,
        [],
        SimpleNamespace(delta_storage_options={}),
    )

    updated = DeltaTable(str(cache_path)).to_pyarrow_dataset().to_table()

    assert "fetched_at" in updated.schema.names  # noqa: S101
    assert updated.column("fetched_at").to_pylist() == [fetched_at]  # noqa: S101


def test_missing_ranges_include_today_after_cached_history() -> None:
    today = date(2020, 1, 2)
    locations = pa.table(
        {
            "lat_grid": [51.1],
            "lon_grid": [17.09],
            "min_date": [date(2020, 1, 1)],
            "max_date": [today],
        }
    )

    missing = _missing_weather_ranges(
        locations,
        {(51.1, 17.09, date(2020, 1, 1))},
    )

    assert missing.to_pylist() == [  # noqa: S101
        {
            "lat_grid": 51.1,
            "lon_grid": 17.09,
            "min_date": today,
            "max_date": today,
        }
    ]


def test_cache_ttl_uses_max_fetched_at_and_never_expires_history(
    tmp_path, monkeypatch
) -> None:
    now = datetime(2020, 1, 2, 12, tzinfo=UTC)
    today = now.astimezone(WARSAW_TIMEZONE).date()
    history = today - timedelta(days=1)
    cache_path = tmp_path / "weather"
    _write_weather_cache(
        cache_path,
        [
            (
                51.1,
                17.09,
                datetime.combine(today, datetime.min.time()),
                now - TODAY_WEATHER_CACHE_TTL - timedelta(minutes=5),
            ),
            (
                51.1,
                17.09,
                datetime.combine(today, datetime.min.time()) + timedelta(hours=1),
                now - timedelta(minutes=20),
            ),
            (
                51.2,
                17.1,
                datetime.combine(today, datetime.min.time()),
                now - TODAY_WEATHER_CACHE_TTL - timedelta(minutes=5),
            ),
            (
                51.3,
                17.11,
                datetime.combine(today, datetime.min.time()),
                None,
            ),
            (
                51.4,
                17.12,
                datetime.combine(history, datetime.min.time()),
                now - timedelta(days=30),
            ),
        ],
    )
    locations = pa.table(
        {
            "lat_grid": [51.1, 51.2, 51.3, 51.4],
            "lon_grid": [17.09, 17.1, 17.11, 17.12],
            "min_date": [today, today, today, history],
            "max_date": [today, today, today, history],
        }
    )
    monkeypatch.setattr(
        weather_module, "create_duckdb_connection", lambda *_: duckdb.connect()
    )

    cached_dates = _cached_weather_dates(
        locations,
        SimpleNamespace(
            weather_table=str(cache_path),
            delta_storage_options={},
        ),
        now=now,
    )

    assert cached_dates == {  # noqa: S101
        (51.1, 17.09, today),
        (51.4, 17.12, history),
    }


@pytest.mark.parametrize(
    "fetched_at_age",
    [TODAY_WEATHER_CACHE_TTL + timedelta(minutes=5), None],
    ids=["expired", "missing-fetched-at"],
)
def test_enrichment_refetches_expired_or_untimestamped_today(
    fetched_at_age, monkeypatch, tmp_path
) -> None:
    now = datetime.now(UTC)
    today = now.astimezone(WARSAW_TIMEZONE).date()
    fetched_at = None if fetched_at_age is None else now - fetched_at_age
    cache_path = tmp_path / "weather"
    _write_weather_cache(
        cache_path,
        [
            (
                51.1,
                17.09,
                datetime.combine(today, datetime.min.time()),
                fetched_at,
            )
        ],
    )
    locations = pa.table(
        {
            "lat_grid": [51.1],
            "lon_grid": [17.09],
            "min_date": [today],
            "max_date": [today],
        }
    )

    create_session, fetch, merge = _run_enrichment_with_cache(
        monkeypatch, cache_path, locations, now
    )

    create_session.assert_called_once()  # noqa: S101
    fetch.assert_called_once()  # noqa: S101
    merge.assert_called_once()  # noqa: S101
    assert fetch.call_args.args[0].to_pylist() == [  # noqa: S101
        {
            "lat_grid": 51.1,
            "lon_grid": 17.09,
            "min_date": today,
            "max_date": today,
        }
    ]


def test_mixed_range_refetches_only_today_when_ttl_expired(
    monkeypatch, tmp_path
) -> None:
    now = datetime(2020, 1, 2, 12, tzinfo=UTC)
    today = now.astimezone(WARSAW_TIMEZONE).date()
    history = today - timedelta(days=1)
    cache_path = tmp_path / "weather"
    _write_weather_cache(
        cache_path,
        [
            (
                51.1,
                17.09,
                datetime.combine(history, datetime.min.time()),
                now - timedelta(days=30),
            ),
            (
                51.1,
                17.09,
                datetime.combine(today, datetime.min.time()),
                now - TODAY_WEATHER_CACHE_TTL - timedelta(minutes=5),
            ),
        ],
    )
    locations = pa.table(
        {
            "lat_grid": [51.1],
            "lon_grid": [17.09],
            "min_date": [history],
            "max_date": [today],
        }
    )

    _, fetch, _ = _run_enrichment_with_cache(monkeypatch, cache_path, locations, now)

    assert fetch.call_args.args[0].to_pylist() == [  # noqa: S101
        {
            "lat_grid": 51.1,
            "lon_grid": 17.09,
            "min_date": today,
            "max_date": today,
        }
    ]
