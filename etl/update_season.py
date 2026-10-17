"""
F1 Encyclopedia — Weekly Season Update
Fetches current season data from Jolpica API and updates BigQuery.
Runs via GitHub Actions every Sunday evening after races.
"""
import os
import time
import json
import logging
from datetime import datetime

import requests
import pandas as pd
from google.cloud import bigquery

# ============ Config ============
PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "f1-encyclopedia-498914")
DATASET = "f1"
BASE_URL = "https://api.jolpi.ca/ergast/f1"
CURRENT_YEAR = datetime.now().year
REQUEST_DELAY = 4.0  # seconds between API calls
# ================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s")
log = logging.getLogger(__name__)

# Authenticate: either from GOOGLE_APPLICATION_CREDENTIALS env var
# or from service account JSON passed as GCP_SA_KEY secret
def get_bq_client():
    sa_key = os.environ.get("GCP_SA_KEY")
    if sa_key:
        # GitHub Actions: credentials from secret
        key_path = "/tmp/sa_key.json"
        with open(key_path, "w") as f:
            f.write(sa_key)
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = key_path
    return bigquery.Client(project=PROJECT_ID)


client = get_bq_client()


# ============ API Fetcher ============
def fetch(endpoint):
    """Fetch all pages from Jolpica API endpoint."""
    offset = 0
    while True:
        url = f"{BASE_URL}/{endpoint}.json?limit=100&offset={offset}"
        for attempt in range(10):
            try:
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                break
            except requests.RequestException as e:
                if attempt == 9:
                    log.error(f"Skip after 10 retries: {url}")
                    return
                wait = 15 * (attempt + 1)
                log.warning(f"Retry {attempt+1} in {wait}s: {e}")
                time.sleep(wait)
        data = r.json()["MRData"]
        total = int(data.get("total", 0))
        yield data
        offset += 100
        if offset >= total:
            break
        time.sleep(REQUEST_DELAY)


# ============ ID Mappings ============
def build_mappings():
    """Build lookup dicts from BigQuery reference tables."""
    log.info("Building ID mappings from BigQuery...")

    drivers = {}  # driverRef -> driverId (numeric)
    for row in client.query(f"SELECT driverId, driverRef FROM `{PROJECT_ID}.{DATASET}.drivers`").result():
        drivers[row.driverRef] = row.driverId

    constructors = {}  # constructorRef -> constructorId (numeric)
    for row in client.query(f"SELECT constructorId, constructorRef FROM `{PROJECT_ID}.{DATASET}.constructors`").result():
        constructors[row.constructorRef] = row.constructorId

    races = {}  # (year, round) -> raceId (numeric)
    race_ids_current = set()
    for row in client.query(f"SELECT raceId, year, round FROM `{PROJECT_ID}.{DATASET}.races`").result():
        races[(row.year, row.round)] = row.raceId
        if row.year == CURRENT_YEAR:
            race_ids_current.add(row.raceId)

    statuses = {}  # status string -> statusId (numeric)
    for row in client.query(f"SELECT statusId, status FROM `{PROJECT_ID}.{DATASET}.status`").result():
        statuses[row.status] = row.statusId

    log.info(f"  Drivers: {len(drivers)}, Constructors: {len(constructors)}, "
             f"Races: {len(races)}, Current season raceIds: {len(race_ids_current)}")

    return drivers, constructors, races, race_ids_current, statuses


