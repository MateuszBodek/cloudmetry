# CloudMetry Gold Layer dashboard

Run the app from the repository root after syncing the project dependencies:

```powershell
uv sync
uv run streamlit run dashboard/app.py
```

The dashboard reads the Gold Delta tables using the same SeaweedFS/DuckDB settings
as `processing_worker`. It honors `S3_ENDPOINT`, `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, and the `GOLD_*_URI` variables defined
in `processing_worker/src/config.py`. The default Gold paths use the local
SeaweedFS S3 service at `localhost:8333`. Run the ETL successfully before
opening the dashboard so the Gold tables exist.

The **Podgląd na żywo** section subscribes to Mosquitto using
`MQTT_HOST` (default `127.0.0.1`), `MQTT_PORT` (default `1883`), and
`MQTT_LIVE_TOPIC` (default `cloudmetry/vehicle/+/+`). Live telemetry frames
are received with QoS 1. The live view retains the last valid value for a
missing telemetry field for at most two seconds, while alarm debounce counters
advance only on fresh samples for their sensor.

The Streamlit entry point and view modules are organized as follows:

- `app.py` owns page setup, navigation, and view dispatch.
- `historical/overview.py` and `historical/drive_explorer.py` render vehicle and
  drive-level history.
- `historical/tabs/` contains the six individual drive-analysis tabs.
- `live_view/page.py` and `live_view/store.py` implement the live view and its
  MQTT subscriber.
- `style.css` contains global dashboard styles; adjust `h3 { font-size: ...; }`
  there to change the `st.subheader` font size.
- `ui.py` provides shared formatting, chart, map, and metric helpers.
- `data.py` and `analytics.py` hold DuckDB access and reusable calculations.

The vehicle overview shows average time and distance to coolant at 85°C and oil
at 82°C, using the selected drive filters. Missing measurements are excluded;
drives already at the relevant temperature contribute zero.

In **Moje Przejazdy**, the selected drive can be permanently deleted from Bronze,
Silver, and Gold after confirming the action. Bronze files shared with other
drives are rewritten to retain their unrelated records. Do not delete a drive
while the ETL worker is processing data. Shared Silver weather data is retained
because it is not attributable to a single drive.
