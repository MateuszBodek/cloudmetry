# [AI-assisted: GitHub Copilot | reviewed & modified by author]
from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

LOGGER = logging.getLogger(__name__)
ERROR_CODES_PATH = (
    Path(__file__).resolve().parents[2]
    / "processing_worker"
    / "dbt_cloudmetry"
    / "seeds"
    / "rusefi_error_codes.csv"
)
CONTINUOUS_CHANNELS = ("oil_pressure", "afr", "clt", "oil_temp", "boost")
DEDUPLICATION_WINDOW = 1200
ALARM_DEBOUNCE_SAMPLES = 3
LIVE_VALUE_HOLD_SECONDS = 2.0
THRESHOLD_KEYS_BY_SENSOR = {
    "oil_pressure": ("oil_pressure_crit", "oil_pressure_warn"),
    "afr": ("afr_crit", "afr_warn"),
    "clt": ("clt_crit", "clt_warn"),
    "oil_temp": ("oil_temp_crit", "oil_temp_warn"),
}


def _normalized_name(name: str) -> str:
    camel_case_name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return re.sub(r"[^a-z0-9]+", "_", camel_case_name.lower()).strip("_")


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return None
    return numeric_value if math.isfinite(numeric_value) else None


def _has_sample_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return False
        try:
            return math.isfinite(float(value))
        except ValueError:
            return True
    return True


def _load_error_codes() -> dict[int, dict[str, str]]:
    with ERROR_CODES_PATH.open(encoding="utf-8-sig", newline="") as file:
        return {
            int(row["raw_code_id"]): row
            for row in csv.DictReader(file)
            if row.get("raw_code_id", "").isdigit()
        }


