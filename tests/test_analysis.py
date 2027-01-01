"""Finding unusual days and joining them into incidents."""

from datetime import date

import duckdb
import pytest
from conftest import KOMUTER as CITY
from conftest import write_files

from transit_watch import data
from transit_watch.analysis import explain, find_incidents, holidays_between, period_in_words, with_place

END = date(2026, 4, 26)


def by_id(incidents):
    return {incident.incident_id: incident for incident in incidents}


def test_a_long_drop_is_one_incident(con):
    found = by_id(find_incidents(con, date(2026, 4, 20), END))
    drop = found["ktm-komuter-down-2026-04-13"]
    assert (drop.first_day, drop.last_day, drop.unusual_days) == (date(2026, 4, 13), END, 14)
    assert drop.change_percent == -30
    assert drop.ongoing
    assert "30% below usual on 14 days" in drop.summary


def test_the_id_stays_the_same_while_an_incident_grows(con):
    early = find_incidents(con, date(2026, 4, 9), date(2026, 4, 15), "line")
    late = find_incidents(con, date(2026, 4, 20), END, "line")
    early, late = by_id(early)["ktm-komuter-down-2026-04-13"], by_id(late)["ktm-komuter-down-2026-04-13"]
    assert (early.unusual_days, late.unusual_days) == (3, 14)


def test_nothing_after_the_end_date_is_used(con):
    found = find_incidents(con, date(2026, 1, 5), date(2026, 4, 12))
    assert all(incident.last_day <= date(2026, 4, 12) for incident in found)
    assert "ktm-komuter-down-2026-04-13" not in by_id(found)


def test_a_station_is_reported_only_when_it_differs_from_its_line(con):
    stations = by_id(find_incidents(con, date(2026, 1, 5), END, "station"))
    # In April all stations dropped together with the line, so only Charlie's days in March are left.
    assert list(stations) == ["charlie-up-2026-03-10"]
    charlie = stations["charlie-up-2026-03-10"]
    assert (charlie.unusual_days, charlie.change_percent, charlie.ongoing) == (3, 100, False)


def test_a_line_that_reports_zero_every_day(con):
    kuantan = by_id(find_incidents(con, date(2026, 4, 20), END))["rapid-bus-kuantan-down-2026-04-01"]
    assert (kuantan.unusual_days, kuantan.actual_trips_per_day, kuantan.change_percent) == (20, 0, -100)
    assert "reported 0 trips on 20 days from 1 to 20 April 2026" in kuantan.summary
    assert "does not say if the service stopped" in kuantan.summary


def test_the_summary_names_public_holidays_of_short_incidents_only(con):
    drop, kuantan = (i.summary for i in find_incidents(con, date(2026, 4, 20), END))
    assert "Public holidays" not in drop + kuantan
    [charlie] = find_incidents(con, date(2026, 3, 7), date(2026, 3, 12), "station")
    assert charlie.summary.endswith("on the same days. Not over yet: the newest data is from 12 March 2026.")


def test_quiet_weeks_give_no_incidents(con):
    assert find_incidents(con, date(2026, 3, 16), date(2026, 3, 31)) == []


def test_explain_shows_where_it_happened(con):
    charlie = find_incidents(con, date(2026, 3, 10), date(2026, 3, 12), "station")[0]
    behind = explain(con, charlie)
    assert behind["destinations"][0]["name"] == "Alpha"
    assert behind["hours"][0]["name"] == "07:00"
    assert behind["hours"][0]["actual_per_day"] > 1.9 * behind["hours"][0]["usual_per_day"]
    drop = by_id(find_incidents(con, date(2026, 4, 20), END))["ktm-komuter-down-2026-04-13"]
    assert explain(con, drop)["stations"][0]["name"] == "Alpha"


def test_a_strange_week_before_does_not_change_what_is_usual(tmp_path):
    """Real case: after the crowds of Thaipusam, Batu Caves was shown with fewer trips on a day when it had more."""
    festival = (
        f"SELECT * REPLACE (if(origin = 'Charlie' AND date = '2026-04-06', 9000, ridership) AS ridership) FROM ({CITY})"
    )
    data.build(write_files(tmp_path / "raw", komuter=festival), tmp_path / "db.duckdb")
    with duckdb.connect(str(tmp_path / "db.duckdb")) as con:
        drop = by_id(find_incidents(con, date(2026, 4, 20), END))["ktm-komuter-down-2026-04-13"]
        [charlie] = [place for place in explain(con, drop)["stations"] if place["name"] == "Charlie"]
    assert (charlie["usual_per_day"], charlie["actual_per_day"]) == (343, 240)


def test_places_need_8_weeks_to_compare_with(con):
    [monday] = [i for i in find_incidents(con, date(2026, 4, 20), END) if i.name == "KTM Komuter"]
    first_week = monday.model_copy(update={"first_day": date(2026, 1, 5), "last_day": date(2026, 1, 9)})
    assert explain(con, first_week)["stations"] == []
    assert with_place(con, first_week).summary == monday.summary


def test_lost_stations_and_fines_are_not_places(tmp_path):
    lost = f"{CITY} UNION ALL SELECT TIMESTAMP '2026-04-22', '08:00', 'Unknown', 'Penalty', 5000"
    data.build(write_files(tmp_path / "raw", komuter=lost), tmp_path / "db.duckdb")
    with duckdb.connect(str(tmp_path / "db.duckdb")) as con:
        line = con.execute("SELECT trips FROM line_daily WHERE line = 'KTM Komuter' AND date = '2026-04-22'").fetchone()
        places = con.execute("SELECT sum(trips) FROM station_daily WHERE date = '2026-04-22'").fetchone()
        assert line[0] - places[0] == 5000  # counted for the line, but not for a station
        drop = by_id(find_incidents(con, date(2026, 4, 20), END))["ktm-komuter-down-2026-04-13"]
        assert {place["name"] for place in explain(con, drop)["stations"]} == {"Alpha", "Bravo", "Charlie"}


def test_the_summary_can_say_where_it_happened(con):
    found = by_id(find_incidents(con, date(2026, 3, 10), END))
    charlie, drop, kuantan = (
        with_place(con, found[i])
        for i in ("charlie-up-2026-03-10", "ktm-komuter-down-2026-04-13", "rapid-bus-kuantan-down-2026-04-01")
    )
    assert charlie.summary.endswith("The biggest change was in trips to Alpha, and at 07:00, 08:00 and 23:00.")
    assert "The biggest change was at Alpha, Bravo and Charlie, and at 07:00, 08:00 and 23:00." in drop.summary
    assert "biggest change" not in kuantan.summary  # there are no station numbers for the buses


@pytest.mark.parametrize(
    ("first", "last", "words"),
    [
        (date(2026, 12, 1), date(2026, 12, 30), "from 1 to 30 December 2026"),
        (date(2026, 12, 25), date(2026, 12, 25), "on 25 December 2026"),
        (date(2026, 1, 15), date(2026, 2, 9), "from 15 January to 9 February 2026"),
        (date(2025, 12, 15), date(2026, 11, 30), "from 15 December 2025 to 30 November 2026"),
    ],
)
def test_periods_in_words(first, last, words):
    assert period_in_words(first, last) == words


def test_public_holidays():
    assert holidays_between(date(2026, 12, 24), date(2026, 12, 26)) == ["Christmas Day (25 December)"]
    assert holidays_between(date(2026, 11, 8), date(2026, 11, 8)) == ["Deepavali (8 November)"]
    assert "Birthday of The Sultan of Selangor" in holidays_between(date(2026, 12, 11), date(2026, 12, 11))[0]
