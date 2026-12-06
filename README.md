
# CloudMetry

CloudMetry is a local vehicle-telemetry pipeline and dashboard. A simulator
replays ECU, GPS and accelerometer recordings over MQTT; Redpanda Connect
forwards the events to Kafka and writes Bronze Parquet files to SeaweedFS.
A manually launched DuckDB/dbt/Delta Lake ETL creates Silver and Gold tables,
which the Streamlit dashboard uses for historical analysis. The dashboard also
subscribes directly to MQTT for live telemetry.

## Requirements and quick start

- Docker with Compose, Python 3.13 or newer, and [uv](https://docs.astral.sh/uv/).
- Internet access for Open-Meteo weather data and the DuckDB extensions used by
  the ETL and dashboard.
- The simulator's input files in `car_simulator/data/4/`: `test_log_4.csv`,
  `Location.csv`, and `Accelerometer.csv`. These files are local inputs and
  are not currently tracked by Git. Supply them before running the simulator,
  or change the dataset path in `car_simulator/src/main.py`.

Run the following from the repository root:

```powershell
uv sync
docker compose up -d
uv run --project . --package car_simulator python -m src.main
```

In another terminal, wait until the writer has flushed at least one batch
(up to 30 seconds), then run the ETL:

```powershell
uv run python -m processing_worker.src.main
uv run streamlit run dashboard/app.py
```

Open the Streamlit URL printed in the terminal (normally
`http://localhost:8501`). Compose starts the infrastructure only: the
simulator, ETL and dashboard are separate host processes. ETL runs once and
exits; run it again after new Bronze files arrive. For historical analysis,
perform a successful ETL run before opening the dashboard so its Gold tables
exist.

## Project layout

- `car_simulator/` — CSV replay and persistent MQTT offline buffer.
- `queue_worker/redpanda-connect/` — MQTT-to-Kafka and Kafka-to-Parquet configuration.
- `processing_worker/` — weather enrichment, incremental ETL and dbt models.
- `dashboard/` — historical and live Streamlit views; see
  [dashboard/README.md](dashboard/README.md).
- `common/` — shared utilities and lakehouse SQL.
- `docker-compose.yaml` — local broker, streaming and storage services.

## Start the local brokers and MQTT-to-Kafka bridge

Start the services from the repository root:

```sh
docker compose up -d
```

Mosquitto accepts vehicle streams on `localhost:1883`. Redpanda Connect
subscribes to `cloudmetry/vehicle/+/+` and writes each raw sample to the
`vehicle-telemetry` Kafka topic. The simulator uses separate MQTT topics for
`telemetry`, `gps`, and `accelerometer`. Redpanda Connect uses the payload's
`vehicle_id` as the Kafka record key. The topic is created with 12 partitions;
records with the same vehicle ID are therefore routed to the same partition.

Run the simulator from the repository root in a second terminal. Selecting
the workspace package makes `common` available in the workspace environment:

```sh
uv run --project . --package car_simulator python -m src.main
```

The simulator reads
`car_simulator/data/4/test_log_4.csv`,
`car_simulator/data/4/Location.csv`, and
`car_simulator/data/4/Accelerometer.csv`. ECU telemetry is filtered to the 63
columns listed in `car_simulator/data/core_telemetry_columns.txt`; headers are
published as lowercase snake_case keys (for example, `RPM` becomes `rpm`). The
units row and `MARK` rows are skipped. For duplicate headers, the simulator
selects the first occurrence with a non-empty unit, or the first occurrence if
none has a unit. The sensor files'
`seconds_elapsed` values share the
telemetry `Time` origin, so all streams use one playback clock and their
original offsets are preserved. Location samples are linearly interpolated to
20 Hz; `speed` is converted from m/s to `speed_kph` and `bearing` is published
as `heading_deg`. Accelerometer samples are averaged in groups of five; the
output rate therefore depends on the input rate. For x/y/z input, the
simulator assumes m/s² and converts it to `x_g`/`y_g`/`z_g`; inputs already
named `x_g`/`y_g`/`z_g` are kept in g. Sensor payloads use these canonical
fields. The
original CSV files are left unchanged. The simulator publishes each sample
separately using the existing `telemetry`, `gps`, and `accelerometer` MQTT
topics and envelope. A new UUID `drive_id` is generated for each run and
attached unchanged to every event. GPS samples include the source CSV's
recording timestamp as `recorded_at_epoch_s`; weather enrichment does not fall
back to the upload timestamp when source recording time is missing.

### Edge offline buffer

The simulator persists each outgoing MQTT frame in the SQLite WAL database
`car_simulator/data/edge_buffer.sqlite3` before sending it. If Mosquitto is
unavailable, samples continue to be generated on the playback clock and remain
in the local FIFO buffer; a background worker forwards them with QoS 1 after
the broker reconnects. A lost acknowledgement can cause a frame to be
delivered more than once, as expected with QoS 1.

To test the offline buffer manually, start the simulator in one terminal:

```sh
uv run --project . --package car_simulator python -m src.main
```

While samples are being generated, stop Mosquitto from another terminal:

```sh
docker compose stop mqtt
```

After allowing the simulator to buffer samples, restore the broker:

```sh
docker compose start mqtt
```

The simulator logs the reconnect and the number of frames synchronized from
SQLite.

The Silver tables store GPS and accelerometer values in individual columns,
without duplicate `data_json` columns. Telemetry stores each configured ECU
field as an individual numeric column. Gold aligns these columns with the
accelerometer timeline and does not duplicate the sensor payloads as JSON.

Redpanda exposes its Kafka API on `localhost:9092`, but advertises
`redpanda:9092`, which is resolvable inside the Compose network; a host Kafka
client must also be able to resolve and reach that advertised address. The
MQTT-to-Kafka Redpanda Connect HTTP endpoint is available at `localhost:4195`.

## Store telemetry as Parquet in SeaweedFS

The `parquet-writer` service consumes `vehicle-telemetry` with its own Kafka
consumer group, batches up to 5000 records or 30 seconds, encodes each batch as
Zstandard-compressed Parquet, and uploads it to the `bronze` SeaweedFS S3
bucket. Objects are written under unique `telemetry/` paths. The short flush
interval reduces Bronze visibility delay but creates more, smaller objects than
a longer interval. Each Parquet row contains one raw stream
sample, with its `drive_id`, stream name, timestamps, and data as JSON text.
Use `drive_id` to group rows across Parquet files belonging to the same run.
Time-series alignment is intentionally deferred to the Bronze-to-Silver
transformation.

Start the full stack with `docker compose up -d`. SeaweedFS's S3 API is
available at `http://localhost:8333`; the filer UI is available at
`http://localhost:8888`. The local-only S3 credentials are configured in
`queue_worker/redpanda-connect/seaweedfs-s3.json` and the Parquet writer config.
Change them together before exposing this development stack to other users or
networks.

Compose configures two SeaweedFS services: `seaweedfs` runs the Master, Filer
and S3 gateway using `seaweedfs-data` at `/data`, while `seaweedfs-volume-2`
runs a volume server using `seaweedfs-volume2-data`. Both services use
`dc1`/`rack1` and configure their volume limit as `0`;
the master's `001` default replication setting requests one additional copy for
new writes. The existing `seaweedfs-data` volume is reused when Compose
recreates the first container; do not use `docker compose down -v` if you need
to preserve stored data.

SeaweedFS uses the `bronze`, `silver`, and `gold` buckets for raw Parquet,
Silver Delta tables and ETL state, and Gold Delta tables. The `seaweedfs-init`
service creates all three buckets. `parquet-writer` writes Bronze files below
the `telemetry/` object prefix. To check that Parquet files were uploaded after
sending telemetry, wait for the writer's
30-second batch period (or until it receives 5000 records), then run:

```sh
docker exec -i cloudmetry_seaweedfs_dev sh -c "printf 'fs.ls -p /buckets/bronze/telemetry\n' | weed shell -master=localhost:9333 -filer=localhost:8888"
```

The listing should contain files ending in `.parquet`. To inspect cluster
membership and volumes, run:

```powershell
"cluster.status`nvolume.list`n" | docker exec -i cloudmetry_seaweedfs_dev weed shell -master=localhost:9333
```

Changing the default replication setting does not copy existing volumes. To
optionally add the configured replica for old data, first make sure both volume
nodes are online and have enough free disk space, then run this maintenance
command. It may transfer a substantial amount of data:

```powershell
"lock`nvolume.fix.replication`nunlock`n" | docker exec -i cloudmetry_seaweedfs_dev weed shell -master=localhost:9333
```

You can check writer errors with
`docker logs --tail 50 cloudmetry_parquet_writer_dev`. SeaweedFS data is stored
in the `seaweedfs-data` and `seaweedfs-volume2-data` Docker volumes.
`docker compose down` preserves them; `docker compose down -v` deletes them.
If the writer reports `403 SignatureDoesNotMatch`, make sure the credentials in
`queue_worker/redpanda-connect/parquet-writer.yaml` match those in
`queue_worker/redpanda-connect/seaweedfs-s3.json`, then restart it with
`docker compose restart parquet-writer`.

### Reset all previously stored telemetry

To start clean, stop the stack and remove its named data volumes:

```sh
docker compose down -v
docker compose up -d
```

**This permanently deletes all Redpanda Kafka data and all SeaweedFS S3 data**
in both SeaweedFS volumes: Bronze Parquet files, Silver and Gold Delta tables,
and the processed-file state. The CSV source files and bind-mounted Mosquitto
logs are not deleted.
After the services are ready, run the simulator and then the incremental ETL
again. `docker compose up -d` recreates the Kafka topic and required S3 buckets.

## Run the incremental Lakehouse ETL

The `processing_worker` reads `s3://bronze/telemetry/**/*.parquet`, enriches
GPS samples with hourly Open-Meteo observations, and uses the dbt project in
`processing_worker/dbt_cloudmetry` to merge the `gps`, `telemetry`, and
`accelerometer` streams into separate Silver Delta tables.
Weather is looked up by the GPS recording timestamp (not the ETL upload time),
using the Europe/Warsaw timezone. The GPS timestamp is retained as
`recorded_at`; weather columns include temperature, precipitation, surface
pressure, relative humidity, and wind speed. GPS speed is stored in km/h.
Bronze records with a `speed` field are interpreted as metres per second and
converted to km/h; existing `speed_kph` values are preserved. Recent drives
use the recent forecast endpoint for past hourly values; older drives use the
archive endpoint.
Gold provides a high-frequency, accelerometer-grain
`gold_drive_telemetry` OBT with speed fusion, derived dynamics, and freshness
checks (500 ms for telemetry, 2 seconds for GPS, and 30 minutes for the
matched hourly weather observation). Stale sensor values are nulled. The
`fct_drive_summary` model aggregates engineering metrics to one row per drive
and links to drive metadata, weather, fuel, thermal, and rusEFI error-code
dimensions. The original stream names are retained in Bronze and as the
Silver table names. Processed Bronze object paths are recorded in
`s3://silver/_processed_files` only after the dbt models and Delta compaction
succeed.
The process is safe to retry after an interrupted run because its table writes
are key-based Delta merges.

Run it from the repository root after installing the workspace dependencies:

```sh
uv sync
uv run python -m processing_worker.src.main
```

The defaults target SeaweedFS at `http://localhost:8333` and use the local
development credentials configured for this stack. Override them with
`S3_ENDPOINT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_REGION`.
Table locations can be overridden with `BRONZE_GLOB`, `SILVER_GPS_URI`,
`SILVER_TELEMETRY_URI`, `SILVER_ACCELEROMETER_URI`,
`SILVER_WEATHER_URI`, `PROCESSED_FILES_URI`, `GOLD_TELEMETRY_URI`, and
`GOLD_DRIVE_SUMMARY_URI`, `GOLD_DIM_DRIVE_META_URI`,
`GOLD_DIM_WEATHER_CONDITIONS_URI`, `GOLD_DIM_FUEL_PROFILE_URI`,
`GOLD_DIM_THERMAL_PROFILE_URI`, `GOLD_DIM_RUSEFI_ERROR_CODE_URI`, and
`DBT_STAGING_URI`.
`WEATHER_TIMEOUT_SECONDS` and `WEATHER_RETRIES` tune Open-Meteo request
handling. `DUCKDB_THREADS` limits DuckDB parallelism (defaults to `4`). Run
only one writer for a given set of Delta tables at a time. SeaweedFS replication
does not make concurrent ETL writers safe.
If Open-Meteo exhausts its retries for a location/date range (for example
during a temporary 503 outage), that weather range is logged and skipped while
the telemetry batch continues; weather for successful ranges is still merged.
After a successful ETL run, the files are marked processed even if some weather
requests failed, so repeating the ETL alone does not retry those ranges.
To remove legacy duplicate JSON columns from Silver and Gold tables, set
`RESET_LAKEHOUSE_TABLES=true` for one ETL run. This clears rows from affected
tables and the processed-file state, then replays all Bronze files; Bronze
data is not deleted. After a successful run, set it back to `false`.
If an earlier ETL run already recorded Bronze files in the processed-files
table, set `PROCESSED_FILES_URI=s3://silver/_processed_files_v2` for the first
run of this three-stream version so those existing files are backfilled. Keep
using that state-table URI for subsequent runs.

## Dashboard

The historical view provides vehicle summaries, filters and six drive-analysis
tabs covering dynamics, fuel, thermal data, weather and diagnostics. The live
view subscribes to MQTT with QoS 1 and shows live readings, charts and
warnings. Configure its connection with `MQTT_HOST` (default `127.0.0.1`),
`MQTT_PORT` (default `1883`) and `MQTT_LIVE_TOPIC` (default
`cloudmetry/vehicle/+/+`).

In **Moje Przejazdy**, a confirmed deletion removes a drive from Bronze,
Silver and Gold. Shared Bronze files are rewritten to retain other drives;
shared Silver weather data is retained. Deletion is permanent and may need
manual completion after an error. Do not delete drives while ETL is running.

## Tests

From the repository root, after `uv sync`:

```powershell
uv run pytest
```
