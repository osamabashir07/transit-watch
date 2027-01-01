"""Download the two datasets, clean them and write one DuckDB file.

    python -m transit_watch.data

The new database is built next to the old one and swapped in at the end,
so a run that fails half way never leaves a broken database behind.
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import date
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

import duckdb

from transit_watch.analysis import KOMUTER, NOT_STATIONS, add_scores
from transit_watch.config import DATA_DIR, TRANSIT_DB

SOURCE = "https://storage.data.gov.my/transportation"
FIRST_KOMUTER_YEAR = 2025

# The column names of the daily file, with the names data.gov.my shows for them.
LINES = {
    "bus_rkl": "Rapid Bus (KL)",
    "bus_rkn": "Rapid Bus (Kuantan)",
    "bus_rpn": "Rapid Bus (Penang)",
    "rail_lrt_ampang": "LRT Ampang Line",
    "rail_lrt_kj": "LRT Kelana Jaya Line",
    "rail_lrt_shah_alam": "LRT Shah Alam Line",
    "rail_monorail": "Monorail Line",
    "rail_mrt_kajang": "MRT Kajang Line",
    "rail_mrt_pjy": "MRT Putrajaya Line",
    "rail_ets": "KTMB ETS",
    "rail_intercity": "KTM Intercity",
    "rail_komuter": KOMUTER,
    "rail_komuter_utara": "KTM Komuter Utara",
    "rail_tebrau": "KTM Shuttle Tebrau",
}

# The old name stops on 4 March 2026 and the new one starts on 5 March.
RENAMED = {"Segambut 2": "Segambut Utara"}

# A station name is short and plain. Anything else is dropped, so a name leaves little room
# for text that tries to give the agent orders.
STATION_NAME = r"[A-Za-z0-9][A-Za-z0-9 .()'/-]{1,29}"
# Far above every real number. A higher one is a mistake in the file.
MOST_TRIPS_IN_ONE_HOUR = 20_000
MOST_TRIPS_ON_ONE_DAY = 2_000_000


# ---------------------------------------------------------------- download


def download(url: str, target: Path) -> str:
    """Fetch a file only if it changed since the last time. Returns what happened."""
    tag_file = target.with_suffix(".etag")
    part = target.with_suffix(".part")
    request = Request(url, headers={"User-Agent": "transit-watch"})
    if target.exists() and tag_file.exists():
        request.add_header("If-None-Match", tag_file.read_text())
    try:
        with urlopen(request, timeout=60) as response, part.open("wb") as out:
            shutil.copyfileobj(response, out)
            tag, size = response.headers.get("ETag", ""), response.headers.get("Content-Length")
        if size and part.stat().st_size != int(size):
            raise ConnectionError(f"Only a part of {url} arrived. Please try again.")
    except (OSError, HTTPException) as error:  # an error code, no answer, or a broken connection
        code = getattr(error, "code", None)
        if code == 304:
            return "not changed"
        if code == 404:
            return "not published yet"
        if target.exists():
            return "source not reachable, using the last copy"
        raise
    part.replace(target)
    tag_file.write_text(tag)
    return "downloaded"


def download_all(folder: Path, this_year: int) -> dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    results = {"lines": download(f"{SOURCE}/ridership_headline.parquet", folder / "lines.parquet")}
    for year in range(FIRST_KOMUTER_YEAR, this_year + 1):
        name = f"komuter_{year}"
        results[name] = download(f"{SOURCE}/ktmb/{name}.parquet", folder / f"{name}.parquet")
    return results


# ---------------------------------------------------------------- clean


def clean_komuter(con: duckdb.DuckDBPyConnection, files: list[Path]) -> dict:
    """Hourly trips between two stations -> table `komuter`. Returns a report of what was wrong."""
    con.execute("CREATE OR REPLACE TEMP TABLE renamed (old VARCHAR, new VARCHAR)")
    con.executemany("INSERT INTO renamed VALUES (?, ?)", list(RENAMED.items()))
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE raw_komuter AS
        WITH typed AS (
            SELECT try_cast(date AS DATE) AS date,
                   try_cast(left(time::VARCHAR, 2) AS INTEGER) AS hour,
                   nullif(trim(regexp_replace(origin, '\\s+', ' ', 'g')), '') AS origin,
                   nullif(trim(regexp_replace(destination, '\\s+', ' ', 'g')), '') AS destination,
                   try_cast(ridership AS BIGINT) AS trips
            FROM read_parquet($files, union_by_name = true)
        )
        SELECT date, hour, trips,
               coalesce(o.new, origin) AS origin,
               coalesce(d.new, destination) AS destination,
               CASE
                   WHEN date IS NULL OR hour IS NULL OR trips IS NULL
                        OR origin IS NULL OR destination IS NULL THEN 'missing value'
                   WHEN hour NOT BETWEEN 0 AND 23 OR trips NOT BETWEEN 0 AND $most THEN 'impossible number'
                   WHEN NOT regexp_full_match(origin, $name)
                        OR NOT regexp_full_match(destination, $name) THEN 'strange station name'
                   ELSE 'ok'
               END AS verdict
        FROM typed
        LEFT JOIN renamed o ON o.old = origin
        LEFT JOIN renamed d ON d.old = destination
        """,
        {"files": [str(f) for f in files], "name": STATION_NAME, "most": MOST_TRIPS_IN_ONE_HOUR},
    )
    # The newest day may still be filling up. Half a day would look like a big drop, so it has to wait.
    con.execute(
        """
        UPDATE raw_komuter SET verdict = 'day not finished' WHERE verdict = 'ok' AND date = (
            SELECT date FROM raw_komuter WHERE verdict = 'ok' GROUP BY date
            HAVING max(hour) < 23 AND date = (SELECT max(date) FROM raw_komuter WHERE verdict = 'ok'))
        """
    )
    # One row per hour and pair of stations. If two rows disagree, the higher one wins:
    # a file that was cut off can only show too few trips, never too many.
    con.execute(
        """
        CREATE OR REPLACE TABLE komuter AS
        SELECT date, hour, origin, destination, max(trips)::INTEGER AS trips,
               count(*) AS copies, count(DISTINCT trips) AS versions
        FROM raw_komuter WHERE verdict = 'ok'
        GROUP BY date, hour, origin, destination
        ORDER BY date, origin
        """
    )
    read, dropped = con.execute("SELECT count(*), count(*) FILTER (verdict <> 'ok') FROM raw_komuter").fetchone()
    reasons = con.execute(
        "SELECT verdict, count(*) FROM raw_komuter WHERE verdict <> 'ok' GROUP BY 1 ORDER BY 1"
    ).fetchall()
    kept, repeated, conflicting = con.execute(
        "SELECT count(*), coalesce(sum(copies - versions), 0), coalesce(sum(versions - 1), 0) FROM komuter"
    ).fetchone()
    con.execute("ALTER TABLE komuter DROP COLUMN copies")
    con.execute("ALTER TABLE komuter DROP COLUMN versions")
    return {
        "rows_read": read,
        "rows_kept": kept,
        "rows_dropped": dropped,
        "dropped_because": dict(reasons),
        "repeated_rows": int(repeated),
        "conflicting_rows": int(conflicting),
        "missing_days": missing_days(con, "SELECT date FROM komuter"),
    }


