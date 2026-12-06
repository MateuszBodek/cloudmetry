import csv
import json
import math
import re
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from common.src.logger import logger

GPS_SAMPLE_PERIOD_SECONDS = 0.05
ACCELEROMETER_GROUP_SIZE = 5
DEFAULT_BUFFER_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "edge_buffer.sqlite3"
)
BUFFER_DRAIN_TIMEOUT_SECONDS = 2.0
MAX_INFLIGHT_PUBLISHES = 20
CORE_TELEMETRY_COLUMNS_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "core_telemetry_columns.txt"
)

BufferedFrame = tuple[int, str, str]


class EdgeBuffer:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS buffered_frames (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5.0)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, topic: str, payload: str) -> int:
        created_at = datetime.now(UTC).isoformat()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO buffered_frames (topic, payload, created_at)
                VALUES (?, ?, ?)
                """,
                (topic, payload, created_at),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return a buffered frame ID")
            return cursor.lastrowid

    def peek_batch(self, limit: int = 100, after_id: int = 0) -> list[BufferedFrame]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, topic, payload
                FROM buffered_frames
                WHERE id > ?
                ORDER BY id
                LIMIT ?
                """,
                (after_id, limit),
            ).fetchall()
        return [(int(row[0]), str(row[1]), str(row[2])) for row in rows]

    def remove_ids(self, ids: Sequence[int]) -> None:
        if not ids:
            return
        with self._lock, self._connect() as connection:
            connection.executemany(
                "DELETE FROM buffered_frames WHERE id = ?",
                ((frame_id,) for frame_id in ids),
            )

    def count(self) -> int:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM buffered_frames").fetchone()
        return int(row[0]) if row is not None else 0


def _remove_outer_line_quotes(line: str) -> str:
    content = line.rstrip("\r\n")
    if not content.startswith('"') or not content.endswith('"') or "\t" not in content:
        return line

    index = 1
    while index < len(content) - 1:
        if content[index] == '"':
            if content[index + 1] == '"':
                index += 2
                continue
            return line
        index += 1

    return content[1:-1] + line[len(content) :]