class LiveTelemetryStore:
    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        topic: str | None = None,
        vehicle_id: str | None = None,
        error_codes: dict[int, dict[str, str]] | None = None,
    ) -> None:
        self.host = host or os.getenv("MQTT_HOST", "127.0.0.1")
        self.port = port or int(os.getenv("MQTT_PORT", "1883"))
        self.topic = topic or os.getenv("MQTT_LIVE_TOPIC", "cloudmetry/vehicle/+/+")
        self.error_codes = (
            error_codes if error_codes is not None else _load_error_codes()
        )
        self.lock = threading.Lock()
        self.latest_state: dict[str, Any] = {}
        self.history_buffer: deque[dict[str, float | None]] = deque(maxlen=600)
        self.latched_warnings: dict[str, dict[str, Any]] = {}
        self.violation_counters: dict[str, int] = {}
        self._active_thresholds: set[str] = set()
        self._active_ecu_codes: set[int] = set()
        self._last_warning_counter: float | None = None
        self._raw_buffers: dict[str, deque[float]] = {
            channel: deque(maxlen=3) for channel in CONTINUOUS_CHANNELS
        }
        self._smoothed_values: dict[str, float] = {}
        self._speed_samples: deque[float] = deque(maxlen=3)
        self._seen_frame_order: deque[tuple[str, str, str]] = deque()
        self._seen_frames: set[tuple[str, str, str]] = set()
        self._field_updated_at: dict[str, float] = {}
        self._session_key: tuple[str, str] | None = None
        self._vehicle_filter = vehicle_id
        self._session_started_at: float | None = None
        self._connected = False
        self._connection_message = "Oczekiwanie na połączenie MQTT"
        self._started = False
        self._client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"cloudmetry-live-{uuid4().hex[:12]}",
        )
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._worker = threading.Thread(
            target=self._run_mqtt,
            name="cloudmetry-live-mqtt",
            daemon=True,
        )

    def start(self) -> None:
        with self.lock:
            if self._started:
                return
            self._started = True
        self._worker.start()

    def _run_mqtt(self) -> None:
        while True:
            try:
                self._client.connect(self.host, self.port, keepalive=60)
                self._client.loop_forever(retry_first_connection=True)
            except Exception as error:
                LOGGER.exception("Live MQTT connection failed; retrying in 5 seconds")
                with self.lock:
                    self._connected = False
                    self._connection_message = f"Błąd połączenia MQTT: {error}"
                time.sleep(5)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        if reason_code.is_failure:
            with self.lock:
                self._connected = False
                self._connection_message = f"Odrzucono połączenie MQTT: {reason_code}"
            LOGGER.error("MQTT connection rejected: %s", reason_code)
            return
        result, _message_id = client.subscribe(self.topic, qos=1)
        with self.lock:
            self._connected = result == mqtt.MQTT_ERR_SUCCESS
            self._connection_message = (
                "Połączono (QoS=1)"
                if self._connected
                else f"Nie udało się zasubskrybować tematu: {result}"
            )
        if result != mqtt.MQTT_ERR_SUCCESS:
            LOGGER.error("Could not subscribe to MQTT topic %s: %s", self.topic, result)

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        with self.lock:
            self._connected = False
            self._connection_message = f"Rozłączono z MQTT: {reason_code}"
        if reason_code.is_failure:
            LOGGER.warning("MQTT disconnected unexpectedly: %s", reason_code)

    def _on_message(
        self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage
    ) -> None:
        self.process_payload(
            message.topic,
            message.payload,
            received_at=datetime.now(UTC),
        )

    def process_payload(
        self,
        topic: str,
        payload: bytes | str,
        *,
        received_at: datetime | None = None,
    ) -> bool:
        received_at = received_at or datetime.now(UTC)
        try:
            frame = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
            LOGGER.warning("Ignoring invalid JSON MQTT message on %s", topic)
            return False
        if not isinstance(frame, dict) or not isinstance(frame.get("data"), dict):
            LOGGER.warning("Ignoring malformed telemetry MQTT message on %s", topic)
            return False

        vehicle_id = str(frame.get("vehicle_id", ""))
        drive_id = str(frame.get("drive_id", ""))
        stream = str(frame.get("stream", ""))
        source_time = frame.get("source_time_s", frame.get("sampled_at"))
        if not vehicle_id or not drive_id or not stream or source_time is None:
            LOGGER.warning(
                "Ignoring MQTT frame missing identity/timestamp on %s", topic
            )
            return False

        frame_key = (drive_id, stream, str(source_time))
        session_key = (vehicle_id, drive_id)
        data = {
            _normalized_name(str(key)): value for key, value in frame["data"].items()
        }
        with self.lock:
            if self._vehicle_filter is not None and vehicle_id != self._vehicle_filter:
                return False
            if (
                self._vehicle_filter is None
                and self._session_key is not None
                and vehicle_id != self._session_key[0]
            ):
                return False
            if session_key != self._session_key:
                self._reset_session_locked()
                self._session_key = session_key
            if frame_key in self._seen_frames:
                return False
            if len(self._seen_frame_order) == DEDUPLICATION_WINDOW:
                expired_frame = self._seen_frame_order.popleft()
                self._seen_frames.discard(expired_frame)
            self._seen_frame_order.append(frame_key)
            self._seen_frames.add(frame_key)
            now = time.monotonic()
            if self._session_started_at is None:
                self._session_started_at = now
            elapsed_time = now - self._session_started_at

            if "vehicle_speed" in data and "speed_kph" not in data:
                data["speed_kph"] = data["vehicle_speed"]
            speed = _number(data.get("speed_kph"))
            if speed is not None:
                data["speed_kph"] = self._filter_speed(speed)
            derive_boost = (
                _number(data.get("map")) is not None
                and _number(data.get("baro_pressure")) is not None
            )
            for channel in CONTINUOUS_CHANNELS:
                value = _number(data.get(channel))
                if value is not None:
                    if channel == "boost" and derive_boost:
                        continue
                    if channel == "oil_pressure":
                        value /= 100
                    data[channel] = self._filter_value(channel, value)
            self._derive_boost(data)

            merged_state = dict(self.latest_state)
            updated_fields = set()
            for field, value in data.items():
                if _has_sample_value(value):
                    merged_state[field] = value
                    self._field_updated_at[field] = now
                    updated_fields.add(field)
            for field, updated_at in list(self._field_updated_at.items()):
                if now - updated_at > LIVE_VALUE_HOLD_SECONDS:
                    merged_state.pop(field, None)
                    del self._field_updated_at[field]
                    if field == "speed_kph":
                        self._speed_samples.clear()
                        self._smoothed_values.pop("speed_kph", None)
                    for threshold_key in THRESHOLD_KEYS_BY_SENSOR.get(field, ()):
                        self.violation_counters[threshold_key] = 0
                        self._active_thresholds.discard(threshold_key)
            merged_state.update(
                vehicle_id=vehicle_id,
                drive_id=drive_id,
                stream=stream,
                source_time_s=source_time,
                elapsed_time=elapsed_time,
                sampled_at=frame.get("sampled_at"),
                generated_at=frame.get("generated_at"),
                received_at=received_at.isoformat(),
            )
            self.latest_state = merged_state

            if stream == "telemetry":
                self._process_ecu_codes(data, merged_state, elapsed_time)
                self._process_thresholds(merged_state, elapsed_time, updated_fields)
                self.history_buffer.append(
                    {
                        "elapsed_time": elapsed_time,
                        "oil_pressure": _number(merged_state.get("oil_pressure")),
                        "clt": _number(merged_state.get("clt")),
                        "oil_temp": _number(merged_state.get("oil_temp")),
                    }
                )
            return True

    def _filter_value(self, channel: str, value: float) -> float:
        buffer = self._raw_buffers[channel]
        buffer.append(value)
        values = sorted(buffer)
        median_value = (
            values[0]
            if len(values) == 1
            else values[0]
            if len(values) == 2
            else values[1]
        )
        previous = self._smoothed_values.get(channel)
        smoothed = (
            median_value if previous is None else 0.6 * median_value + 0.4 * previous
        )
        self._smoothed_values[channel] = smoothed
        return smoothed

    def _filter_speed(self, value: float) -> float:
        self._speed_samples.append(value)
        previous = self._smoothed_values.get("speed_kph")
        if len(self._speed_samples) < 3:
            filtered = (
                previous
                if value == 0 and previous is not None and previous > 0
                else value
            )
        else:
            values = sorted(self._speed_samples)
            filtered = values[1]
        self._smoothed_values["speed_kph"] = filtered
        return filtered

    def _derive_boost(self, data: dict[str, Any]) -> None:
        map_kpa = _number(data.get("map"))
        baro_kpa = _number(data.get("baro_pressure"))
        if map_kpa is not None and baro_kpa is not None:
            data["boost"] = self._filter_value("boost", (map_kpa - baro_kpa) / 100)
        elif "boost" not in data:
            raw_boost = _number(data.get("boost_bar"))
            if raw_boost is not None:
                data["boost"] = self._filter_value("boost", raw_boost)

    def _process_ecu_codes(
        self, data: dict[str, Any], state: dict[str, Any], elapsed_time: float
    ) -> None:
        sources = {
            "warning_last": "Kod ECU",
            "stop_engine_code": "Kod zatrzymania silnika",
            "ign_cut_code": "Kod odcięcia zapłonu",
            "fuel_cut_code": "Kod odcięcia paliwa",
            "last_error_code": "Kod ECU",
        }
        current_codes: dict[int, str] = {}
        for field, source in sources.items():
            code = _number(data.get(field))
            if code is not None and int(code) != 0:
                current_codes[int(code)] = source
        extra_codes = data.get("error_codes")
        if isinstance(extra_codes, (list, tuple, set)):
            for item in extra_codes:
                code = _number(item)
                if code is not None and int(code) != 0:
                    current_codes[int(code)] = "Kod ECU"
        elif (code := _number(extra_codes)) is not None and int(code) != 0:
            current_codes[int(code)] = "Kod ECU"

        active_codes = set(current_codes)
        warning_counter = _number(data.get("warning_counter"))
        counter_increased = (
            warning_counter is not None
            and self._last_warning_counter is not None
            and warning_counter > self._last_warning_counter
        )
        for code, source in current_codes.items():
            metadata = self.error_codes.get(code, {})
            name = metadata.get("code_name") or f"Kod ECU {code}"
            description = metadata.get("code_description_pl") or (
                f"Nieznany kod diagnostyczny ECU: {code}."
            )
            self._latch_warning(
                key=f"ecu:{code}",
                name=name,
                category="ECU_CODE",
                severity=(
                    "CRITICAL"
                    if metadata.get("severity_level", "").upper() == "CRITICAL"
                    else "WARNING"
                ),
                description=f"{source}: {description}",
                value=code,
                elapsed_time=elapsed_time,
                state=state,
                new_occurrence=(
                    code not in self._active_ecu_codes
                    or (
                        code == int(_number(data.get("warning_last")) or 0)
                        and counter_increased
                    )
                ),
            )
        self._active_ecu_codes = active_codes
        self._last_warning_counter = warning_counter

    def _process_thresholds(
        self, state: dict[str, Any], elapsed_time: float, updated_fields: set[str]
    ) -> None:
        rpm = _number(state.get("rpm")) or 0.0
        tps = _number(state.get("tps")) or 0.0
        map_kpa = _number(state.get("map")) or 0.0
        boost = _number(state.get("boost")) or 0.0
        afr = _number(state.get("afr"))
        high_load = (boost > 0.2 or map_kpa > 120) and tps > 40 and rpm > 3000
        self.latest_state["afr_coasting"] = not high_load

        rules: list[tuple[str, str, str, str, float | None, bool]] = []
        required_updates = {
            "oil_pressure_crit": {"oil_pressure"},
            "oil_pressure_warn": {"oil_pressure"},
            "afr_crit": {"afr"},
            "afr_warn": {"afr"},
            "clt_crit": {"clt"},
            "clt_warn": {"clt"},
            "oil_temp_crit": {"oil_temp"},
            "oil_temp_warn": {"oil_temp"},
        }
        pressure = _number(state.get("oil_pressure"))
        rules.extend(
            [
                (
                    "oil_pressure_crit",
                    "Ciśnienie oleju — krytycznie niskie",
                    "CRITICAL",
                    (
                        "Ciśnienie oleju < 1.0 bar przy RPM > 800 lub "
                        "< 2.5 bar przy RPM > 3500."
                    ),
                    pressure,
                    pressure is not None
                    and (
                        (pressure < 1.0 and rpm > 800)
                        or (pressure < 2.5 and rpm > 3500)
                    ),
                ),
                (
                    "oil_pressure_warn",
                    "Niskie ciśnienie oleju",
                    "WARNING",
                    (
                        "Ciśnienie oleju < 1.5 bar przy RPM > 1500 lub "
                        "< 3.0 bar przy RPM > 4000."
                    ),
                    pressure,
                    pressure is not None
                    and not (
                        (pressure < 1.0 and rpm > 800)
                        or (pressure < 2.5 and rpm > 3500)
                    )
                    and (
                        (pressure < 1.5 and rpm > 1500)
                        or (pressure < 3.0 and rpm > 4000)
                    ),
                ),
            ]
        )
        if high_load:
            rules.extend(
                [
                    (
                        "afr_crit",
                        "Krytyczny AFR pod obciążeniem",
                        "CRITICAL",
                        (
                            "AFR > 13.5 przy dużym obciążeniu (boost > 0.2 bar "
                            "lub MAP > 120 kPa, TPS > 40%, RPM > 3000)."
                        ),
                        afr,
                        afr is not None and afr > 13.5,
                    ),
                    (
                        "afr_warn",
                        "Wysoki AFR pod obciążeniem",
                        "WARNING",
                        (
                            "AFR 12.8–13.5 przy dużym obciążeniu (boost > 0.2 bar "
                            "lub MAP > 120 kPa, TPS > 40%, RPM > 3000)."
                        ),
                        afr,
                        afr is not None and 12.8 <= afr <= 13.5,
                    ),
                ]
            )
        else:
            self.violation_counters["afr_warn"] = 0
            self.violation_counters["afr_crit"] = 0

        clt = _number(state.get("clt"))
        rules.extend(
            [
                (
                    "clt_crit",
                    "Krytyczna temperatura płynu chłodzącego",
                    "CRITICAL",
                    "Temperatura płynu chłodzącego > 105°C.",
                    clt,
                    clt is not None and clt > 105,
                ),
                (
                    "clt_warn",
                    "Wysoka temperatura płynu chłodzącego",
                    "WARNING",
                    "Temperatura płynu chłodzącego od 100°C do 105°C.",
                    clt,
                    clt is not None and 100 <= clt <= 105,
                ),
            ]
        )
        oil_temp = _number(state.get("oil_temp"))
        rules.extend(
            [
                (
                    "oil_temp_crit",
                    "Krytyczna temperatura oleju",
                    "CRITICAL",
                    "Temperatura oleju > 125°C.",
                    oil_temp,
                    oil_temp is not None and oil_temp > 125,
                ),
                (
                    "oil_temp_warn",
                    "Wysoka temperatura oleju",
                    "WARNING",
                    "Temperatura oleju od 115°C do 125°C.",
                    oil_temp,
                    oil_temp is not None and 115 <= oil_temp <= 125,
                ),
            ]
        )

        active_thresholds: set[str] = set()
        for key, name, severity, description, value, violated in rules:
            count = self.violation_counters.get(key, 0)
            if not (required_updates[key] & updated_fields):
                if violated and count >= ALARM_DEBOUNCE_SAMPLES:
                    active_thresholds.add(key)
                continue
            if not violated:
                self.violation_counters[key] = 0
                continue
            count += 1
            self.violation_counters[key] = count
            if count >= ALARM_DEBOUNCE_SAMPLES:
                active_thresholds.add(key)
                self._latch_warning(
                    key=f"threshold:{key}",
                    name=name,
                    category="THRESHOLD",
                    severity=severity,
                    description=description,
                    value=value,
                    elapsed_time=elapsed_time,
                    state=state,
                    new_occurrence=count == ALARM_DEBOUNCE_SAMPLES,
                )
        self._active_thresholds = active_thresholds

    def _latch_warning(
        self,
        *,
        key: str,
        name: str,
        category: str,
        severity: str,
        description: str,
        value: float | None,
        elapsed_time: float,
        state: dict[str, Any],
        new_occurrence: bool,
    ) -> None:
        warning = self.latched_warnings.get(key)
        if warning is None:
            warning = {
                "key": key,
                "name": name,
                "category": category,
                "severity": severity,
                "description": description,
                "first_elapsed_time": elapsed_time,
                "last_elapsed_time": elapsed_time,
                "peak_value": value,
                "occurrences": 0,
                "conditions": {},
            }
            self.latched_warnings[key] = warning
        if new_occurrence:
            warning["occurrences"] += 1
            warning["last_elapsed_time"] = elapsed_time
        is_worst_value = False
        if value is not None:
            peak = warning["peak_value"]
            is_worst_value = peak is None or (
                value < peak if "oil_pressure" in key else value > peak
            )
            if is_worst_value:
                warning["peak_value"] = value
        if severity == "CRITICAL":
            warning["severity"] = severity
        if is_worst_value or new_occurrence:
            warning["conditions"] = {
                "rpm": _number(state.get("rpm")),
                "boost": _number(state.get("boost")),
                "map": _number(state.get("map")),
                "tps": _number(state.get("tps")),
            }

    def reset_session(self) -> None:
        with self.lock:
            self._reset_session_locked()
            self._session_key = None

    def _reset_session_locked(self) -> None:
        self.latest_state = {}
        self.history_buffer.clear()
        self.latched_warnings.clear()
        self.violation_counters.clear()
        self._active_thresholds.clear()
        self._active_ecu_codes.clear()
        self._last_warning_counter = None
        self._seen_frame_order.clear()
        self._seen_frames.clear()
        self._field_updated_at.clear()
        self._session_started_at = None
        self._raw_buffers = {
            channel: deque(maxlen=3) for channel in CONTINUOUS_CHANNELS
        }
        self._smoothed_values.clear()
        self._speed_samples.clear()

    def snapshot(
        self,
    ) -> tuple[
        dict[str, Any],
        list[dict[str, float | None]],
        list[dict[str, Any]],
        bool,
        str,
        set[str],
    ]:
        with self.lock:
            return (
                dict(self.latest_state),
                list(self.history_buffer),
                [dict(warning) for warning in self.latched_warnings.values()],
                self._connected,
                self._connection_message,
                set(self._active_thresholds),
            )