def ensure_driver(driver_data, drivers_map):
    """Add new driver to BQ if not in mapping."""
    ref = driver_data["driverId"]
    if ref in drivers_map:
        return drivers_map[ref]

    # Get next available ID
    result = list(client.query(f"SELECT MAX(driverId) AS max_id FROM `{PROJECT_ID}.{DATASET}.drivers`").result())
    new_id = (result[0].max_id or 0) + 1

    row = {
        "driverId": new_id,
        "driverRef": ref,
        "number": int(driver_data.get("permanentNumber")) if driver_data.get("permanentNumber", "").isdigit() else None,
        "code": driver_data.get("code"),
        "forename": driver_data.get("givenName"),
        "surname": driver_data.get("familyName"),
        "dob": driver_data.get("dateOfBirth"),
        "nationality": driver_data.get("nationality"),
        "url": driver_data.get("url"),
    }
    df = pd.DataFrame([row])
    client.load_table_from_dataframe(
        df, f"{PROJECT_ID}.{DATASET}.drivers",
        job_config=bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_APPEND)
    ).result()
    drivers_map[ref] = new_id
    log.info(f"  New driver: {driver_data.get('givenName')} {driver_data.get('familyName')} -> ID {new_id}")
    return new_id


def ensure_constructor(cons_data, constructors_map):
    """Add new constructor to BQ if not in mapping."""
    ref = cons_data["constructorId"]
    if ref in constructors_map:
        return constructors_map[ref]

    result = list(client.query(f"SELECT MAX(constructorId) AS max_id FROM `{PROJECT_ID}.{DATASET}.constructors`").result())
    new_id = (result[0].max_id or 0) + 1

    row = {
        "constructorId": new_id,
        "constructorRef": ref,
        "name": cons_data.get("name"),
        "nationality": cons_data.get("nationality"),
        "url": cons_data.get("url"),
    }
    df = pd.DataFrame([row])
    client.load_table_from_dataframe(
        df, f"{PROJECT_ID}.{DATASET}.constructors",
        job_config=bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_APPEND)
    ).result()
    constructors_map[ref] = new_id
    log.info(f"  New constructor: {cons_data.get('name')} -> ID {new_id}")
    return new_id


def ensure_status(status_text, statuses_map):
    """Resolve a Jolpica status string to a statusId, adding it to the status
    dictionary table if it's new.

    This exists because Jolpica's status vocabulary drifted from the original
    Ergast dump the status table was seeded with: e.g. every car a lap or more
    down is now a single "Lapped" instead of the old per-lap "+1 Lap" / "+2
    Laps" rows, and non-starters come back as "Did not start" rather than
    "Withdrew". Those strings simply weren't in the table, and the previous
    code did `statuses_map.get(status_text)` — which silently returns None on a
    miss, writing a NULL statusId. An INNER JOIN to status then dropped those
    result rows entirely, so whole finishing positions vanished from the app
    with no error anywhere. Auto-adding (like ensure_driver/ensure_constructor
    already do for new drivers/teams) means a never-before-seen status becomes
    a real row instead of a silent NULL, and it's logged so it's visible.
    """
    if not status_text:
        # Genuinely absent status in the feed — leave NULL rather than invent a
        # bogus dictionary entry. Logged so it doesn't pass unnoticed.
        log.warning("  Result has empty status text -> statusId left NULL")
        return None

    if status_text in statuses_map:
        return statuses_map[status_text]

    result = list(client.query(
        f"SELECT MAX(statusId) AS max_id FROM `{PROJECT_ID}.{DATASET}.status`"
    ).result())
    new_id = (result[0].max_id or 0) + 1

    row = {"statusId": new_id, "status": status_text}
    df = pd.DataFrame([row])
    client.load_table_from_dataframe(
        df, f"{PROJECT_ID}.{DATASET}.status",
        job_config=bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_APPEND)
    ).result()
    statuses_map[status_text] = new_id
    log.info(f"  New status: {status_text!r} -> ID {new_id}")
    return new_id


