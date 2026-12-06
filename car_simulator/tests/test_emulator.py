# ruff: noqa: PT009

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from src import emulator


class _PublishedMessage:
    rc = emulator.mqtt.MQTT_ERR_SUCCESS

    def __init__(self):
        self._published = True

    def is_published(self):
        return self._published


class TelemetryReaderTest(unittest.TestCase):
    def test_read_telemetry_samples_supports_wrapped_and_standard_tsv(self):
        examples = (
            "Time\tRPM\ns\tRPM\n0.0\t1500\n",
            '"Time\tRPM"\n"s\tRPM"\n"0.0\t1500"\n',
            '"Time"\t"RPM"\n"s"\t"RPM"\n"0.0"\t"1500"\n',
        )
        for contents in examples:
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as tmp:
                temp_dir = Path(tmp)
                core_columns_path = temp_dir / "core_telemetry_columns.txt"
                core_columns_path.write_text("Time\nRPM\n", encoding="utf-8")
                csv_path = temp_dir / "telemetry.tsv"
                csv_path.write_text(contents, encoding="utf-8")

                with patch.object(
                    emulator, "CORE_TELEMETRY_COLUMNS_PATH", core_columns_path
                ):
                    samples = list(
                        emulator.TelemetryEmulator(
                            csv_path,
                            buffer_path=temp_dir / "edge-buffer.sqlite3",
                        )._read_telemetry_samples()
                    )

                self.assertEqual(  # noqa: PT009
                    samples, [(0.0, {"time": "0.0", "rpm": "1500"})]
                )


