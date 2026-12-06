import tempfile
import unittest
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from dashboard.deletion import rewrite_bronze_file_without_drive


class BronzeDriveDeletionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.connection = duckdb.connect()
        self.addCleanup(self.connection.close)
        self.filesystem = pafs.LocalFileSystem()

    def _create_bronze_file(self, table: pa.Table) -> Path:
        path = Path(self.temporary_directory.name) / "bronze.parquet"
        pq.write_table(table, path)
        return path

    def test_partial_bronze_file_keeps_other_drives_and_rows(self) -> None:
        path = self._create_bronze_file(
            pa.table(
                {
                    "vehicle_id": ["vehicle-a", "vehicle-a", "vehicle-b"],
                    "drive_id": ["drive-delete", "drive-keep", "drive-delete"],
                    "stream": ["gps", "telemetry", "gps"],
                }
            )
        )

        deleted = rewrite_bronze_file_without_drive(
            self.connection,
            self.filesystem,
            str(path),
            str(path),
            "vehicle-a",
            "drive-delete",
        )

        remaining = self.connection.execute(
            "SELECT vehicle_id, drive_id, stream FROM read_parquet(?)",
            [str(path)],
        ).fetchall()
        self.assertEqual(deleted, 1)
        self.assertCountEqual(
            remaining,
            [
                ("vehicle-a", "drive-keep", "telemetry"),
                ("vehicle-b", "drive-delete", "gps"),
            ],
        )

    def test_bronze_file_with_only_target_drive_is_removed(self) -> None:
        path = self._create_bronze_file(
            pa.table(
                {
                    "vehicle_id": ["vehicle-a"],
                    "drive_id": ["drive-delete"],
                    "stream": ["gps"],
                }
            )
        )

        deleted = rewrite_bronze_file_without_drive(
            self.connection,
            self.filesystem,
            str(path),
            str(path),
            "vehicle-a",
            "drive-delete",
        )

        self.assertEqual(deleted, 1)
        self.assertEqual(
            self.filesystem.get_file_info(str(path)).type,
            pafs.FileType.NotFound,
        )