class TelemetryEmulator:
    def __init__(
        self, csv_path: str | Path, buffer_path: str | Path | None = None
    ) -> None:
        self.csv_path = Path(csv_path)
        self.buffer = EdgeBuffer(
            buffer_path if buffer_path is not None else DEFAULT_BUFFER_PATH
        )
        data_dir = self.csv_path.parent
        self.gps_path = data_dir / "Location.csv"
        if not self.gps_path.exists():
            self.gps_path = data_dir / "gps.csv"
        self.accelerometer_path = data_dir / "Accelerometer.csv"
        if not self.accelerometer_path.exists():
            self.accelerometer_path = data_dir / "accelerometer.csv"
        self.is_running = False
        self._stop_event = threading.Event()
        self._playback_complete = threading.Event()
        self._flush_wakeup = threading.Event()
        self._is_mqtt_connected = threading.Event()
        self._shutdown_event = threading.Event()
        self._connection_state_lock = threading.Lock()
        self._buffering_logged = False
        self._publish_warning_logged = False
        self.vehicle_id = "test-01"
        self.drive_id = None
        self.topic_root = f"cloudmetry/vehicle/{self.vehicle_id}"
        self.client = mqtt.Client(CallbackAPIVersion.VERSION2)
        self.client.max_inflight_messages_set(MAX_INFLIGHT_PUBLISHES)
        self.client.on_connect = self._on_mqtt_connect
        self.client.on_disconnect = self._on_mqtt_disconnect
        self._playback_start: float | None = None
        self._sampled_at_start: datetime | None = None

    def start_engine(self):
        self.drive_id = str(uuid4())
        self.is_running = True
        self._stop_event.clear()
        self._playback_complete.clear()
        self._flush_wakeup.clear()
        self._shutdown_event.clear()
        self._is_mqtt_connected.clear()
        try:
            self.client.connect_async("127.0.0.1", 1883, keepalive=60)
        except OSError as error:
            self._mark_mqtt_disconnected(str(error))
        self.client.loop_start()
        self._playback_start = time.monotonic()
        self._sampled_at_start = datetime.now(UTC)

        streams = (
            ("telemetry", self._read_telemetry_samples),
            ("gps", lambda: self._read_sensor_samples(self.gps_path, "gps")),
            (
                "accelerometer",
                lambda: self._read_sensor_samples(
                    self.accelerometer_path, "accelerometer"
                ),
            ),
        )
        errors = []

        def flush_buffer():
            try:
                self._flush_buffer_worker()
            except Exception as error:
                errors.append(error)
                self._stop_event.set()

        flush_worker = threading.Thread(
            target=flush_buffer,
            name="telemetry-buffer-flush",
        )

        def publish_stream(stream_name, read_samples):
            try:
                self._publish_stream(stream_name, read_samples())
            except Exception as error:
                errors.append(error)
                self._stop_event.set()

        workers = [
            threading.Thread(
                target=publish_stream,
                args=(stream_name, read_samples),
                name=f"telemetry-{stream_name}",
            )
            for stream_name, read_samples in streams
        ]

        try:
            flush_worker.start()
            for worker in workers:
                worker.start()
            while any(worker.is_alive() for worker in workers):
                for worker in workers:
                    worker.join(timeout=0.05)
            self._playback_complete.set()
            self._flush_wakeup.set()
            flush_worker.join(timeout=BUFFER_DRAIN_TIMEOUT_SECONDS + 1.0)
            if errors:
                raise errors[0]
        finally:
            self.is_running = False
            self._playback_complete.set()
            self._stop_event.set()
            self._flush_wakeup.set()
            for worker in workers:
                if worker.ident is not None:
                    worker.join()
            if flush_worker.ident is not None:
                flush_worker.join()
            self._shutdown_event.set()
            self.client.disconnect()
            self.client.loop_stop()

    def _read_telemetry_samples(self):
        core_columns = [
            line.strip().strip('"')
            for line in CORE_TELEMETRY_COLUMNS_PATH.read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not core_columns:
            raise ValueError(
                f"No telemetry columns configured in {CORE_TELEMETRY_COLUMNS_PATH}"
            )
        if len(core_columns) != len(set(core_columns)):
            raise ValueError(
                f"Duplicate telemetry columns configured in "
                f"{CORE_TELEMETRY_COLUMNS_PATH}"
            )

        with self.csv_path.open(mode="r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(
                (_remove_outer_line_quotes(line) for line in file),
                delimiter="\t",
            )
            headers = next(reader, [])
            units = next(reader, [])
            if not headers:
                raise ValueError(f"Brak nagłówka w pliku {self.csv_path}")
            selected_columns = []
            missing_columns = []
            for column in core_columns:
                matches = [
                    index
                    for index, header in enumerate(headers)
                    if header.strip() == column
                ]
                if not matches:
                    missing_columns.append(column)
                    continue
                selected_index = next(
                    (
                        index
                        for index in matches
                        if index < len(units) and units[index].strip()
                    ),
                    matches[0],
                )
                selected_columns.append((column, selected_index))

            if missing_columns:
                raise ValueError(
                    f"Brak wymaganych kolumn w {self.csv_path}: "
                    f"{', '.join(missing_columns)}"
                )

            timestamp_index = next(
                index for column, index in selected_columns if column == "Time"
            )
            normalized_headers = []
            occurrences = {}
            for column, _ in selected_columns:
                camel_case_name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column)
                name = re.sub(r"[^a-z0-9]+", "_", camel_case_name.lower()).strip("_")
                occurrences[name] = occurrences.get(name, 0) + 1
                if occurrences[name] > 1:
                    name = f"{name}_{occurrences[name]}"
                normalized_headers.append(name)

            previous_timestamp = None
            for row_number, values in enumerate(reader, start=3):
                if not values or not any(value.strip() for value in values):
                    continue

                if values[0] in {"s", "sec"} or values[0].startswith("MARK "):
                    continue

                try:
                    timestamp = float(values[timestamp_index])
                except (IndexError, ValueError) as error:
                    raise ValueError(
                        f"Nieprawidłowy znacznik czasu w wierszu {row_number}"
                    ) from error

                if not math.isfinite(timestamp):
                    raise ValueError(
                        f"Nieprawidłowy znacznik czasu w wierszu {row_number}"
                    )
                if previous_timestamp is not None and timestamp < previous_timestamp:
                    raise ValueError(
                        f"Znacznik czasu cofnął się w wierszu {row_number}"
                    )
                previous_timestamp = timestamp
                if len(values) != len(headers):
                    raise ValueError(
                        f"Nieprawidłowa liczba kolumn w wierszu {row_number}"
                    )
                yield (
                    timestamp,
                    {
                        normalized_headers[selected_position]: values[column_index]
                        for selected_position, (_, column_index) in enumerate(
                            selected_columns
                        )
                    },
                )

    def _read_sensor_samples(self, path, stream_name):
        with path.open(mode="r", encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            headers = reader.fieldnames or []
            timestamp_field = (
                "seconds_elapsed" if "seconds_elapsed" in headers else "time_s"
            )
            if stream_name == "gps":
                if {"latitude", "longitude", "heading_deg", "speed_kph"} <= set(
                    headers
                ):
                    fields = {
                        "latitude": ("latitude", 1.0),
                        "longitude": ("longitude", 1.0),
                        "heading_deg": ("heading_deg", 1.0),
                        "speed_kph": ("speed_kph", 1.0),
                    }
                else:
                    fields = {
                        "latitude": ("latitude", 1.0),
                        "longitude": ("longitude", 1.0),
                        "heading_deg": ("bearing", 1.0),
                        "speed_kph": ("speed", 3.6),
                    }
                if "time" in headers:
                    fields["recorded_at_epoch_s"] = ("time", 1e-9)
            elif stream_name == "accelerometer":
                if {"x_g", "y_g", "z_g"} <= set(headers):
                    fields = {
                        "x_g": ("x_g", 1.0),
                        "y_g": ("y_g", 1.0),
                        "z_g": ("z_g", 1.0),
                    }
                else:
                    fields = {
                        "x_g": ("x", 1 / 9.80665),
                        "y_g": ("y", 1 / 9.80665),
                        "z_g": ("z", 1 / 9.80665),
                    }
            else:
                raise ValueError(f"Nieznany strumień: {stream_name}")

            required_headers = {timestamp_field} | {
                source_field for source_field, _ in fields.values()
            }
            missing_headers = required_headers - set(headers)
            if missing_headers:
                raise ValueError(
                    f"Brak kolumn {sorted(missing_headers)} w pliku {path}"
                )

            def read_samples():
                previous_timestamp = None
                for row_number, sample in enumerate(reader, start=2):
                    try:
                        timestamp = float(sample[timestamp_field])
                        values = {
                            field: (
                                None
                                if field == "heading_deg"
                                and (
                                    sample[source_field] is None
                                    or not sample[source_field].strip()
                                )
                                else float(sample[source_field]) * scale
                            )
                            for field, (source_field, scale) in fields.items()
                        }
                    except (KeyError, TypeError, ValueError) as error:
                        raise ValueError(
                            f"Nieprawidłowa próbka w pliku {path}, wiersz {row_number}"
                        ) from error

                    if not math.isfinite(timestamp) or not all(
                        value is None or math.isfinite(value)
                        for value in values.values()
                    ):
                        raise ValueError(
                            f"Niefinitywna wartość w pliku {path}, wiersz {row_number}"
                        )
                    if (
                        previous_timestamp is not None
                        and timestamp < previous_timestamp
                    ):
                        raise ValueError(
                            f"Znacznik czasu cofnął się w pliku {path}, "
                            f"wiersz {row_number}"
                        )
                    previous_timestamp = timestamp
                    yield timestamp, values

            if stream_name == "gps":
                yield from self._resample_gps(read_samples())
            else:
                yield from self._average_accelerometer_samples(read_samples())

    def _average_accelerometer_samples(self, samples):
        batch = []

        for timestamp, values in samples:
            if any(value is None for value in values.values()):
                raise ValueError("Missing value in accelerometer sample")
            batch.append(
                (timestamp, {field: float(value) for field, value in values.items()})
            )
            if len(batch) == ACCELEROMETER_GROUP_SIZE:
                yield self._average_accelerometer_group(batch)
                batch = []

        if batch:
            yield self._average_accelerometer_group(batch)

    @staticmethod
    def _average_accelerometer_group(samples):
        count = len(samples)
        timestamp = sum(sample[0] for sample in samples) / count
        fields = samples[0][1]
        values = {
            field: sum(sample[1][field] for sample in samples) / count
            for field in fields
        }
        return timestamp, values

    def _resample_gps(self, samples):
        sample_iterator = iter(samples)
        previous = next(sample_iterator, None)
        if previous is None:
            return

        yield previous
        next_sample_time = previous[0] + GPS_SAMPLE_PERIOD_SECONDS

        for current in sample_iterator:
            previous_time, previous_values = previous
            current_time, current_values = current
            while next_sample_time < current_time:
                fraction = (next_sample_time - previous_time) / (
                    current_time - previous_time
                )
                yield (
                    next_sample_time,
                    self._interpolate_gps_values(
                        previous_values, current_values, fraction
                    ),
                )
                next_sample_time += GPS_SAMPLE_PERIOD_SECONDS

            if math.isclose(next_sample_time, current_time, rel_tol=0.0, abs_tol=1e-9):
                yield current
                next_sample_time += GPS_SAMPLE_PERIOD_SECONDS
            previous = current

    @staticmethod
    def _interpolate_gps_values(previous, current, fraction):
        values = {}
        for field, previous_value in previous.items():
            current_value = current[field]
            if previous_value is None or current_value is None:
                values[field] = None
            elif field == "heading_deg":
                heading_delta = (current_value - previous_value + 180) % 360 - 180
                values[field] = (previous_value + heading_delta * fraction) % 360
            else:
                values[field] = (
                    previous_value + (current_value - previous_value) * fraction
                )
        return values

    def _publish_stream(self, stream_name, samples):
        if self._playback_start is None or self._sampled_at_start is None:
            raise RuntimeError("Playback clock is not initialized")
        playback_start = self._playback_start
        sampled_at_start = self._sampled_at_start

        for timestamp, data in samples:
            if not self.is_running or self._stop_event.is_set():
                break

            deadline = playback_start + timestamp
            while self.is_running and not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._stop_event.wait(min(remaining, 0.05))
            if not self.is_running or self._stop_event.is_set():
                break

            payload = {
                "vehicle_id": self.vehicle_id,
                "drive_id": self.drive_id,
                "stream": stream_name,
                "source_time_s": timestamp,
                "sampled_at": (
                    sampled_at_start + timedelta(seconds=timestamp)
                ).isoformat(),
                "generated_at": datetime.now(UTC).isoformat(),
                "data": data,
            }
            self._send_frame(stream_name, payload)

    def _send_frame(self, stream_name, data):
        message = json.dumps(data)
        topic = f"{self.topic_root}/{stream_name}"

        self.buffer.enqueue(topic, message)
        if not self._is_mqtt_connected.is_set():
            self._mark_mqtt_disconnected("broker is not connected")

        self._flush_wakeup.set()

    def _on_mqtt_connect(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _flags: Any,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if reason_code != 0:
            self._mark_mqtt_disconnected(f"connection refused: {reason_code}")
            return

        self._is_mqtt_connected.set()
        with self._connection_state_lock:
            was_buffering = self._buffering_logged
            self._buffering_logged = False
            self._publish_warning_logged = False
        if was_buffering:
            logger.info("MQTT connection restored; resuming buffered frame delivery")
        self._flush_wakeup.set()

    def _on_mqtt_disconnect(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _disconnect_flags: Any,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if self._shutdown_event.is_set():
            self._is_mqtt_connected.clear()
            return
        self._mark_mqtt_disconnected(f"disconnected: {reason_code}")

    def _mark_mqtt_disconnected(self, reason: str) -> None:
        self._is_mqtt_connected.clear()
        with self._connection_state_lock:
            if not self._buffering_logged:
                logger.warning(
                    "MQTT unavailable ({}); buffering telemetry in SQLite",
                    reason,
                )
                self._buffering_logged = True
        self._flush_wakeup.set()

    def _handle_publish_error(self, result_code: int) -> None:
        if result_code == mqtt.MQTT_ERR_NO_CONN:
            self._mark_mqtt_disconnected(f"publish failed: {result_code}")
        else:
            self._log_publish_failure(f"MQTT error {result_code}")

    def _log_publish_failure(self, message: str) -> None:
        with self._connection_state_lock:
            if not self._publish_warning_logged:
                logger.warning(
                    "MQTT publish failed; keeping telemetry in SQLite: {}",
                    message,
                )
                self._publish_warning_logged = True

    def _clear_publish_warning(self) -> None:
        with self._connection_state_lock:
            self._publish_warning_logged = False

    def _flush_buffer_worker(self) -> None:
        drain_deadline = None
        synced_frames = 0
        last_submitted_id = 0
        pending: dict[int, mqtt.MQTTMessageInfo] = {}

        while not self._stop_event.is_set():
            if self._is_mqtt_connected.is_set():
                completed_ids = [
                    frame_id
                    for frame_id, result in pending.items()
                    if result.is_published()
                ]
                if completed_ids:
                    self.buffer.remove_ids(completed_ids)
                    for frame_id in completed_ids:
                        del pending[frame_id]
                    synced_frames += len(completed_ids)
                    self._clear_publish_warning()

                available_slots = MAX_INFLIGHT_PUBLISHES - len(pending)
                if available_slots > 0:
                    batch = self.buffer.peek_batch(
                        limit=available_slots,
                        after_id=last_submitted_id,
                    )
                    for frame_id, topic, payload in batch:
                        if not self._is_mqtt_connected.is_set():
                            break
                        try:
                            result = self.client.publish(
                                topic,
                                payload,
                                qos=1,
                                retain=False,
                            )
                        except (OSError, RuntimeError, ValueError) as error:
                            self._log_publish_failure(str(error))
                            break
                        if result.rc != mqtt.MQTT_ERR_SUCCESS:
                            self._handle_publish_error(result.rc)
                            break
                        pending[frame_id] = result
                        last_submitted_id = frame_id

                if self.buffer.count() == 0 and not pending and synced_frames:
                    logger.info(
                        "Synchronized {} buffered MQTT frame(s)",
                        synced_frames,
                    )
                    synced_frames = 0
            else:
                pending.clear()
                last_submitted_id = 0

            if self._playback_complete.is_set():
                if drain_deadline is None:
                    drain_deadline = time.monotonic() + BUFFER_DRAIN_TIMEOUT_SECONDS
                if (
                    (self.buffer.count() == 0 and not pending)
                    or time.monotonic() >= drain_deadline
                ):
                    break

            self._flush_wakeup.wait(timeout=0.01)
            self._flush_wakeup.clear()

        if synced_frames:
            logger.info("Synchronized {} buffered MQTT frame(s)", synced_frames)

    def stop_engine(self):
        self.is_running = False
        self._stop_event.set()
        self._flush_wakeup.set()
        logger.info("Emulacja zatrzymana")