def ensure_circuit(circuit_data, circuits_map):
    """Add a circuit to BQ if it's not in the circuits table yet (same
    pattern as ensure_driver/ensure_constructor)."""
    ref = circuit_data["circuitId"]
    if ref in circuits_map:
        return circuits_map[ref]

    result = list(client.query(f"SELECT MAX(circuitId) AS max_id FROM `{PROJECT_ID}.{DATASET}.circuits`").result())
    new_id = (result[0].max_id or 0) + 1
    loc = circuit_data.get("Location", {})
    row = {
        "circuitId": new_id,
        "circuitRef": ref,
        "name": circuit_data.get("circuitName"),
        "location": loc.get("locality"),
        "country": loc.get("country"),
        "lat": float(loc["lat"]) if loc.get("lat") else None,
        "lng": float(loc["long"]) if loc.get("long") else None,
        "alt": None,
        "url": circuit_data.get("url"),
    }
    df = pd.DataFrame([row])
    for col in ("lat", "lng", "alt"):
        df[col] = df[col].astype("float64")
    client.load_table_from_dataframe(
        df, f"{PROJECT_ID}.{DATASET}.circuits",
        job_config=bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_APPEND)
    ).result()
    circuits_map[ref] = new_id
    log.info(f"  New circuit: {circuit_data.get('circuitName')} -> ID {new_id}")
    return new_id


# ============ Race Calendar Sync ============
def _clean_none(value):
    """BigQuery <NA>/NaN -> None, so rows copied from the races table are plain."""
    try:
        return None if pd.isna(value) else value
    except (TypeError, ValueError):
        return value


def _session(race, key):
    """(date, time) of a weekend session from a Jolpica schedule entry."""
    sess = race.get(key) or {}
    t = sess.get("time")
    if t and t.endswith("Z"):
        t = t[:-1]  # races table stores times without the trailing Z
    return sess.get("date"), t


def plan_calendar(schedule, existing, circuit_id_for, next_id):
    """Reconcile the Jolpica schedule with the races already in BigQuery.

    Returns (rows, dropped, notes): the full list of current-season races to
    write, existing races that are no longer on the calendar, and a
    human-readable list of what changed.

    Why this exists: results are attached to races by (year, round). The races
    table is a static snapshot (it came from the Kaggle dump), so when the real
    calendar changes mid-season, every round after the change is off by one and
    results land on the wrong Grand Prix. That happened when the Bahrain GP was
    moved to Sepang (Oct 4) as a new round 16, between Azerbaijan and
    Singapore: Jolpica's round 16 results were stored on the table's round 16,
    which was Singapore.

    Existing races are matched by race date first (stable, unique), then by
    circuit for a race that was merely moved. A matched race keeps its raceId,
    name, url etc. and only gets its round number corrected; only genuinely new
    races take their details from Jolpica. That keeps existing display names
    and ids untouched.
    """
    by_date = {str(r["date"]): r for r in existing}
    used = set()
    rows, notes = [], []

    for race in sorted(schedule, key=lambda r: int(r["round"])):
        circuit_id = circuit_id_for(race["Circuit"])
        rnd = int(race["round"])

        old = by_date.get(race["date"])
        if old is not None and int(old["raceId"]) in used:
            old = None
        if old is None:
            for cand in existing:
                if int(cand["raceId"]) not in used and int(cand["circuitId"]) == circuit_id:
                    old = cand
                    break

        if old is None:
            race_id = next_id
            next_id += 1
            fp1 = _session(race, "FirstPractice")
            fp2 = _session(race, "SecondPractice")
            fp3 = _session(race, "ThirdPractice")
            quali = _session(race, "Qualifying")
            sprint = _session(race, "Sprint")
            race_time = race.get("time")
            if race_time and race_time.endswith("Z"):
                race_time = race_time[:-1]
            rows.append({
                "raceId": race_id, "year": CURRENT_YEAR, "round": rnd,
                "circuitId": circuit_id, "name": race["raceName"],
                "date": race["date"], "time": race_time, "url": race.get("url"),
                "fp1_date": fp1[0], "fp1_time": fp1[1],
                "fp2_date": fp2[0], "fp2_time": fp2[1],
                "fp3_date": fp3[0], "fp3_time": fp3[1],
                "quali_date": quali[0], "quali_time": quali[1],
                "sprint_date": sprint[0], "sprint_time": sprint[1],
            })
            notes.append(f"added: round {rnd} {race['raceName']} ({race['date']}) -> raceId {race_id}")
        else:
            race_id = int(old["raceId"])
            row = {k: _clean_none(v) for k, v in old.items()}
            if int(old["round"]) != rnd:
                notes.append(f"round {int(old['round'])} -> {rnd}: {old['name']}")
                row["round"] = rnd
            if str(old["date"]) != race["date"]:
                notes.append(f"date {old['date']} -> {race['date']}: {old['name']}")
                row["date"] = race["date"]
            rows.append(row)
        used.add(race_id)

    dropped = [r for r in existing if int(r["raceId"]) not in used]
    return rows, dropped, notes


