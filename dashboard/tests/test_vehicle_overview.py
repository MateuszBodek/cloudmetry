import unittest

from streamlit.testing.v1 import AppTest


class VehicleOverviewTests(unittest.TestCase):
    def test_vehicle_card_displays_integer_drive_count(self) -> None:
        app = AppTest.from_string(
            """
import pandas as pd
from dashboard.historical.vehicles import render_vehicle_landing

render_vehicle_landing(pd.DataFrame({
    "vehicle_id": ["car", "car", "car"],
    "total_distance_km": [1, 2, 3],
}))
"""
        ).run(timeout=20)

        self.assertFalse(app.exception)
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Przejazdy"], "3")

    def test_warmup_averages_follow_filter_and_handle_missing_values(self) -> None:
        app = AppTest.from_string(
            """
from unittest.mock import patch
import pandas as pd
import streamlit as st
from dashboard.historical.overview import render_vehicle_overview

drives = pd.DataFrame({
    "drive_id": ["one", "two", "micro"],
    "start_timestamp": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"]),
    "is_repark_or_micro_trip_flag": [False, False, True],
    "time_to_clt_85c_s": ["120", 0, 600],
    "distance_to_clt_85c_km": [2, 0, 10],
    "time_to_oil_82c_s": [240, None, 600],
    "distance_to_oil_82c_km": [None, None, 10],
})
show_micro_trips = st.checkbox("Krótkie przejazdy")
if st.checkbox("Brak pomiarów"):
    drives = drives.drop(columns=[
        "time_to_clt_85c_s", "distance_to_clt_85c_km",
        "time_to_oil_82c_s", "distance_to_oil_82c_km",
    ])
with patch("dashboard.historical.overview.load_vehicle_telemetry", return_value=pd.DataFrame()), \\
     patch("dashboard.historical.overview.load_drive_route", return_value=pd.DataFrame()):
    render_vehicle_overview(drives, show_micro_trips, "car")
"""
        ).run(timeout=20)

        self.assertFalse(app.exception)
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Średni czas do 85°C płynu"], "1 min 0 s")
        self.assertEqual(metrics["Średni dystans do 85°C płynu"], "1.00 km")
        self.assertEqual(metrics["Średni czas do 82°C oleju"], "4 min 0 s")
        self.assertEqual(metrics["Średni dystans do 82°C oleju"], "Brak danych")

        app.checkbox[0].check().run(timeout=20)
        self.assertFalse(app.exception)
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Średni czas do 85°C płynu"], "4 min 0 s")
        self.assertEqual(metrics["Średni dystans do 82°C oleju"], "10.00 km")

        app.checkbox[1].check().run(timeout=20)
        self.assertFalse(app.exception)
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Średni czas do 85°C płynu"], "Brak danych")
        self.assertEqual(metrics["Średni dystans do 82°C oleju"], "Brak danych")


if __name__ == "__main__":
    unittest.main()
