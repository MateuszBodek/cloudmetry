# [AI-assisted: GitHub Copilot | reviewed & modified by author]
from __future__ import annotations

from datetime import UTC, datetime
from html import escape
from typing import Any

import plotly.graph_objects as go
import streamlit as st

from dashboard.live_view.store import LiveTelemetryStore

LIVE_CONNECTED_REFRESH_SECONDS = 0.2
LIVE_DISCONNECTED_REFRESH_SECONDS = 0.5


@st.cache_resource(show_spinner="Łączenie z brokerem MQTT…")
def get_live_store(vehicle_id: str | None) -> LiveTelemetryStore:
    store = LiveTelemetryStore(vehicle_id=vehicle_id)
    store.start()
    return store


def _format_value(value: Any, suffix: str = "", precision: int = 1) -> str:
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return "—"
    if numeric_value != numeric_value or abs(numeric_value) == float("inf"):
        return "—"
    return f"{numeric_value:.{precision}f}{suffix}"


def _elapsed_label(elapsed: float | None) -> str:
    if elapsed is None or elapsed < 0:
        return "00:00.000"
    minutes, remainder = divmod(elapsed, 60)
    seconds = int(remainder)
    milliseconds = round((remainder - seconds) * 1000)
    if milliseconds == 1000:
        seconds += 1
        milliseconds = 0
    if seconds == 60:
        minutes += 1
        seconds = 0
    return f"{int(minutes):02d}:{seconds:02d}.{milliseconds:03d}"


def _sample_age_label(
    state: dict[str, Any],
    connected: bool,
    now: datetime | None = None,
) -> str | None:
    received_at = state.get("received_at")
    if not isinstance(received_at, str):
        return "Opóźnienie edge-to-panel: —" if connected else None

    try:
        received_at_time = datetime.fromisoformat(received_at)
    except ValueError:
        return "Opóźnienie edge-to-panel: —" if connected else None
    if received_at_time.tzinfo is None:
        received_at_time = received_at_time.replace(tzinfo=UTC)

    current_time = now or datetime.now(UTC)
    received_at_time = received_at_time.astimezone(UTC)
    age_ms = (current_time - received_at_time).total_seconds() * 1000
    age_label = (
        "zegary niesynchronizowane"
        if age_ms < -100
        else f"{max(0.0, age_ms):.0f} ms"
        if age_ms < 1000
        else f"{age_ms / 1000:.2f} s"
    )
    if not connected:
        return f"Wiek ostatniej próbki: {age_label}"

    generated_at = state.get("generated_at")
    if not isinstance(generated_at, str):
        return f"Opóźnienie edge-to-panel: — · Czas od odbioru w panelu: {age_label}"
    try:
        generated_at_time = datetime.fromisoformat(generated_at)
    except ValueError:
        return f"Opóźnienie edge-to-panel: — · Czas od odbioru w panelu: {age_label}"
    if generated_at_time.tzinfo is None:
        generated_at_time = generated_at_time.replace(tzinfo=UTC)

    latency_ms = (
        received_at_time - generated_at_time.astimezone(UTC)
    ).total_seconds() * 1000
    latency_label = (
        "zegary niesynchronizowane"
        if latency_ms < -100
        else f"{max(0.0, latency_ms):.0f} ms"
        if latency_ms < 1000
        else f"{latency_ms / 1000:.2f} s"
    )
    return (
        f"Opóźnienie edge-to-panel: {latency_label} · "
        f"Czas od odbioru w panelu: {age_label}"
    )


def _warning_peak(warning: dict[str, Any]) -> str:
    key = str(warning.get("key", ""))
    value = warning.get("peak_value")
    if key.startswith("ecu:"):
        return _format_value(value, precision=0)
    if "oil_pressure" in key:
        return _format_value(value, " bar")
    if "clt" in key or "oil_temp" in key:
        return _format_value(value, " °C")
    if "afr" in key:
        return _format_value(value, " AFR")
    return _format_value(value)


def _card(title: str, value: str, level: str = "ok", detail: str = "") -> str:
    return (
        f'<div class="live-card {escape(level)}">'
        f'<div class="live-card-title">{escape(title)}</div>'
        f'<div class="live-card-value">{escape(value)}</div>'
        f'<div class="live-card-detail">{escape(detail)}</div>'
        "</div>"
    )


def _threshold_level(
    warning_keys: set[str], warning_key: str, critical_key: str
) -> str:
    if critical_key in warning_keys:
        return "critical"
    if warning_key in warning_keys:
        return "warning"
    return "ok"