def sync_race_calendar():
    """Make the races table match Jolpica's current-season calendar BEFORE any
    results are attached to it. Fails loudly (raises) if the schedule can't be
    fetched — carrying on with a stale calendar is exactly what silently put
    results on the wrong race."""
    log.info("Syncing race calendar with Jolpica...")
    schedule = []
    for page in fetch(f"{CURRENT_YEAR}"):
        schedule.extend(page["RaceTable"]["Races"])
    if not schedule:
        raise RuntimeError("Could not fetch the season schedule from Jolpica; refusing to continue with a possibly stale races table.")

    existing = client.query(
        f"SELECT * FROM `{PROJECT_ID}.{DATASET}.races` WHERE year = {CURRENT_YEAR}"
    ).to_dataframe().to_dict("records")
    existing_ids = {int(r["raceId"]) for r in existing}

    circuits_map = {
        row.circuitRef: row.circuitId
        for row in client.query(f"SELECT circuitId, circuitRef FROM `{PROJECT_ID}.{DATASET}.circuits`").result()
    }
    next_id = list(client.query(
        f"SELECT MAX(raceId) AS max_id FROM `{PROJECT_ID}.{DATASET}.races`"
    ).result())[0].max_id + 1

    rows, dropped, notes = plan_calendar(
        schedule, existing, lambda c: ensure_circuit(c, circuits_map), next_id
    )

    if not notes and not dropped:
        log.info(f"  Calendar already in sync ({len(rows)} races)")
        return

    for n in notes:
        log.info(f"  {n}")
    for r in dropped:
        log.warning(f"  no longer on the calendar, removing: round {r['round']} {r['name']} (raceId {r['raceId']})")
    merge_and_write("races", rows, existing_ids)