def clean_lines(con: duckdb.DuckDBPyConnection, file: Path) -> dict:
    """One column per line -> table `line_daily` with one row per line and day."""
    con.execute("CREATE OR REPLACE TEMP TABLE line_names (code VARCHAR, name VARCHAR)")
    con.executemany("INSERT INTO line_names VALUES (?, ?)", list(LINES.items()))
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE raw_lines AS
        WITH typed AS (
            SELECT try_cast(date AS DATE) AS date, coalesce(name, code) AS line, try_cast(trips AS BIGINT) AS trips
            FROM (FROM read_parquet($file) UNPIVOT INCLUDE NULLS (trips FOR code IN (COLUMNS(* EXCLUDE date))))
            LEFT JOIN line_names USING (code)
        )
        SELECT *, CASE WHEN date IS NULL THEN 'missing date'
                       WHEN trips IS NULL THEN 'blank'
                       WHEN trips NOT BETWEEN 0 AND $most THEN 'impossible number'
                       ELSE 'ok' END AS verdict
        FROM typed
        """,
        {"file": str(file), "most": MOST_TRIPS_ON_ONE_DAY},
    )
    # A line starts on its first day with passengers. The zeros before that are a line that is not open yet.
    # A blank stays out of the table: "not reported" is not the same as "nobody travelled".
    # If a day is there twice with different numbers, the higher one wins, as in the hourly file.
    con.execute(
        """
        CREATE OR REPLACE TABLE line_daily AS
        WITH good AS (SELECT date, line, trips FROM raw_lines WHERE verdict = 'ok'),
             opened AS (SELECT line, min(date) AS first_day FROM good WHERE trips > 0 GROUP BY line)
        SELECT date, line, max(trips)::INTEGER AS trips
        FROM good JOIN opened USING (line) WHERE date >= first_day
        GROUP BY date, line
        """
    )
    reasons = con.execute(
        "SELECT verdict, count(*) FROM raw_lines WHERE verdict NOT IN ('ok', 'blank') GROUP BY 1 ORDER BY 1"
    ).fetchall()
    repeated, conflicting = con.execute(
        """
        SELECT coalesce(sum(copies - versions), 0), coalesce(sum(versions - 1), 0)
        FROM (SELECT count(*) AS copies, count(DISTINCT trips) AS versions
              FROM raw_lines WHERE verdict = 'ok' GROUP BY date, line)
        """
    ).fetchone()
    blanks = con.execute(
        """
        WITH first_report AS (SELECT line, min(date) AS first_day FROM raw_lines WHERE trips IS NOT NULL GROUP BY line)
        SELECT line, count(*), min(date)::VARCHAR, max(date)::VARCHAR
        FROM (SELECT line, date FROM raw_lines GROUP BY line, date HAVING count(trips) = 0)
        JOIN first_report USING (line) WHERE date > first_day GROUP BY line ORDER BY line
        """
    ).fetchall()
    return {
        "values_read": con.execute("SELECT count(*) FROM raw_lines").fetchone()[0],
        "values_kept": con.execute("SELECT count(*) FROM line_daily").fetchone()[0],
        "values_dropped": sum(count for _, count in reasons),
        "dropped_because": dict(reasons),
        "repeated_values": int(repeated),
        "conflicting_values": int(conflicting),
        "blank_days": [{"line": n, "days": c, "from": a, "to": b} for n, c, a, b in blanks],
        "missing_days": missing_days(con, "SELECT date FROM raw_lines"),
    }


def missing_days(con: duckdb.DuckDBPyConnection, dates: str) -> list[str]:
    """Days between the first and the last date that have no row at all."""
    rows = con.execute(
        f"""
        WITH have AS (SELECT DISTINCT date FROM ({dates}) WHERE date IS NOT NULL)
        SELECT day::DATE::VARCHAR
        FROM generate_series((SELECT min(date) FROM have), (SELECT max(date) FROM have), INTERVAL 1 DAY) AS t(day)
        WHERE day::DATE NOT IN (SELECT date FROM have) ORDER BY 1
        """
    ).fetchall()
    return [day for (day,) in rows]


def compare_sources(con: duckdb.DuckDBPyConnection) -> dict:
    """Both datasets contain the Komuter total. They come from the same tickets, so they must agree."""
    same, different = con.execute(
        """
        WITH hourly AS (SELECT date, sum(trips) AS trips FROM komuter GROUP BY date)
        SELECT count(*) FILTER (h.trips = l.trips), count(*) FILTER (h.trips <> l.trips)
        FROM hourly h JOIN line_daily l ON l.date = h.date AND l.line = $komuter
        """,
        {"komuter": KOMUTER},
    ).fetchone()
    return {"days_compared": same + different, "days_equal": same, "days_different": different}


def fill_in_recent_komuter(con: duckdb.DuckDBPyConnection) -> None:
    """The daily file is a month behind, the hourly file one day. Add the newer Komuter days."""
    con.execute(
        """
        INSERT INTO line_daily
        SELECT date, $komuter, sum(trips)::INTEGER FROM komuter
        WHERE date > coalesce((SELECT max(date) FROM line_daily WHERE line = $komuter), DATE '1900-01-01')
        GROUP BY date
        """,
        {"komuter": KOMUTER},
    )


def add_stations(con: duckdb.DuckDBPyConnection) -> None:
    """Trips that start at each station, per day. No row on a day with data means nobody travelled: 0."""
    con.execute(
        f"""
        CREATE OR REPLACE TABLE station_daily AS
        WITH days AS (SELECT DISTINCT date FROM komuter),
             stations AS (SELECT origin AS station, min(date) AS first_day FROM komuter
                          WHERE origin NOT IN {NOT_STATIONS} GROUP BY origin),
             trips AS (SELECT date, origin AS station, sum(trips) AS trips FROM komuter GROUP BY date, origin)
        SELECT days.date, stations.station, coalesce(trips.trips, 0)::INTEGER AS trips
        FROM stations JOIN days ON days.date >= stations.first_day
        LEFT JOIN trips ON trips.date = days.date AND trips.station = stations.station
        """
    )


# ---------------------------------------------------------------- run


def build(folder: Path, database: Path) -> dict:
    """Clean the downloaded files and write the database. Returns the report that is also stored inside it."""
    komuter_files = sorted(folder.glob("komuter_*.parquet"))
    new = database.with_suffix(".new")
    new.unlink(missing_ok=True)
    with duckdb.connect(str(new)) as con:
        report = {"komuter": clean_komuter(con, komuter_files), "lines": clean_lines(con, folder / "lines.parquet")}
        report["same_total_in_both"] = compare_sources(con)
        fill_in_recent_komuter(con)
        add_stations(con)
        add_scores(con)
        con.execute("CREATE TABLE report AS SELECT $1::VARCHAR AS content", [json.dumps(report)])
    new.replace(database)
    return report


def main() -> int:
    for name, result in download_all(DATA_DIR / "raw", date.today().year).items():
        print(f"{name:<14}{result}")
    report = build(DATA_DIR / "raw", TRANSIT_DB)
    print(json.dumps(report, indent=2))
    if report["same_total_in_both"]["days_different"]:
        print("WARNING: the two sources disagree about the Komuter total on some days.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
