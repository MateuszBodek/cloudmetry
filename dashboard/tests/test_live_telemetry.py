import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from dashboard.live_view.page import (
    _elapsed_label,
    _make_live_chart,
    _sample_age_label,
    _warning_peak,
)
from dashboard.live_view.store import LiveTelemetryStore


class LiveTelemetryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LiveTelemetryStore(
            error_codes={
                9004: {
                    "raw_code_id": "9004",
                    "code_name": "CUSTOM_TEST_ERROR",
                    "code_description_pl": "Opis testowego błędu ECU.",
                    "severity_level": "WARN",
                }
            }
        )

    def _frame(
        self,
        source_time: int,
        data: dict[str, object],
        *,
        drive_id: str = "drive-1",
        stream: str = "telemetry",
        vehicle_id: str = "test-01",
    ) -> bytes:
        return json.dumps(
            {
                "vehicle_id": vehicle_id,
                "drive_id": drive_id,
                "stream": stream,
                "source_time_s": source_time,
                "sampled_at": f"2026-11-08T00:00:{source_time:02d}+00:00",
                "generated_at": "2026-11-08T00:00:00+00:00",
                "data": data,
            }
        ).encode()

    def test_duplicate_qos_frame_is_ignored(self) -> None:
        frame = self._frame(1, {"CLT": 90})
        received_at = datetime(2026, 11, 8, 0, 0, 0, tzinfo=UTC)

        topic = "cloudmetry/vehicle/test-01/telemetry"
        self.assertTrue(
            self.store.process_payload(topic, frame, received_at=received_at)
        )
        self.assertFalse(self.store.process_payload(topic, frame))
        self.assertEqual(len(self.store.history_buffer), 1)
        self.assertEqual(
            self.store.latest_state["generated_at"],
            "2026-11-08T00:00:00+00:00",
        )
        self.assertEqual(
            self.store.latest_state["received_at"],
            received_at.isoformat(),
        )

    def test_three_point_median_suppresses_a_single_sensor_outlier(self) -> None:
        readings = (300.0, 4000.0, 300.0)
        for timestamp, pressure in enumerate(readings):
            self.store.process_payload(
                "cloudmetry/vehicle/test-01/telemetry",
                self._frame(timestamp, {"Oil Pressure": pressure}),
            )

        self.assertEqual(
            self.store.latest_state["oil_pressure"],
            3.0,
        )

    def test_oil_pressure_is_converted_from_published_kpa_to_bar(self) -> None:
        for timestamp in range(3):
            self.store.process_payload(
                "cloudmetry/vehicle/test-01/telemetry",
                self._frame(timestamp, {"RPM": 1000, "Oil Pressure": 50}),
            )

        self.assertEqual(self.store.latest_state["oil_pressure"], 0.5)
        self.assertIn("threshold:oil_pressure_crit", self.store.latched_warnings)

    def test_vehicle_speed_alias_and_boost_are_derived_from_map(self) -> None:
        self.store.process_payload(
            "cloudmetry/vehicle/test-01/telemetry",
            self._frame(
                1,
                {
                    "Vehicle Speed": 80,
                    "MAP": 150,
                    "baroPressure": 100,
                },
            ),
        )

        self.assertEqual(self.store.latest_state["speed_kph"], 80)
        self.assertEqual(self.store.latest_state["boost"], 0.5)

    def test_single_zero_speed_sample_does_not_replace_last_speed(self) -> None:
        topic = "cloudmetry/vehicle/test-01/telemetry"
        for timestamp, speed in enumerate((60, 0, 60)):
            self.store.process_payload(
                topic,
                self._frame(timestamp, {"Vehicle Speed": speed}),
            )
            self.assertEqual(self.store.latest_state["speed_kph"], 60)

    def test_two_consecutive_zero_speed_samples_confirm_a_stop(self) -> None:
        topic = "cloudmetry/vehicle/test-01/telemetry"
        for timestamp, speed in enumerate((60, 0, 0)):
            self.store.process_payload(
                topic,
                self._frame(timestamp, {"Vehicle Speed": speed}),
            )

        self.assertEqual(self.store.latest_state["speed_kph"], 0)

    def test_speed_increases_without_waiting_for_three_samples(self) -> None:
        topic = "cloudmetry/vehicle/test-01/telemetry"
        self.store.process_payload(topic, self._frame(0, {"Vehicle Speed": 0}))
        self.store.process_payload(topic, self._frame(1, {"Vehicle Speed": 60}))

        self.assertEqual(self.store.latest_state["speed_kph"], 60)

    def test_threshold_warning_requires_three_consecutive_filtered_samples(
        self,
    ) -> None:
        for timestamp in range(2):
            self.store.process_payload(
                "cloudmetry/vehicle/test-01/telemetry",
                self._frame(timestamp, {"CLT": 110}),
            )
        self.assertFalse(self.store.latched_warnings)

        self.store.process_payload(
            "cloudmetry/vehicle/test-01/telemetry",
            self._frame(2, {"CLT": 110}),
        )
        self.assertIn("threshold:clt_crit", self.store.latched_warnings)

    def test_missing_sensor_samples_hold_recent_values_for_at_most_two_seconds(
        self,
    ) -> None:
        topic = "cloudmetry/vehicle/test-01/telemetry"
        with patch(
            "dashboard.live_view.store.time.monotonic",
            side_effect=(10.0, 11.5, 11.99, 12.01),
        ):
            self.store.process_payload(
                topic,
                self._frame(
                    0,
                    {"MAP": 140, "baroPressure": 100, "Vehicle Speed": 60},
                ),
            )
            self.store.process_payload(topic, self._frame(1, {}))
            self.assertEqual(self.store.latest_state["boost"], 0.4)
            self.assertEqual(self.store.latest_state["speed_kph"], 60)

            self.store.process_payload(topic, self._frame(2, {}))
            self.assertEqual(self.store.latest_state["boost"], 0.4)
            self.assertEqual(self.store.latest_state["speed_kph"], 60)

            self.store.process_payload(topic, self._frame(3, {}))
            self.assertNotIn("boost", self.store.latest_state)
            self.assertNotIn("speed_kph", self.store.latest_state)

    def test_missing_sensor_samples_do_not_repeat_alarm_debounce(self) -> None:
        topic = "cloudmetry/vehicle/test-01/telemetry"
        with patch(
            "dashboard.live_view.store.time.monotonic",
            side_effect=(10.0, 10.1, 10.2, 10.3, 12.1),
        ):
            self.store.process_payload(topic, self._frame(0, {"CLT": 110}))
            for timestamp in range(1, 4):
                self.store.process_payload(topic, self._frame(timestamp, {}))

            self.assertFalse(self.store.latched_warnings)
            self.assertEqual(self.store.violation_counters["clt_crit"], 1)

            self.store.process_payload(topic, self._frame(4, {"CLT": 90}))
            self.assertEqual(self.store.violation_counters["clt_crit"], 0)

    def test_ecu_code_latches_immediately_with_csv_description(self) -> None:
        self.store.process_payload(
            "cloudmetry/vehicle/test-01/telemetry",
            self._frame(1, {"Warning: last": 9004, "Warning: counter": 1}),
        )

        warning = self.store.latched_warnings["ecu:9004"]
        self.assertEqual(warning["category"], "ECU_CODE")
        self.assertEqual(warning["occurrences"], 1)
        self.assertIn("Opis testowego błędu ECU.", warning["description"])

    def test_ecu_warning_counter_increments_occurrence_without_code_change(
        self,
    ) -> None:
        for timestamp, counter in enumerate((1, 2)):
            self.store.process_payload(
                "cloudmetry/vehicle/test-01/telemetry",
                self._frame(
                    timestamp,
                    {"Warning: last": 9004, "Warning: counter": counter},
                ),
            )

        self.assertEqual(self.store.latched_warnings["ecu:9004"]["occurrences"], 2)

    def test_warnings_are_sticky_until_reset(self) -> None:
        for timestamp, temperature in enumerate((110, 110, 110, 90)):
            self.store.process_payload(
                "cloudmetry/vehicle/test-01/telemetry",
                self._frame(timestamp, {"CLT": temperature}),
            )

        self.assertIn("threshold:clt_crit", self.store.latched_warnings)
        self.store.reset_session()
        self.assertFalse(self.store.latched_warnings)
        self.assertFalse(self.store.history_buffer)

    def test_drive_change_starts_a_fresh_session(self) -> None:
        self.store.process_payload(
            "cloudmetry/vehicle/test-01/telemetry",
            self._frame(1, {"Warning: last": 9004, "Warning: counter": 1}),
        )
        self.store.process_payload(
            "cloudmetry/vehicle/test-01/telemetry",
            self._frame(0, {"CLT": 90}, drive_id="drive-2"),
        )

        self.assertFalse(self.store.latched_warnings)
        self.assertEqual(self.store.latest_state["drive_id"], "drive-2")
        self.assertEqual(len(self.store.history_buffer), 1)

    def test_selected_vehicle_filters_other_vehicle_frames(self) -> None:
        selected_store = LiveTelemetryStore(vehicle_id="test-01", error_codes={})

        accepted = selected_store.process_payload(
            "cloudmetry/vehicle/test-02/telemetry",
            self._frame(1, {"CLT": 90}, vehicle_id="test-02"),
        )

        self.assertFalse(accepted)
        self.assertFalse(selected_store.latest_state)

    def test_timer_and_warning_peak_include_readable_units(self) -> None:
        self.assertEqual(_elapsed_label(65.25), "01:05.250")
        self.assertEqual(
            _warning_peak({"key": "threshold:oil_pressure_crit", "peak_value": 0.8}),
            "0.8 bar",
        )

    def test_sample_age_label_shows_latency_when_connected_and_staleness_offline(
        self,
    ) -> None:
        generated_at = datetime(2026, 1, 1, tzinfo=UTC)
        received_at = generated_at + timedelta(milliseconds=240)
        state = {
            "generated_at": generated_at.isoformat(),
            "received_at": received_at.isoformat(),
        }

        self.assertEqual(
            _sample_age_label(
                state,
                connected=True,
                now=received_at + timedelta(seconds=1),
            ),
            "Opóźnienie edge-to-panel: 240 ms · "
            "Czas od odbioru w panelu: 1.00 s",
        )
        self.assertEqual(
            _sample_age_label(
                state,
                connected=True,
                now=received_at + timedelta(seconds=130),
            ),
            "Opóźnienie edge-to-panel: 240 ms · "
            "Czas od odbioru w panelu: 130.00 s",
        )
        self.assertEqual(
            _sample_age_label(
                state,
                connected=False,
                now=received_at + timedelta(seconds=1.25),
            ),
            "Wiek ostatniej próbki: 1.25 s",
        )

    def test_live_chart_uses_elapsed_time_and_threshold_lines(self) -> None:
        chart = _make_live_chart(
            [{"elapsed_time": 1.5, "oil_pressure": 3.0, "clt": 90, "oil_temp": 95}],
            field="oil_pressure",
            title="Ciśnienie oleju",
            unit="bar",
            thresholds=((1.5, "Próg 1.5 bar", "#ef4444"),),
        )

        self.assertEqual(list(chart.data[0].x), [1.5])
        self.assertEqual(chart.layout.shapes[0].y0, 1.5)
