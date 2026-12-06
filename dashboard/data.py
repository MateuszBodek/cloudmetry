# [AI-assisted: GitHub Copilot | reviewed & modified by author]
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import duckdb
import pandas as pd
import streamlit as st

from processing_worker.src.config import Settings, create_duckdb_connection

ERROR_CODES_SEED_PATH = (
    Path(__file__).resolve().parents[1]
    / "processing_worker"
    / "dbt_cloudmetry"
    / "seeds"
    / "rusefi_error_codes.csv"
)


@st.cache_resource(show_spinner="Łączenie z lakehouse…")
def get_connection() -> duckdb.DuckDBPyConnection:
    settings = Settings()
    connection = create_duckdb_connection(settings)
    connection.execute("INSTALL delta")
    connection.execute("LOAD delta")
    endpoint = urlparse(settings.endpoint)
    connection.execute(
        "CREATE OR REPLACE SECRET cloudmetry_dashboard_s3 "
        "(TYPE S3, KEY_ID ?, SECRET ?, REGION ?, ENDPOINT ?, "
        "URL_STYLE 'path', USE_SSL ?)",
        [
            settings.access_key,
            settings.secret_key,
            settings.region,
            endpoint.netloc,
            endpoint.scheme == "https",
        ],
    )
    return connection


@st.cache_data(show_spinner="Pobieranie podsumowań przejazdów…", ttl=300)
def load_drive_summaries() -> pd.DataFrame:
    settings = Settings()
    query = """
        SELECT
            f.*,
            dm.drive_date,
            dm.start_timestamp,
            dm.time_of_day_bucket,
            dm.trip_duration_category,
            dm.speed_telemetry_mode,
            dm.is_repark_or_micro_trip_flag,
            dm.is_valid_analytical_drive_flag,
            df.consumption_band,
            df.driving_style_category,
            df.afr_tuning_health_band,
            wc.boost_weather_class,
            wc.ambient_temp_band,
            wc.baro_pressure_band,
            wc.precipitation_status,
            wc.wind_intensity_band,
            tp.warmup_driving_style_category,
            tp.thermal_completion_status,
            tp.intake_heat_soak_regime,
            tp.oil_pressure_health_status,
            tp.low_oil_pressure_damage_risk_flag,
            tp.started_warm_clt_85c_flag,
            tp.started_warm_oil_82c_flag,
            tp.reached_clt_85c_flag,
            tp.reached_oil_82c_flag,
            wc.has_reliable_weather_data_flag
        FROM delta_scan(?) AS f
        LEFT JOIN delta_scan(?) AS dm USING (vehicle_id, drive_id)
        LEFT JOIN delta_scan(?) AS df USING (vehicle_id, drive_id)
        LEFT JOIN delta_scan(?) AS tp USING (vehicle_id, drive_id)
        LEFT JOIN delta_scan(?) AS wc USING (vehicle_id, drive_id)
    """
    return (
        get_connection()
        .execute(
            query,
            [
                settings.gold_drive_summary_table,
                settings.gold_dim_drive_meta_table,
                settings.gold_dim_fuel_profile_table,
                settings.gold_dim_thermal_profile_table,
                settings.gold_dim_weather_conditions_table,
            ],
        )
        .fetchdf()
    )


@st.cache_data(show_spinner="Pobieranie danych telemetrycznych…", ttl=300)
def load_vehicle_telemetry(vehicle_id: str) -> pd.DataFrame:
    uri = Settings().gold_table
    query = """
        SELECT drive_id, elapsed_drive_time_s, effective_speed_kmh
        FROM delta_scan(?)
        WHERE vehicle_id = ?
        ORDER BY drive_id, elapsed_drive_time_s
    """
    return get_connection().execute(query, [uri, vehicle_id]).fetchdf()


@st.cache_data(show_spinner="Liczenie ostrzeżeń pojazdu…", ttl=300)
def load_vehicle_warning_counts(vehicle_id: str) -> pd.DataFrame:
    uri = Settings().gold_table
    query = """
        WITH warning_steps AS (
            SELECT
                drive_id,
                warning_last,
                warning_counter,
                LAST_VALUE(warning_last IGNORE NULLS) OVER (
                    PARTITION BY drive_id
                    ORDER BY sampled_at, source_time_s
                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                ) AS previous_warning_code,
                LAST_VALUE(warning_counter IGNORE NULLS) OVER (
                    PARTITION BY drive_id
                    ORDER BY sampled_at, source_time_s
                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                ) AS previous_warning_count
            FROM delta_scan(?)
            WHERE vehicle_id = ?
        )
        SELECT
            drive_id,
            COUNT(*) FILTER (
                WHERE warning_last > 0
                  AND (
                      previous_warning_code IS NULL
                      OR warning_last <> previous_warning_code
                      OR warning_counter > previous_warning_count
                  )
            ) AS total_warnings_delta
        FROM warning_steps
        GROUP BY drive_id
    """
    return get_connection().execute(query, [uri, vehicle_id]).fetchdf()


@st.cache_data(show_spinner="Pobieranie szczegółów przejazdu…", ttl=300)
def load_drive_telemetry(vehicle_id: str, drive_id: str) -> pd.DataFrame:
    uri = Settings().gold_table
    query = """
        SELECT *
        FROM delta_scan(?)
        WHERE vehicle_id = ? AND drive_id = ?
        ORDER BY elapsed_drive_time_s, source_time_s
    """
    return get_connection().execute(query, [uri, vehicle_id, drive_id]).fetchdf()


@st.cache_data(show_spinner="Pobieranie trasy przejazdu…", ttl=300)
def load_drive_route(vehicle_id: str, drive_id: str) -> pd.DataFrame:
    uri = Settings().gold_table
    query = """
        SELECT
            elapsed_drive_time_s,
            latitude,
            longitude,
            effective_speed_kmh,
            combined_g_force
        FROM delta_scan(?)
        WHERE vehicle_id = ? AND drive_id = ?
          AND latitude BETWEEN -90 AND 90
          AND longitude BETWEEN -180 AND 180
        ORDER BY elapsed_drive_time_s, source_time_s
    """
    return get_connection().execute(query, [uri, vehicle_id, drive_id]).fetchdf()


@st.cache_data(show_spinner="Wczytywanie słownika kodów…", ttl=300)
def load_error_codes() -> pd.DataFrame:
    return pd.read_csv(ERROR_CODES_SEED_PATH)
