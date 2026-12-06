# [AI-assisted: GitHub Copilot | reviewed & modified by author]
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import duckdb
import pyarrow.fs as pafs
from deltalake import DeltaTable

from processing_worker.src.config import Settings, create_duckdb_connection
from processing_worker.src.delta_ops import is_delta_table

LOGGER = logging.getLogger(__name__)

DRIVE_TABLE_URIS = (
    "telemetry_table",
    "gps_table",
    "accelerometer_table",
    "gold_table",
    "gold_drive_summary_table",
    "gold_dim_drive_meta_table",
    "gold_dim_weather_conditions_table",
    "gold_dim_fuel_profile_table",
    "gold_dim_thermal_profile_table",
)


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _s3_filesystem(settings: Settings) -> pafs.S3FileSystem:
    endpoint = urlparse(settings.endpoint)
    return pafs.S3FileSystem(
        access_key=settings.access_key,
        secret_key=settings.secret_key,
        region=settings.region,
        endpoint_override=endpoint.netloc,
        scheme=endpoint.scheme,
    )


def _s3_path(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme != "s3" or not parsed.netloc:
        raise ValueError(f"Bronze file is not an S3 URI: {uri}")
    return f"{parsed.netloc}{parsed.path}"


def _count_from_query(
    connection: duckdb.DuckDBPyConnection,
    query: str,
    parameters: list[str] | None = None,
) -> int:
    row = connection.execute(query, parameters or []).fetchone()
    if row is None:
        raise RuntimeError("DuckDB count query returned no result")
    return int(row[0])


def _matching_rows(
    connection: duckdb.DuckDBPyConnection,
    parquet_uri: str,
    vehicle_id: str,
    drive_id: str,
) -> tuple[int, int]:
    source = _sql_string(parquet_uri)
    matching = _count_from_query(
        connection,
        f"""
        SELECT COUNT(*)
        FROM read_parquet({source}, union_by_name = true)
        WHERE vehicle_id = ? AND drive_id = ?
        """,  # noqa: S608
        [vehicle_id, drive_id],
    )
    total = _count_from_query(
        connection,
        f"SELECT COUNT(*) FROM read_parquet({source}, union_by_name = true)",  # noqa: S608
    )
    return matching, total


def rewrite_bronze_file_without_drive(
    connection: duckdb.DuckDBPyConnection,
    filesystem: pafs.FileSystem,
    filesystem_path: str,
    parquet_uri: str,
    vehicle_id: str,
    drive_id: str,
) -> int:
    matching, total = _matching_rows(connection, parquet_uri, vehicle_id, drive_id)
    if matching == 0:
        return 0

    backup_path = f"{filesystem_path}.cloudmetry-backup-{uuid4().hex}"
    if matching == total:
        filesystem.move(filesystem_path, backup_path)
        try:
            filesystem.delete_file(backup_path)
        except Exception as error:
            filesystem.move(backup_path, filesystem_path)
            raise RuntimeError(
                f"Could not remove Bronze file {parquet_uri}; original file restored"
            ) from error
        return matching

    temporary_path = f"{filesystem_path}.cloudmetry-rewrite-{uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix="cloudmetry-drive-delete-") as directory:
        local_path = str(Path(directory) / "remaining.parquet")
        connection.execute(
            f"""
            COPY (
                SELECT *
                FROM read_parquet({_sql_string(parquet_uri)}, union_by_name = true)
                WHERE vehicle_id IS DISTINCT FROM ?
                   OR drive_id IS DISTINCT FROM ?
            )
            TO {_sql_string(local_path)} (FORMAT PARQUET)
            """,  # noqa: S608
            [vehicle_id, drive_id],
        )
        remaining_count = _count_from_query(
            connection,
            f"SELECT COUNT(*) FROM read_parquet({_sql_string(local_path)})",  # noqa: S608
        )
        rewritten_matches = _count_from_query(
            connection,
            f"""
            SELECT COUNT(*)
            FROM read_parquet({_sql_string(local_path)})
            WHERE vehicle_id = ? AND drive_id = ?
            """,  # noqa: S608
            [vehicle_id, drive_id],
        )
        if remaining_count != total - matching or rewritten_matches:
            raise RuntimeError(f"Bronze rewrite validation failed for {parquet_uri}")

        pafs.copy_files(
            local_path,
            temporary_path,
            source_filesystem=pafs.LocalFileSystem(),
            destination_filesystem=filesystem,
        )
        filesystem.move(filesystem_path, backup_path)
        try:
            filesystem.move(temporary_path, filesystem_path)
            remaining_matches, rewritten_total = _matching_rows(
                connection, parquet_uri, vehicle_id, drive_id
            )
            if remaining_matches or rewritten_total != remaining_count:
                raise RuntimeError(
                    f"Bronze replacement validation failed for {parquet_uri}"
                )
        except Exception as error:
            try:
                if (
                    filesystem.get_file_info(filesystem_path).type
                    != pafs.FileType.NotFound
                ):
                    filesystem.delete_file(filesystem_path)
                filesystem.move(backup_path, filesystem_path)
            except Exception as restore_error:
                raise RuntimeError(
                    f"Bronze rewrite failed for {parquet_uri}; original data is "
                    f"preserved at {backup_path}"
                ) from restore_error
            raise RuntimeError(
                f"Bronze rewrite failed for {parquet_uri}; original file restored"
            ) from error
        filesystem.delete_file(backup_path)

    return matching


def _bronze_files_for_drive(
    connection: duckdb.DuckDBPyConnection,
    bronze_glob: str,
    vehicle_id: str,
    drive_id: str,
) -> list[tuple[str, str, int]]:
    files = connection.execute("SELECT file FROM glob(?)", [bronze_glob]).fetchall()
    candidates = []
    for (parquet_uri,) in files:
        matching, _ = _matching_rows(connection, parquet_uri, vehicle_id, drive_id)
        if matching:
            candidates.append((parquet_uri, _s3_path(parquet_uri), matching))
    return candidates


def delete_drive_from_database(vehicle_id: str, drive_id: str) -> dict[str, int]:
    if not vehicle_id or not drive_id:
        raise ValueError("Both vehicle_id and drive_id are required")

    settings = Settings()
    connection = create_duckdb_connection(settings)
    filesystem = _s3_filesystem(settings)
    try:
        bronze_files = _bronze_files_for_drive(
            connection,
            settings.bronze_glob,
            vehicle_id,
            drive_id,
        )

        deleted_bronze_rows = 0
        for parquet_uri, filesystem_path, expected_rows in bronze_files:
            deleted = rewrite_bronze_file_without_drive(
                connection,
                filesystem,
                filesystem_path,
                parquet_uri,
                vehicle_id,
                drive_id,
            )
            if deleted != expected_rows:
                raise RuntimeError(
                    f"Bronze data changed during deletion for {parquet_uri}"
                )
            deleted_bronze_rows += deleted

        predicate = (
            f"vehicle_id = {_sql_string(vehicle_id)} "
            f"AND drive_id = {_sql_string(drive_id)}"
        )
        deleted_delta_rows: dict[str, int] = {}
        for table_name in DRIVE_TABLE_URIS:
            uri = getattr(settings, table_name)
            if not is_delta_table(uri, settings):
                deleted_delta_rows[table_name] = 0
                continue
            result = DeltaTable(
                uri, storage_options=settings.delta_storage_options
            ).delete(predicate)
            deleted_delta_rows[table_name] = int(result.get("num_deleted_rows", 0))

        deleted_delta_rows["bronze_rows"] = deleted_bronze_rows
        return deleted_delta_rows
    finally:
        connection.close()
