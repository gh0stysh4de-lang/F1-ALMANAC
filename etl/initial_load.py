"""
F1 Encyclopedia — Initial Historical Load
Restores the 14 core tables from the Kaggle/Ergast CSV dump into BigQuery.

Written to recover from the Sandbox 60-day auto-expiry that deleted the
historical tables (results, races, drivers, ...). The three AI/manually
authored tables — season_descriptions, driver_descriptions, circuit_turns —
are NOT touched here; they survived and must be left alone.

Run once, locally, with billing enabled on the project. After this, run
update_season.py to layer the current (2025-2026) season on top from Jolpica.

Usage (PowerShell):
    $env:GOOGLE_APPLICATION_CREDENTIALS="C:\\path\\to\\sa-key.json"
    python initial_load.py "C:\\Users\\gh0st\\Downloads\\archive"

The CSV directory is the single positional argument.
"""
import os
import sys
import logging

import pandas as pd
from google.cloud import bigquery

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "f1-encyclopedia-498914")
DATASET = "f1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s")
log = logging.getLogger(__name__)

# Explicit schemas, matching f1_database_schema.md exactly. Autodetect is
# deliberately NOT used: it would guess `date`/`dob` as DATE (they're stored as
# STRING here), turn `positionText` ("R", "D", "1") into a number and choke,
# and mis-type `fastestLapSpeed` / `q1` / `duration` (all STRING, not float).
# Every column is pinned so the recreated tables are byte-for-byte the shape
# the app's SQL and the ETL's build_mappings() already expect.
STR, INT, FLT = "STRING", "INT64", "FLOAT64"

SCHEMAS = {
    "seasons": [("year", INT), ("url", STR)],
    "circuits": [
        ("circuitId", INT), ("circuitRef", STR), ("name", STR),
        ("location", STR), ("country", STR), ("lat", FLT), ("lng", FLT),
        ("alt", FLT), ("url", STR),
    ],
    "constructors": [
        ("constructorId", INT), ("constructorRef", STR), ("name", STR),
        ("nationality", STR), ("url", STR),
    ],
    "drivers": [
        ("driverId", INT), ("driverRef", STR), ("number", INT), ("code", STR),
        ("forename", STR), ("surname", STR), ("dob", STR), ("nationality", STR),
        ("url", STR),
    ],
    "races": [
        ("raceId", INT), ("year", INT), ("round", INT), ("circuitId", INT),
        ("name", STR), ("date", STR), ("time", STR), ("url", STR),
        ("fp1_date", STR), ("fp1_time", STR), ("fp2_date", STR), ("fp2_time", STR),
        ("fp3_date", STR), ("fp3_time", STR), ("quali_date", STR), ("quali_time", STR),
        ("sprint_date", STR), ("sprint_time", STR),
    ],
    "status": [("statusId", INT), ("status", STR)],
    "results": [
        ("resultId", INT), ("raceId", INT), ("driverId", INT), ("constructorId", INT),
        ("number", INT), ("grid", INT), ("position", INT), ("positionText", STR),
        ("positionOrder", INT), ("points", FLT), ("laps", INT), ("time", STR),
        ("milliseconds", INT), ("fastestLap", INT), ("rank", INT),
        ("fastestLapTime", STR), ("fastestLapSpeed", STR), ("statusId", INT),
    ],
    "qualifying": [
        ("qualifyId", INT), ("raceId", INT), ("driverId", INT), ("constructorId", INT),
        ("number", INT), ("position", INT), ("q1", STR), ("q2", STR), ("q3", STR),
    ],
    "sprint_results": [
        ("resultId", INT), ("raceId", INT), ("driverId", INT), ("constructorId", INT),
        ("number", INT), ("grid", INT), ("position", INT), ("positionText", STR),
        ("positionOrder", INT), ("points", FLT), ("laps", INT), ("time", STR),
        ("milliseconds", INT), ("fastestLap", INT), ("fastestLapTime", STR),
        ("statusId", INT), ("rank", INT),
    ],
    "driver_standings": [
        ("driverStandingsId", INT), ("raceId", INT), ("driverId", INT),
        ("points", FLT), ("position", INT), ("positionText", STR), ("wins", INT),
    ],
    "constructor_standings": [
        ("constructorStandingsId", INT), ("raceId", INT), ("constructorId", INT),
        ("points", FLT), ("position", INT), ("positionText", STR), ("wins", INT),
    ],
    "constructor_results": [
        ("constructorResultsId", INT), ("raceId", INT), ("constructorId", INT),
        ("points", FLT), ("status", STR),
    ],
    "lap_times": [
        ("raceId", INT), ("driverId", INT), ("lap", INT), ("position", INT),
        ("time", STR), ("milliseconds", INT),
    ],
    "pit_stops": [
        ("raceId", INT), ("driverId", INT), ("stop", INT), ("lap", INT),
        ("time", STR), ("duration", STR), ("milliseconds", INT),
    ],
}

