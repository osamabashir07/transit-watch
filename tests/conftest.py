"""A small made-up city, so every test knows exactly what should be found.

Three stations, 16 weeks, 5 January to 26 April 2026. Weekends are half as busy. Planted on purpose:

- the whole Komuter line drops by 30 % from Monday 13 April until the end
- Charlie doubles from 10 to 12 March, too little to move the whole line
- the Kuantan buses report 0 from 1 April
- the Shah Alam line has blanks, then zeros while it is not open yet, then passengers from 16 February
"""

from pathlib import Path

import duckdb
import pytest

from transit_watch import data, server
from transit_watch.memory import MemoryStore

KOMUTER = """
    SELECT day::TIMESTAMP AS date, printf('%02d:00', hour) AS time, origin, destination,
           round(size * share * if(isodow(day) >= 6, 0.5, 1) * (1 + 0.002 * sin(epoch(day) / 86400))
                 * CASE WHEN day >= DATE '2026-04-13' THEN 0.7
                        WHEN origin = 'Charlie' AND day BETWEEN DATE '2026-03-10' AND DATE '2026-03-12' THEN 2
                        ELSE 1 END)::INTEGER AS ridership
    FROM generate_series(DATE '2026-01-05', DATE '2026-04-26', INTERVAL 1 DAY) AS days(day),
         (VALUES ('Alpha', 'Bravo', 3000), ('Bravo', 'Alpha', 1500), ('Charlie', 'Alpha', 400))
             AS stations(origin, destination, size),
         (VALUES (7, 0.5), (8, 0.3), (23, 0.2)) AS hours(hour, share)
"""

# Like the real file, this one ends earlier than the hourly one.
LINES = f"""
    SELECT date::DATE AS date,
           sum(ridership)::DOUBLE AS rail_komuter,
           if(date >= DATE '2026-04-01', 0, 1000 + 10 * (dayofyear(date) % 3))::DOUBLE AS bus_rkn,
           CASE WHEN date < DATE '2026-02-02' THEN NULL
                WHEN date < DATE '2026-02-16' THEN 0 ELSE 5000 END::DOUBLE AS rail_lrt_shah_alam
    FROM ({KOMUTER}) WHERE date <= DATE '2026-04-20' GROUP BY date
"""


def write_files(folder: Path, komuter: str = KOMUTER, lines: str = LINES) -> Path:
    """Save the made-up city in the same two kinds of files that data.gov.my publishes."""
    folder.mkdir(parents=True, exist_ok=True)
    duckdb.execute(f"COPY ({komuter}) TO '{(folder / 'komuter_2026.parquet').as_posix()}'")
    duckdb.execute(f"COPY ({lines}) TO '{(folder / 'lines.parquet').as_posix()}'")
    return folder


@pytest.fixture(scope="session")
def database(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("city")
    data.build(write_files(folder / "raw"), folder / "transit.duckdb")
    return folder / "transit.duckdb"


@pytest.fixture
def con(database):
    with duckdb.connect(str(database), read_only=True) as connection:
        yield connection


@pytest.fixture
def store(tmp_path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.db")


@pytest.fixture
def city(database, tmp_path, monkeypatch):
    """The MCP server, looking at the made-up city and an empty memory. AS_OF_DATE is not set."""
    monkeypatch.setattr(server, "TRANSIT_DB", database)
    monkeypatch.setattr(server, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.delenv("AS_OF_DATE", raising=False)
    return server.server
