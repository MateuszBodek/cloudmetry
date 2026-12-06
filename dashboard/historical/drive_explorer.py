# [AI-assisted: GitHub Copilot | reviewed & modified by author]
import logging

import pandas as pd
import streamlit as st

from dashboard.analytics import format_drive_duration
from dashboard.data import (
    load_drive_route,
    load_drive_summaries,
    load_drive_telemetry,
    load_vehicle_telemetry,
    load_vehicle_warning_counts,
)
from dashboard.deletion import delete_drive_from_database
from dashboard.historical.tabs.diagnostics import render_diagnostics_tab
from dashboard.historical.tabs.drive_meta import render_drive_meta_tab
from dashboard.historical.tabs.fuel import render_fuel_tab
from dashboard.historical.tabs.main import render_main_tab
from dashboard.historical.tabs.thermal import render_thermal_tab
from dashboard.historical.tabs.weather import render_weather_tab
from dashboard.ui import drive_label, row_value


@st.dialog("Potwierdzenie usunięcia przejazdu")
def _confirm_drive_deletion(vehicle_id: str, drive_id: str) -> None:
    st.warning(
        "Usunięcie jest trwałe. Przejazd zostanie usunięty z danych źródłowych "
        "Bronze oraz z tabel Silver i Gold. Nie wykonuj tej operacji podczas "
        "przetwarzania danych przez ETL."
    )
    st.code(drive_id)
    if st.button("Anuluj", key="cancel_drive_deletion"):
        st.rerun()
    if st.button(
        "Tak, usuń przejazd",
        type="primary",
        key="confirm_drive_deletion",
    ):
        try:
            with st.spinner("Usuwanie przejazdu ze wszystkich warstw…"):
                delete_drive_from_database(vehicle_id, drive_id)
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not delete drive %s for vehicle %s", drive_id, vehicle_id
            )
            st.error(
                "Nie udało się w pełni usunąć przejazdu. Sprawdź logi aplikacji "
                "przed ponowną próbą; operacja może wymagać dokończenia."
            )
            return

        load_drive_summaries.clear()
        load_vehicle_telemetry.clear()
        load_vehicle_warning_counts.clear()
        load_drive_telemetry.clear()
        load_drive_route.clear()
        st.session_state["selected_drive_id"] = None
        st.session_state["drive_explorer_mode"] = "list"
        st.session_state.pop("drive_selector_label", None)
        st.rerun()


def _drive_table(vehicle_drives: pd.DataFrame) -> pd.DataFrame:
    columns = [
        column
        for column in (
            "start_timestamp",
            "duration_seconds",
            "total_distance_km",
            "driving_style_category",
            "boost_weather_class",
            "total_warnings_delta",
            "trigger_errors_delta",
            "drive_id",
        )
        if column in vehicle_drives.columns
    ]
    table = vehicle_drives[columns].sort_values(
        "start_timestamp", ascending=False, na_position="last"
    )
    if "duration_seconds" in table:
        table["duration_seconds"] = table["duration_seconds"].map(format_drive_duration)
        table = table.rename(columns={"duration_seconds": "Czas przejazdu"})
    return table


def render_drive_explorer(
    vehicle_drives: pd.DataFrame, code_table: pd.DataFrame
) -> None:
    st.header("Moje Przejazdy")
    if vehicle_drives.empty:
        st.info("Ten pojazd nie ma zarejestrowanych przejazdów.")
        return
    if "drive_id" not in vehicle_drives:
        st.error("Tabela fct_drive_summary nie zawiera kolumny drive_id.")
        return
    warning_counts = load_vehicle_warning_counts(
        str(row_value(vehicle_drives.iloc[0], "vehicle_id"))
    )
    warning_counts_by_drive = {
        str(row["drive_id"]): int(row["total_warnings_delta"])
        for _, row in warning_counts.iterrows()
    }
    vehicle_drives = vehicle_drives.copy()
    vehicle_drives["total_warnings_delta"] = vehicle_drives["drive_id"].map(
        lambda drive_id: warning_counts_by_drive.get(str(drive_id), 0)
    )
    drives_by_id = {str(row["drive_id"]): row for _, row in vehicle_drives.iterrows()}
    drive_ids = list(drives_by_id)
    selected_id = str(st.session_state.get("selected_drive_id", ""))
    if selected_id not in drives_by_id:
        selected_id = drive_ids[0]
    drive_labels = [drive_label(drive_id, drives_by_id) for drive_id in drive_ids]
    selected_drive = drives_by_id[selected_id]
    vehicle_id = str(row_value(selected_drive, "vehicle_id"))

    mode = st.session_state.get("drive_explorer_mode", "list")
    if mode != "detail":
        st.caption("Wybierz przejazd, aby go otworzyć lub usunąć.")
        st.dataframe(
            _drive_table(vehicle_drives),
            hide_index=True,
            width="stretch",
        )
        selected_label = st.selectbox(
            "Wybierz przejazd",
            drive_labels,
            index=drive_ids.index(selected_id),
            key="drive_selector_label",
        )
        selected_id = drive_ids[drive_labels.index(selected_label)]
        selected_drive = drives_by_id[selected_id]
        vehicle_id = str(row_value(selected_drive, "vehicle_id"))
        open_col, delete_col = st.columns([5, 1])
        if open_col.button(
            "Otwórz wybrany przejazd",
            type="primary",
            key="open_selected_drive",
        ):
            st.session_state["selected_drive_id"] = selected_id
            st.session_state["drive_explorer_mode"] = "detail"
            st.rerun()
        if delete_col.button(
            "Usuń wybrany przejazd",
            key="delete_selected_drive",
            width="stretch",
        ):
            _confirm_drive_deletion(vehicle_id, selected_id)
        return

    selected_id = str(st.session_state.get("selected_drive_id", selected_id))
    if selected_id not in drives_by_id:
        selected_id = drive_ids[0]
        st.session_state["selected_drive_id"] = selected_id
    selected_drive = drives_by_id[selected_id]
    vehicle_id = str(row_value(selected_drive, "vehicle_id"))
    back_col, delete_col = st.columns([5, 1])
    if back_col.button("← Lista wszystkich przejazdów", key="back_to_drive_list"):
        st.session_state["drive_explorer_mode"] = "list"
        st.rerun()
    if delete_col.button(
        "Usuń ten przejazd",
        key="delete_selected_drive_detail",
        width="stretch",
    ):
        _confirm_drive_deletion(vehicle_id, selected_id)

    drive = selected_drive
    telemetry = load_drive_telemetry(vehicle_id, selected_id)
    route = load_drive_route(vehicle_id, selected_id)
    tabs = st.tabs(
        [
            "Przegląd Przejazdu",
            "Kontekst i Dynamika",
            "Paliwo i Strojenie",
            "Termika i Smarowanie",
            "Pogoda i Boost Weather",
            "Diagnostyka, Zapłon i Błędy",
        ]
    )
    with tabs[0]:
        render_main_tab(drive, telemetry, route)
    with tabs[1]:
        render_drive_meta_tab(drive, telemetry)
    with tabs[2]:
        render_fuel_tab(drive, telemetry)
    with tabs[3]:
        render_thermal_tab(drive, telemetry)
    with tabs[4]:
        render_weather_tab(drive, telemetry)
    with tabs[5]:
        render_diagnostics_tab(drive, telemetry, code_table)