class TelemetryBufferTest(unittest.TestCase):
    def _create_emulator(self, directory: Path) -> emulator.TelemetryEmulator:
        return emulator.TelemetryEmulator(
            directory / "telemetry.csv",
            buffer_path=directory / "edge-buffer.sqlite3",
        )

    def _payload(
        self, source_time_s: float, stream: str = "telemetry"
    ) -> dict[str, object]:
        return {
            "vehicle_id": "test-01",
            "drive_id": "drive-1",
            "stream": stream,
            "source_time_s": source_time_s,
            "sampled_at": f"2026-01-01T00:00:{int(source_time_s):02d}+00:00",
            "data": {"rpm": 1500},
        }

    def _wait_until(self, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for background buffer flush")

    def _run_flush_worker(
        self, instance: emulator.TelemetryEmulator
    ) -> threading.Thread:
        instance._stop_event.clear()
        worker = threading.Thread(target=instance._flush_buffer_worker, daemon=True)
        worker.start()
        return worker

    def test_engine_starts_when_initial_broker_connection_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self._create_emulator(Path(tmp))
            with (
                patch.object(
                    instance.client,
                    "connect_async",
                    side_effect=ConnectionRefusedError("broker is offline"),
                ) as connect_async,
                patch.object(instance.client, "loop_start") as loop_start,
                patch.object(instance.client, "disconnect"),
                patch.object(instance.client, "loop_stop"),
                patch.object(
                    instance, "_read_telemetry_samples", return_value=iter(())
                ),
                patch.object(instance, "_read_sensor_samples", return_value=iter(())),
            ):
                instance.start_engine()

            connect_async.assert_called_once_with("127.0.0.1", 1883, keepalive=60)
            loop_start.assert_called_once()
            self.assertFalse(instance.is_running)

    def test_offline_buffering_stores_frames_in_sqlite_when_broker_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self._create_emulator(Path(tmp))
            instance.drive_id = "drive-1"
            instance.client = Mock()

            for timestamp in (1.0, 2.0, 3.0):
                instance._send_frame("telemetry", self._payload(timestamp))

            self.assertEqual(instance.buffer.count(), 3)
            instance.client.publish.assert_not_called()
            frames = instance.buffer.peek_batch()
            self.assertEqual(len(frames), 3)
            self.assertEqual(
                [frame[0] for frame in frames],
                sorted(frame[0] for frame in frames),
            )
            for _, topic, payload in frames:
                self.assertEqual(topic, "cloudmetry/vehicle/test-01/telemetry")
                decoded = json.loads(payload)
                self.assertTrue(
                    {
                        "vehicle_id",
                        "drive_id",
                        "stream",
                        "source_time_s",
                        "sampled_at",
                    }
                    <= decoded.keys()
                )

            with closing(sqlite3.connect(instance.buffer.path)) as connection:
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")

    def test_store_and_forward_flushes_buffered_frames_in_order_on_reconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self._create_emulator(Path(tmp))
            instance.drive_id = "drive-1"
            instance.client = Mock()
            published_payloads = []
            published_topics = []

            def publish(topic, payload, qos, retain):
                self.assertEqual(qos, 1)
                self.assertFalse(retain)
                published_topics.append(topic)
                published_payloads.append(json.loads(payload))
                return _PublishedMessage()

            instance.client.publish.side_effect = publish
            instance._is_mqtt_connected.set()
            worker = self._run_flush_worker(instance)
            try:
                instance._send_frame("telemetry", self._payload(1.0))
                self._wait_until(lambda: instance.buffer.count() == 0)

                instance._is_mqtt_connected.clear()
                instance._send_frame("telemetry", self._payload(2.0))
                instance._send_frame("gps", self._payload(3.0, stream="gps"))
                self.assertEqual(instance.buffer.count(), 2)

                instance._is_mqtt_connected.set()
                instance._flush_wakeup.set()
                self._wait_until(lambda: instance.buffer.count() == 0)
            finally:
                instance._stop_event.set()
                instance._flush_wakeup.set()
                worker.join(timeout=3.0)

            self.assertFalse(worker.is_alive())
            self.assertEqual(
                [frame["source_time_s"] for frame in published_payloads],
                [1.0, 2.0, 3.0],
            )
            self.assertEqual(
                published_topics,
                [
                    "cloudmetry/vehicle/test-01/telemetry",
                    "cloudmetry/vehicle/test-01/telemetry",
                    "cloudmetry/vehicle/test-01/gps",
                ],
            )
            self.assertEqual(instance.buffer.count(), 0)

    def test_flush_window_keeps_unacknowledged_frames_and_fills_available_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self._create_emulator(Path(tmp))
            published = []

            class DelayedPublish:
                rc = emulator.mqtt.MQTT_ERR_SUCCESS

                def __init__(self):
                    self.acknowledged = threading.Event()

                def is_published(self):
                    return self.acknowledged.is_set()

            def publish(_topic, _payload, qos, retain):
                self.assertEqual(qos, 1)
                self.assertFalse(retain)
                message = DelayedPublish()
                published.append(message)
                return message

            instance.client = Mock()
            instance.client.publish.side_effect = publish
            instance._is_mqtt_connected.set()
            worker = self._run_flush_worker(instance)
            try:
                with patch.object(emulator, "MAX_INFLIGHT_PUBLISHES", 2):
                    for timestamp in (1.0, 2.0, 3.0):
                        instance._send_frame(
                            "telemetry", self._payload(timestamp)
                        )

                    self._wait_until(lambda: len(published) == 2)
                    self.assertEqual(instance.buffer.count(), 3)

                    published[0].acknowledged.set()
                    instance._flush_wakeup.set()
                    self._wait_until(lambda: len(published) == 3)
                    self._wait_until(lambda: instance.buffer.count() == 2)

                    published[1].acknowledged.set()
                    published[2].acknowledged.set()
                    instance._flush_wakeup.set()
                    self._wait_until(lambda: instance.buffer.count() == 0)
            finally:
                instance._stop_event.set()
                instance._flush_wakeup.set()
                worker.join(timeout=3.0)

            self.assertFalse(worker.is_alive())
            self.assertEqual(instance.buffer.count(), 0)

    def test_sensor_send_does_not_wait_for_mqtt_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self._create_emulator(Path(tmp))
            release_ack = threading.Event()
            send_completed = threading.Event()
            publish_started = threading.Event()

            class DelayedPublish:
                rc = emulator.mqtt.MQTT_ERR_SUCCESS

                def is_published(self):
                    publish_started.set()
                    return release_ack.is_set()

            instance.client = Mock()
            instance.client.publish.return_value = DelayedPublish()
            instance._is_mqtt_connected.set()
            worker = self._run_flush_worker(instance)

            def send_frame():
                instance._send_frame("telemetry", self._payload(5.0))
                send_completed.set()

            sender = threading.Thread(target=send_frame)
            try:
                sender.start()
                self.assertTrue(send_completed.wait(timeout=1.0))
                self.assertTrue(publish_started.wait(timeout=1.0))
                self.assertEqual(instance.buffer.count(), 1)
                release_ack.set()
                instance._flush_wakeup.set()
                self._wait_until(lambda: instance.buffer.count() == 0)
            finally:
                sender.join(timeout=1.0)
                instance._stop_event.set()
                instance._flush_wakeup.set()
                worker.join(timeout=3.0)

            self.assertFalse(sender.is_alive())
            self.assertFalse(worker.is_alive())
            self.assertEqual(instance.buffer.count(), 0)

    def test_buffer_persists_across_emulator_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            original = self._create_emulator(directory)
            original.drive_id = "drive-1"
            original._send_frame("telemetry", self._payload(4.0))
            self.assertEqual(original.buffer.count(), 1)

            restarted = self._create_emulator(directory)
            restarted.client = Mock()
            restarted.client.publish.return_value = _PublishedMessage()
            restarted._is_mqtt_connected.set()
            worker = self._run_flush_worker(restarted)
            try:
                restarted._flush_wakeup.set()
                self._wait_until(lambda: restarted.buffer.count() == 0)
            finally:
                restarted._stop_event.set()
                restarted._flush_wakeup.set()
                worker.join(timeout=3.0)

            self.assertFalse(worker.is_alive())
            restarted.client.publish.assert_called_once()
            sent_payload = json.loads(restarted.client.publish.call_args.args[1])
            self.assertEqual(sent_payload["source_time_s"], 4.0)
            self.assertEqual(restarted.buffer.count(), 0)