# ============ Fetch Current Season ============
def fetch_results(drivers_map, constructors_map, races_map, statuses_map):
    """Fetch race results for current season."""
    rows = []
    result_id_start = list(client.query(
        f"SELECT COALESCE(MAX(resultId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.results`"
    ).result())[0].max_id + 1

    for page in fetch(f"{CURRENT_YEAR}/results"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            race_id = races_map.get((CURRENT_YEAR, rnd))
            if not race_id:
                continue
            for res in race.get("Results", []):
                drv = res["Driver"]
                cons = res["Constructor"]
                driver_id = ensure_driver(drv, drivers_map)
                constructor_id = ensure_constructor(cons, constructors_map)
                time_obj = res.get("Time", {})
                fl = res.get("FastestLap", {})
                status_text = res.get("status", "")
                status_id = ensure_status(status_text, statuses_map)

                rows.append({
                    "resultId": result_id_start,
                    "raceId": race_id,
                    "driverId": driver_id,
                    "constructorId": constructor_id,
                    "number": int(res.get("number")) if res.get("number", "").isdigit() else None,
                    "grid": int(res.get("grid")) if res.get("grid", "").isdigit() else None,
                    "position": int(res["position"]) if res.get("position", "").isdigit() else None,
                    "positionText": res.get("positionText"),
                    "positionOrder": int(res.get("position", 0)) if res.get("position", "").isdigit() else 99,
                    "points": float(res.get("points", 0)),
                    "laps": int(res.get("laps", 0)),
                    "time": time_obj.get("time"),
                    "milliseconds": int(time_obj["millis"]) if time_obj.get("millis") else None,
                    "fastestLap": int(fl.get("lap")) if fl.get("lap", "").isdigit() else None,
                    "rank": int(fl.get("rank")) if fl.get("rank", "").isdigit() else None,
                    "fastestLapTime": fl.get("Time", {}).get("time"),
                    "fastestLapSpeed": fl.get("AverageSpeed", {}).get("speed"),
                    "statusId": status_id,
                })
                result_id_start += 1
    return rows


def fetch_qualifying(drivers_map, constructors_map, races_map):
    """Fetch qualifying for current season."""
    rows = []
    qual_id_start = list(client.query(
        f"SELECT COALESCE(MAX(qualifyId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.qualifying`"
    ).result())[0].max_id + 1

    for page in fetch(f"{CURRENT_YEAR}/qualifying"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            race_id = races_map.get((CURRENT_YEAR, rnd))
            if not race_id:
                continue
            for q in race.get("QualifyingResults", []):
                driver_id = ensure_driver(q["Driver"], drivers_map)
                constructor_id = ensure_constructor(q["Constructor"], constructors_map)
                rows.append({
                    "qualifyId": qual_id_start,
                    "raceId": race_id,
                    "driverId": driver_id,
                    "constructorId": constructor_id,
                    "number": int(q.get("number")) if q.get("number", "").isdigit() else None,
                    "position": int(q.get("position")) if q.get("position", "").isdigit() else None,
                    "q1": q.get("Q1") if q.get("Q1") != "" else None,
                    "q2": q.get("Q2") if q.get("Q2") != "" else None,
                    "q3": q.get("Q3") if q.get("Q3") != "" else None,
                })
                qual_id_start += 1
    return rows


def fetch_sprint(drivers_map, constructors_map, races_map, statuses_map):
    """Fetch sprint results for current season."""
    rows = []
    result_id_start = list(client.query(
        f"SELECT COALESCE(MAX(resultId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.sprint_results`"
    ).result())[0].max_id + 1

    try:
        for page in fetch(f"{CURRENT_YEAR}/sprint"):
            for race in page["RaceTable"]["Races"]:
                rnd = int(race["round"])
                race_id = races_map.get((CURRENT_YEAR, rnd))
                if not race_id:
                    continue
                for s in race.get("SprintResults", []):
                    driver_id = ensure_driver(s["Driver"], drivers_map)
                    constructor_id = ensure_constructor(s["Constructor"], constructors_map)
                    time_obj = s.get("Time", {})
                    fl = s.get("FastestLap", {})
                    status_text = s.get("status", "")
                    status_id = ensure_status(status_text, statuses_map)
                    rows.append({
                        "resultId": result_id_start,
                        "raceId": race_id,
                        "driverId": driver_id,
                        "constructorId": constructor_id,
                        "number": int(s.get("number")) if s.get("number", "").isdigit() else None,
                        "grid": int(s.get("grid")) if s.get("grid", "").isdigit() else None,
                        "position": int(s["position"]) if s.get("position", "").isdigit() else None,
                        "positionText": s.get("positionText"),
                        "positionOrder": int(s.get("position", 0)) if s.get("position", "").isdigit() else 99,
                        "points": float(s.get("points", 0)),
                        "laps": int(s.get("laps", 0)),
                        "time": time_obj.get("time"),
                        "milliseconds": int(time_obj["millis"]) if time_obj.get("millis") else None,
                        "fastestLap": int(fl.get("lap")) if fl.get("lap", "").isdigit() else None,
                        "fastestLapTime": fl.get("Time", {}).get("time"),
                        "statusId": status_id,
                        "rank": int(fl.get("rank")) if fl.get("rank", "").isdigit() else None,
                    })
                    result_id_start += 1
    except Exception as e:
        log.warning(f"Sprint fetch error (may not exist yet): {e}")
    return rows


def fetch_driver_standings(drivers_map, races_map):
    """Fetch driver standings for current season (final standings only)."""
    rows = []
    ds_id_start = list(client.query(
        f"SELECT COALESCE(MAX(driverStandingsId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.driver_standings`"
    ).result())[0].max_id + 1

    # Get total rounds with results
    total_rounds = 0
    for page in fetch(f"{CURRENT_YEAR}/results"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            if rnd > total_rounds:
                total_rounds = rnd

    for rnd in range(1, total_rounds + 1):
        race_id = races_map.get((CURRENT_YEAR, rnd))
        if not race_id:
            continue
        for page in fetch(f"{CURRENT_YEAR}/{rnd}/driverstandings"):
            lists = page["StandingsTable"]["StandingsLists"]
            if not lists:
                continue
            for s in lists[0]["DriverStandings"]:
                driver_id = ensure_driver(s["Driver"], drivers_map)
                pos = s.get("position", "")
                rows.append({
                    "driverStandingsId": ds_id_start,
                    "raceId": race_id,
                    "driverId": driver_id,
                    "points": float(s.get("points", 0)),
                    "position": int(pos) if pos.isdigit() else None,
                    "positionText": s.get("positionText", pos),
                    "wins": int(s.get("wins", 0)),
                })
                ds_id_start += 1
    return rows


def fetch_constructor_standings(constructors_map, races_map):
    """Fetch constructor standings for current season."""
    rows = []
    cs_id_start = list(client.query(
        f"SELECT COALESCE(MAX(constructorStandingsId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.constructor_standings`"
    ).result())[0].max_id + 1

    total_rounds = 0
    for page in fetch(f"{CURRENT_YEAR}/results"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            if rnd > total_rounds:
                total_rounds = rnd

    for rnd in range(1, total_rounds + 1):
        race_id = races_map.get((CURRENT_YEAR, rnd))
        if not race_id:
            continue
        for page in fetch(f"{CURRENT_YEAR}/{rnd}/constructorstandings"):
            lists = page["StandingsTable"]["StandingsLists"]
            if not lists:
                continue
            for s in lists[0]["ConstructorStandings"]:
                constructor_id = ensure_constructor(s["Constructor"], constructors_map)
                pos = s.get("position", "")
                rows.append({
                    "constructorStandingsId": cs_id_start,
                    "raceId": race_id,
                    "constructorId": constructor_id,
                    "points": float(s.get("points", 0)),
                    "position": int(pos) if pos.isdigit() else None,
                    "positionText": s.get("positionText", pos),
                    "wins": int(s.get("wins", 0)),
                })
                cs_id_start += 1
    return rows


def fetch_pitstops(drivers_map, races_map):
    """Fetch pit stops for current season."""
    rows = []
    total_rounds = 0
    for page in fetch(f"{CURRENT_YEAR}/results"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            if rnd > total_rounds:
                total_rounds = rnd

    for rnd in range(1, total_rounds + 1):
        race_id = races_map.get((CURRENT_YEAR, rnd))
        if not race_id:
            continue
        try:
            for page in fetch(f"{CURRENT_YEAR}/{rnd}/pitstops"):
                for race in page["RaceTable"]["Races"]:
                    for p in race.get("PitStops", []):
                        ref = p["driverId"]
                        driver_id = drivers_map.get(ref)
                        if not driver_id:
                            continue
                        rows.append({
                            "raceId": race_id,
                            "driverId": driver_id,
                            "stop": int(p.get("stop", 0)),
                            "lap": int(p.get("lap", 0)),
                            "time": p.get("time"),
                            "duration": p.get("duration"),
                            "milliseconds": int(float(p["duration"]) * 1000) if p.get("duration") and p["duration"].replace(".", "").isdigit() else None,
                        })
        except Exception as e:
            log.warning(f"Pitstop error round {rnd}: {e}")
    return rows


def fetch_constructor_results(constructors_map, races_map):
    """Build constructor results from race results."""
    rows = []
    cr_id_start = list(client.query(
        f"SELECT COALESCE(MAX(constructorResultsId), 0) AS max_id FROM `{PROJECT_ID}.{DATASET}.constructor_results`"
    ).result())[0].max_id + 1

    for page in fetch(f"{CURRENT_YEAR}/results"):
        for race in page["RaceTable"]["Races"]:
            rnd = int(race["round"])
            race_id = races_map.get((CURRENT_YEAR, rnd))
            if not race_id:
                continue
            # Aggregate points per constructor per race
            cons_points = {}
            for res in race.get("Results", []):
                cons_ref = res["Constructor"]["constructorId"]
                cons_id = constructors_map.get(cons_ref)
                if not cons_id:
                    continue
                pts = float(res.get("points", 0))
                if cons_id not in cons_points:
                    cons_points[cons_id] = 0
                cons_points[cons_id] += pts

            for cons_id, pts in cons_points.items():
                rows.append({
                    "constructorResultsId": cr_id_start,
                    "raceId": race_id,
                    "constructorId": cons_id,
                    "points": pts,
                    "status": None,
                })
                cr_id_start += 1
    return rows


# ============ Write to BigQuery ============
def merge_and_write(table, new_rows, race_ids_current):
    """Replace current season data in table, keep historical."""
    if not new_rows:
        log.info(f"  Skip {table}: no new data")
        return

    # Get historical data (everything except current season)
    race_ids_str = ",".join(str(r) for r in race_ids_current)
    query = f"SELECT * FROM `{PROJECT_ID}.{DATASET}.{table}` WHERE raceId NOT IN ({race_ids_str})"
    historical_df = client.query(query).to_dataframe()

    # Combine
    new_df = pd.DataFrame(new_rows)
    # Align types
    for col in new_df.columns:
        if col in historical_df.columns:
            try:
                new_df[col] = new_df[col].astype(historical_df[col].dtype)
            except (ValueError, TypeError):
                pass
    full_df = pd.concat([historical_df, new_df], ignore_index=True)

    # Write back with TRUNCATE
    table_id = f"{PROJECT_ID}.{DATASET}.{table}"
    client.load_table_from_dataframe(
        full_df, table_id,
        job_config=bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
    ).result()
    log.info(f"  -> {table}: {len(historical_df)} historical + {len(new_rows)} new = {len(full_df)} total")


# ============ Main ============
def main():
    log.info(f"=== F1 Weekly Update: {CURRENT_YEAR} season ===")

    # Must run first: every later step attaches data to races by (year, round).
    sync_race_calendar()

    drivers_map, constructors_map, races_map, race_ids_current, statuses_map = build_mappings()

    if not race_ids_current:
        log.info("No races found for current season. Exiting.")
        return

    log.info("Fetching results...")
    results = fetch_results(drivers_map, constructors_map, races_map, statuses_map)
    merge_and_write("results", results, race_ids_current)

    log.info("Fetching qualifying...")
    qualifying = fetch_qualifying(drivers_map, constructors_map, races_map)
    merge_and_write("qualifying", qualifying, race_ids_current)

    log.info("Fetching sprint results...")
    sprint = fetch_sprint(drivers_map, constructors_map, races_map, statuses_map)
    merge_and_write("sprint_results", sprint, race_ids_current)

    log.info("Fetching constructor results...")
    cons_results = fetch_constructor_results(constructors_map, races_map)
    merge_and_write("constructor_results", cons_results, race_ids_current)

    log.info("Fetching driver standings...")
    d_standings = fetch_driver_standings(drivers_map, races_map)
    merge_and_write("driver_standings", d_standings, race_ids_current)

    log.info("Fetching constructor standings...")
    c_standings = fetch_constructor_standings(constructors_map, races_map)
    merge_and_write("constructor_standings", c_standings, race_ids_current)

    log.info("Fetching pit stops...")
    pitstops = fetch_pitstops(drivers_map, races_map)
    merge_and_write("pit_stops", pitstops, race_ids_current)

    log.info(f"=== DONE ===")


if __name__ == "__main__":
    main()