def _render_banner(
    warnings: list[dict[str, Any]],
    connected: bool,
    connection_message: str,
    elapsed: float | None,
    sample_age: str | None,
) -> None:
    if warnings:
        severity = (
            "critical"
            if any(warning.get("severity") == "CRITICAL" for warning in warnings)
            else "warning"
        )
        recent = sorted(
            warnings,
            key=lambda warning: warning.get("last_elapsed_time", 0),
            reverse=True,
        )[:3]
        recent_labels = ", ".join(
            f"{warning.get('name', 'Ostrzeżenie')} ({_warning_peak(warning)})"
            for warning in recent
        )
        message = (
            f"⚠ WYKRYTO OSTRZEŻENIA PODCZAS PRZEJAZDU "
            f"({len(warnings)}): {recent_labels} — przejdź do zakładki "
            "Warningi i Diagnostyka"
        )
    else:
        severity = "ok" if connected else "warning"
        message = (
            f"SYSTEM OK | Czas przejazdu: {_elapsed_label(elapsed)} | "
            "MQTT (QoS=1): POŁĄCZONO"
            if connected
            else f"MQTT (QoS=1): BRAK POŁĄCZENIA · {connection_message}"
        )
    details = []
    if warnings and not connected:
        details.append(f"MQTT: {connection_message}")
    if sample_age:
        details.append(sample_age)
    connection_detail = f" · {' · '.join(details)}" if details else ""
    st.markdown(
        f'<div class="live-banner {severity}">{escape(message)}'
        f"{escape(connection_detail)}</div>",
        unsafe_allow_html=True,
    )


def _render_main(state: dict[str, Any], active_thresholds: set[str]) -> None:
    st.subheader("Zdrowie silnika")
    clt_level = _threshold_level(active_thresholds, "clt_warn", "clt_crit")
    oil_temp_level = _threshold_level(
        active_thresholds, "oil_temp_warn", "oil_temp_crit"
    )
    pressure_level = _threshold_level(
        active_thresholds, "oil_pressure_warn", "oil_pressure_crit"
    )
    st.markdown(
        "<div class='live-card-row'>"
        + _card("Temperatura wody", _format_value(state.get("clt"), " °C"), clt_level)
        + _card(
            "Temperatura oleju",
            _format_value(state.get("oil_temp"), " °C"),
            oil_temp_level,
        )
        + _card(
            "Ciśnienie oleju",
            _format_value(state.get("oil_pressure"), " bar"),
            pressure_level,
        )
        + "</div>",
        unsafe_allow_html=True,
    )

    st.subheader("Napęd i doładowanie")
    afr_coasting = bool(state.get("afr_coasting", True))
    afr_level = (
        "neutral"
        if afr_coasting
        else _threshold_level(active_thresholds, "afr_warn", "afr_crit")
    )
    afr_detail = (
        "COASTING · alarm AFR nieaktywny" if afr_coasting else "Pod obciążeniem"
    )
    st.markdown(
        "<div class='live-card-row'>"
        + _card("Doładowanie", _format_value(state.get("boost"), " bar"), "ok")
        + _card(
            "AFR",
            _format_value(state.get("afr")),
            afr_level,
            afr_detail,
        )
        + _card("Prędkość", _format_value(state.get("speed_kph"), " km/h"), "ok")
        + _card("Obroty", _format_value(state.get("rpm"), " RPM", 0), "ok")
        + "</div>",
        unsafe_allow_html=True,
    )

    st.subheader("Dynamika i czas")
    x_g = state.get("x_g")
    y_g = state.get("y_g")
    st.markdown(
        "<div class='live-card-row'>"
        + _card("Przeciążenie wzdłużne", _format_value(x_g, " G", 2))
        + _card("Przeciążenie poprzeczne", _format_value(y_g, " G", 2))
        + _card(
            "Czas przejazdu",
            _elapsed_label(state.get("elapsed_time")),
            "timer",
        )
        + "</div>",
        unsafe_allow_html=True,
    )
    if not state:
        st.info("Oczekiwanie na pierwszą ramkę telemetrii z MQTT.")