# CSV filename == table name + ".csv" for every one of these (already verified
# against the user's archive folder listing).
LOAD_ORDER = [
    "seasons", "circuits", "constructors", "drivers", "races", "status",
    "results", "qualifying", "sprint_results", "driver_standings",
    "constructor_standings", "constructor_results", "pit_stops", "lap_times",
]

# Explicitly protected — survived the expiry, never recreate or overwrite.
DO_NOT_TOUCH = {"season_descriptions", "driver_descriptions", "circuit_turns"}

# Created in main(), not at import time — so importing this module doesn't
# demand credentials before the script actually runs.
client = None


def read_and_cast(table, csv_dir):
    """Read one CSV and coerce it to the table's schema. Returns a DataFrame,
    or None if the file is missing or mis-shaped. No BigQuery dependency, so
    this half is unit-testable on its own."""
    path = os.path.join(csv_dir, f"{table}.csv")
    if not os.path.exists(path):
        log.error(f"  MISSING {path} — skipping {table}")
        return None

    schema = SCHEMAS[table]
    cols = [c for c, _ in schema]

    # keep_default_na=False + explicit na_values=['\\N'] so ONLY the Ergast
    # marker becomes NaN. Without this, pandas would also treat an empty
    # string or the literal "NA" as null, which for text columns like
    # positionText or a genuinely-empty url would silently change data.
    df = pd.read_csv(path, na_values=["\\N"], keep_default_na=False)

    missing = [c for c in cols if c not in df.columns]
    if missing:
        log.error(f"  {table}: CSV missing columns {missing} — skipping")
        return None
    df = df[cols]

    for col, bq_type in schema:
        if bq_type == STR:
            # pandas nullable "string" dtype does the right thing on both ends:
            # a value CSV-read as a number (fastestLapSpeed 218.3, all-numeric
            # time/q1/duration) becomes a real string, and a missing value
            # stays <NA> — which BigQuery writes as NULL. Plain .astype(object)
            # left numbers as floats (crash: "Expected bytes, got a float"),
            # and a map(str) approach turned missing values into the literal
            # "nan". This avoids both.
            df[col] = df[col].astype("string")
        else:
            target = bq_type_to_pandas(bq_type)
            try:
                df[col] = df[col].astype(target)
            except (ValueError, TypeError) as e:
                log.warning(f"  {table}.{col}: cast to {target} soft-failed ({e}); leaving as-is")
    return df


def bq_type_to_pandas(bq_type):
    # Nullable integer needs pandas' Int64 (capital I) so \N-turned-NaN
    # doesn't force the whole column to float and write "44.0" into an INT
    # column. STRING stays object; FLOAT64 is plain float (NaN is fine).
    if bq_type == INT:
        return "Int64"
    if bq_type == FLT:
        return "float64"
    return "object"


def load_csv(table, csv_dir):
    if table in DO_NOT_TOUCH:
        log.info(f"  SKIP {table}: protected surviving table")
        return

    df = read_and_cast(table, csv_dir)
    if df is None:
        return

    schema = SCHEMAS[table]
    bq_schema = [bigquery.SchemaField(c, t) for c, t in schema]
    table_id = f"{PROJECT_ID}.{DATASET}.{table}"
    job = client.load_table_from_dataframe(
        df, table_id,
        job_config=bigquery.LoadJobConfig(
            schema=bq_schema,
            # Full replace: recreating these from scratch. WRITE_TRUNCATE also
            # makes the load idempotent — safe to re-run if it dies partway.
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        ),
    )
    job.result()
    log.info(f"  OK {table}: {len(df)} rows loaded")


def main():
    if len(sys.argv) < 2:
        log.error('Usage: python initial_load.py "<path to CSV folder>"')
        sys.exit(1)
    csv_dir = sys.argv[1]
    if not os.path.isdir(csv_dir):
        log.error(f"Not a directory: {csv_dir}")
        sys.exit(1)

    global client
    client = bigquery.Client(project=PROJECT_ID)

    log.info(f"=== F1 Initial Historical Load ===")
    log.info(f"Project: {PROJECT_ID}.{DATASET}")
    log.info(f"CSV dir: {csv_dir}")
    log.info(f"Loading {len(LOAD_ORDER)} tables (3 protected tables skipped)")

    for table in LOAD_ORDER:
        load_csv(table, csv_dir)

    log.info("=== DONE ===")
    log.info("Next: run update_season.py to layer the current season on top.")


if __name__ == "__main__":
    main()
