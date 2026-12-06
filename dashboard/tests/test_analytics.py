import unittest

import numpy as np
import pandas as pd

from dashboard.analytics import (
    acceleration_record,
    acceleration_records,
    format_drive_duration,
)
from dashboard.data import load_error_codes
from dashboard.ui import codes_for_drive, drive_label, error_code_occurrences


class AccelerationRecordTests(unittest.TestCase):
    def test_acceleration_record_prefers_0_to_100(self) -> None:
        samples = [(float(time_s), float(time_s * 10)) for time_s in range(11)]

        self.assertEqual(acceleration_record(samples), ("0–100 km/h", 10.0))

    def test_acceleration_record_falls_back_to_0_to_60(self) -> None:
        samples = [(float(time_s), float(time_s * 8)) for time_s in range(11)]

        self.assertEqual(acceleration_record(samples), ("0–60 km/h", 7.5))

    def test_acceleration_record_falls_back_to_30_to_80(self) -> None:
        samples = [(float(time_s), float(30 + time_s * 5)) for time_s in range(11)]

        self.assertEqual(acceleration_record(samples), ("30–80 km/h", 10.0))

    def test_acceleration_record_does_not_bridge_telemetry_gaps(self) -> None:
        samples = [(0.0, 0.0), (1.0, 20.0), (5.0, 100.0)]

        self.assertIsNone(acceleration_record(samples))

    def test_acceleration_record_accepts_launch_speed_below_15_kmh(self) -> None:
        samples = [(0.0, 12.0), (1.0, 40.0), (2.0, 70.0), (3.0, 100.0)]

        self.assertEqual(acceleration_record(samples), ("0–100 km/h", 3.0))

    def test_acceleration_records_return_each_supported_interval(self) -> None:
        samples = [(float(speed // 10), float(speed)) for speed in range(0, 201, 10)]

        self.assertEqual(
            acceleration_records(samples),
            {
                "0–60 km/h": 6.0,
                "0–100 km/h": 10.0,
                "30–80 km/h": 5.0,
                "100–200 km/h": 10.0,
            },
        )


class DriveDurationFormatTests(unittest.TestCase):
    def test_seconds_are_displayed_as_seconds(self) -> None:
        self.assertEqual(format_drive_duration(45), "45 s")

    def test_minutes_are_displayed_as_minutes_and_seconds(self) -> None:
        self.assertEqual(format_drive_duration(125), "2 min 5 s")

    def test_long_drives_are_displayed_as_hours_and_minutes(self) -> None:
        self.assertEqual(format_drive_duration(3725), "1 h 2 min")

    def test_exact_hour_includes_both_units(self) -> None:
        self.assertEqual(format_drive_duration(3600), "1 h 0 min")

    def test_missing_duration_is_displayed_gracefully(self) -> None:
        self.assertEqual(format_drive_duration(None), "Brak danych")


class DriveErrorCodeTests(unittest.TestCase):
    def test_drive_label_uses_the_recalculated_warning_count(self) -> None:
        row = pd.Series(
            {
                "start_timestamp": pd.Timestamp("2026-10-31T00:05:34Z"),
                "duration_seconds": 1105,
                "total_distance_km": 6.9,
                "driving_style_category": "Mixed Street",
                "boost_weather_class": "Standard Atmosphere",
                "total_warnings_delta": 3,
            }
        )

        label = drive_label("drive-id", {"drive-id": row})

        self.assertIn("ostrzeżenia: 3", label)
        self.assertNotIn("11,906", label)

    def test_decoded_codes_include_descriptions_from_the_current_seed(self) -> None:
        code_table = load_error_codes()
        row = pd.Series({"error_codes": np.array([6037, 9002, 9004, 9351])})

        decoded = codes_for_drive(row, code_table)

        self.assertEqual(len(decoded), 4)
        self.assertTrue(decoded["code_description_pl"].notna().all())
        self.assertTrue(decoded["code_description_pl"].str.len().gt(0).all())

    def test_occurrences_count_warning_activations_not_sample_rows(self) -> None:
        telemetry = pd.DataFrame(
            {
                "sampled_at": pd.date_range("2026-01-01", periods=8, freq="s"),
                "source_time_s": range(8),
                "warning_last": [0, 6037, 6037, None, 6037, 6037, 9002, 9002],
                "warning_counter": [0, 1, 1, None, 0, 1, 2, 2],
                "ign_cut_code": [0, 0, 0, 0, 0, 0, 4, 4],
            }
        )

        occurrences = error_code_occurrences(telemetry).set_index("raw_code_id")

        self.assertEqual(occurrences.loc[6037, "occurrence_count"], 2)
        self.assertEqual(occurrences.loc[6037, "warning_occurrence_count"], 2)
        self.assertEqual(occurrences["warning_occurrence_count"].sum(), 3)
        self.assertEqual(
            occurrences.loc[6037, "first_warning_timestamp"],
            pd.Timestamp(telemetry.loc[1, "sampled_at"], tz="UTC"),
        )
        self.assertEqual(occurrences.loc[6037, "time_after_drive_start_s"], 1.0)
        self.assertEqual(occurrences.loc[9002, "occurrence_count"], 1)
        self.assertEqual(occurrences.loc[9002, "time_after_drive_start_s"], 6.0)
        self.assertEqual(occurrences.loc[4, "occurrence_count"], 1)
        self.assertEqual(occurrences.loc[4, "time_after_drive_start_s"], 6.0)

    def test_decoded_warning_table_includes_occurrence_and_timestamp(self) -> None:
        telemetry = pd.DataFrame(
            {
                "sampled_at": pd.to_datetime(
                    ["2026-01-01T10:00:00Z", "2026-01-01T10:00:01Z"]
                ),
                "source_time_s": [0, 1],
                "warning_last": [6037, 6037],
                "warning_counter": [1, 1],
            }
        )
        occurrences = error_code_occurrences(telemetry)
        decoded = codes_for_drive(
            pd.Series({"error_codes": np.array([6037])}),
            load_error_codes(),
            occurrences,
        )

        self.assertEqual(decoded.loc[0, "occurrence_count"], 1)
        self.assertEqual(
            decoded.loc[0, "first_warning_timestamp"],
            telemetry.loc[0, "sampled_at"],
        )
        self.assertEqual(decoded.loc[0, "time_after_drive_start_s"], 0.0)

    def test_summary_timestamp_string_is_normalized_to_utc(self) -> None:
        timestamp = "2026-10-30T23:05:49.593419+00:00"
        row = pd.Series(
            {
                "first_warning_code_key": 6037,
                "first_warning_timestamp": timestamp,
            }
        )
        code_table = pd.DataFrame(
            {"raw_code_id": [6037], "code_name": ["Test warning"]}
        )

        decoded = codes_for_drive(row, code_table)

        self.assertEqual(
            decoded.loc[0, "first_warning_timestamp"],
            pd.Timestamp(timestamp),
        )

    def test_decodes_codes_returned_as_numpy_array(self) -> None:
        row = pd.Series({"error_codes": np.array([4, 17, 29])})
        code_table = pd.DataFrame(
            {
                "raw_code_id": [4, 17, 29],
                "code_name": ["Code 4", "Code 17", "Code 29"],
            }
        )

        decoded = codes_for_drive(row, code_table)

        self.assertEqual(decoded["raw_code_id"].tolist(), [4, 17, 29])