def _render_warnings(
    store: LiveTelemetryStore,
    warnings: list[dict[str, Any]],
    state: dict[str, Any],
) -> None:
    st.subheader("Centrum alarmowe")
    st.caption(
        f"Sesja: {state.get('drive_id', 'oczekiwanie na przejazd')} · "
        f"Zatrzaśnięte alarmy: {len(warnings)}"
    )
    if st.button(
        "Wyczyść historię alarmów / Reset sesji",
        key="live_reset_session",
    ):
        store.reset_session()
        st.rerun(scope="fragment")
    if not warnings:
        st.success("Brak zatrzaśniętych błędów i ostrzeżeń w tej sesji.")
        return

    for warning in sorted(
        warnings,
        key=lambda item: item.get("first_elapsed_time", 0),
        reverse=True,
    ):
        severity = str(warning.get("severity", "WARNING"))
        level_class = "critical" if severity == "CRITICAL" else "warning"
        conditions = warning.get("conditions", {})
        condition_summary = (
            f"RPM {_format_value(conditions.get('rpm'), precision=0)} · "
            f"Boost {_format_value(conditions.get('boost'), ' bar')} · "
            f"MAP {_format_value(conditions.get('map'), ' kPa')} · "
            f"TPS {_format_value(conditions.get('tps'), '%')}"
        )
        st.markdown(
            f'<div class="live-warning-card {level_class}">'
            f'<div class="live-warning-heading">'
            f"{escape(str(warning.get('name', 'Ostrzeżenie')))}"
            f"<span>{escape(severity)}</span></div>"
            f'<div class="live-warning-meta">'
            f"{escape(str(warning.get('category', '')))} · "
            f"od {_elapsed_label(warning.get('first_elapsed_time'))} "
            f"do {_elapsed_label(warning.get('last_elapsed_time'))} · "
            f"wystąpienia: {int(warning.get('occurrences', 0))} · "
            f"szczyt: {_warning_peak(warning)}"
            f"</div>"
            f'<div class="live-warning-meta">{escape(condition_summary)}</div>'
            f'<div class="live-warning-description">'
            f"{escape(str(warning.get('description', '')))}"
            "</div></div>",
            unsafe_allow_html=True,
        )


def _make_live_chart(
    history: list[dict[str, float | None]],
    *,
    field: str,
    title: str,
    unit: str,
    thresholds: tuple[tuple[float, str, str], ...],
) -> go.Figure:
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=[sample["elapsed_time"] for sample in history],
            y=[sample[field] for sample in history],
            mode="lines",
            name=title,
            line={"color": "#38bdf8", "width": 3},
            connectgaps=False,
        )
    )
    for value, label, color in thresholds:
        figure.add_hline(
            y=value,
            line={"color": color, "dash": "dash", "width": 2},
            annotation_text=label,
            annotation_position="top left",
        )
    figure.update_layout(
        title=title,
        height=300,
        margin={"l": 12, "r": 18, "t": 48, "b": 42},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(13,20,30,.8)",
        font={"color": "#e5e7eb"},
        xaxis_title="Czas od rozpoczęcia przejazdu [s]",
        yaxis_title=unit,
        uirevision=field,
        showlegend=False,
    )
    figure.update_xaxes(gridcolor="rgba(148,163,184,.16)")
    figure.update_yaxes(gridcolor="rgba(148,163,184,.16)")
    return figure


def _render_charts(history: list[dict[str, float | None]]) -> None:
    if not history:
        st.info("Wykresy pojawią się po odebraniu próbek telemetrycznych.")
        return
    charts = (
        _make_live_chart(
            history,
            field="oil_pressure",
            title="Ciśnienie oleju",
            unit="bar",
            thresholds=((1.5, "Próg 1.5 bar", "#ef4444"),),
        ),
        _make_live_chart(
            history,
            field="oil_temp",
            title="Temperatura oleju",
            unit="°C",
            thresholds=(
                (115, "Ostrzeżenie 115°C", "#f59e0b"),
                (125, "Krytyczne 125°C", "#ef4444"),
            ),
        ),
        _make_live_chart(
            history,
            field="clt",
            title="Temperatura wody",
            unit="°C",
            thresholds=(
                (100, "Ostrzeżenie 100°C", "#f59e0b"),
                (105, "Krytyczne 105°C", "#ef4444"),
            ),
        ),
    )
    for figure, key in zip(
        charts,
        ("live_oil_pressure", "live_oil_temp", "live_clt"),
        strict=True,
    ):
        st.plotly_chart(
            figure,
            key=key,
            width="stretch",
            config={"displayModeBar": False},
        )


def _render_live_telemetry_fragment(
    vehicle_id: str | None, expected_connected: bool
) -> None:
    store = get_live_store(vehicle_id)
    state, history, warnings, connected, message, active_thresholds = store.snapshot()
    if connected != expected_connected:
        st.rerun()
    _render_banner(
        warnings,
        connected,
        message,
        state.get("elapsed_time"),
        _sample_age_label(state, connected),
    )
    tabs = st.tabs(["Main", "Warningi i Diagnostyka", "Wykresy Live"])
    with tabs[0]:
        _render_main(state, active_thresholds)
    with tabs[1]:
        _render_warnings(store, warnings, state)
    with tabs[2]:
        _render_charts(history)


@st.fragment(
    run_every=LIVE_CONNECTED_REFRESH_SECONDS,
    key="live-telemetry-connected",
)
def _live_telemetry_connected_fragment(vehicle_id: str | None) -> None:
    _render_live_telemetry_fragment(vehicle_id, expected_connected=True)


@st.fragment(
    run_every=LIVE_DISCONNECTED_REFRESH_SECONDS,
    key="live-telemetry-disconnected",
)
def _live_telemetry_disconnected_fragment(vehicle_id: str | None) -> None:
    _render_live_telemetry_fragment(vehicle_id, expected_connected=False)


def render_live_view(vehicle_id: str | None = None) -> None:
    st.header("Podgląd na żywo")
    st.caption("Telemetria z brokera Mosquitto · subskrypcja MQTT QoS 1")
    if vehicle_id:
        st.caption(f"Pojazd · {vehicle_id}")
    st.markdown(
        """
        <style>
        .live-banner {
            border-radius: 10px;
            padding: 12px 18px;
            margin: 0 0 18px;
            font-weight: 700;
            font-size: 1.02rem;
            border: 1px solid;
        }
        .live-banner.ok {
            color: #bbf7d0;
            background: #052e1a;
            border-color: #16a34a;
        }
        .live-banner.warning {
            color: #fef3c7;
            background: #713f12;
            border-color: #f59e0b;
        }
        .live-banner.critical {
            color: #fee2e2;
            background: #7f1d1d;
            border-color: #ef4444;
        }
        .live-card-row {
            display: flex;
            gap: 14px;
            margin: 4px 0 22px;
        }
        .live-card {
            flex: 1;
            min-width: 0;
            border: 1px solid #334155;
            border-radius: 14px;
            padding: 18px 20px;
            background: #111827;
            min-height: 108px;
        }
        .live-card.ok {
            border-color: #16a34a;
            background: #052e1a;
        }
        .live-card.neutral {
            border-color: #475569;
            background: #1e293b;
        }
        .live-card.warning {
            border-color: #f59e0b;
            background: #713f12;
        }
        .live-card.critical {
            border-color: #ef4444;
            background: #7f1d1d;
            animation: live-pulse 1.5s infinite;
        }
        .live-card.timer {
            border-color: #38bdf8;
            background: #082f49;
        }
        .live-card-title {
            color: #cbd5e1;
            font-size: 1rem;
            font-weight: 600;
        }
        .live-card-value {
            color: #f8fafc;
            font-size: clamp(1.7rem, 3vw, 2.5rem);
            font-weight: 750;
            margin-top: 8px;
        }
        .live-card-detail {
            color: #cbd5e1;
            font-size: .88rem;
            margin-top: 5px;
        }
        .live-warning-card {
            border: 1px solid;
            border-radius: 12px;
            padding: 16px 18px;
            margin: 10px 0;
            background: #111827;
        }
        .live-warning-card.warning {
            border-color: #f59e0b;
        }
        .live-warning-card.critical {
            border-color: #ef4444;
        }
        .live-warning-heading {
            display: flex;
            justify-content: space-between;
            gap: 12px;
            font-size: 1.12rem;
            font-weight: 700;
        }
        .live-warning-heading span {
            font-size: .85rem;
        }
        .live-warning-meta {
            color: #cbd5e1;
            margin-top: 8px;
            font-size: .9rem;
        }
        .live-warning-description {
            color: #f8fafc;
            margin-top: 10px;
        }
        @keyframes live-pulse {
            0%, 100% {
                box-shadow: 0 0 0 rgba(239,68,68,0);
            }
            50% {
                box-shadow: 0 0 20px rgba(239,68,68,.4);
            }
        }
        @media (max-width: 800px) {
            .live-card-row {
                flex-wrap: wrap;
            }
            .live-card {
                flex-basis: 40%;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    store = get_live_store(vehicle_id)
    if store.snapshot()[3]:
        _live_telemetry_connected_fragment(vehicle_id)
    else:
        _live_telemetry_disconnected_fragment(vehicle_id)
