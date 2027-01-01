"""Find unusual days and join them into incidents. All numbers the agent uses come from here.

The idea in three steps:

1. "Usual" for a day is the median of the same weekday in the 8 weeks before it.
   A median does not care about one strange week, such as a public holiday.
   Days with 0 trips are left out, so a closed line is not seen as usual after a while.
2. A day is unusual when it is far from usual compared with how much that weekday
   normally moves (a robust z-score, based on the median absolute deviation).
3. Unusual days in a row become one incident, so a two-week drop is one thing to
   report and not fourteen.

Stations are compared with the whole Komuter line as well. When the line halves on
a holiday, only the stations that behave differently from the line are reported.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cache
from typing import Literal

import duckdb
import holidays
from pydantic import BaseModel, Field

# The only line with numbers for stations and hours.
KOMUTER = "KTM Komuter"
# "Unknown" means the ticket system lost the station. "Penalty" is a fine, not a place.
# Both stay in the line total, because the official totals count them too.
NOT_STATIONS = ("Unknown", "Penalty")

Scope = Literal["line", "station"]
Direction = Literal["up", "down"]

MAX_GAP_DAYS = 3  # a weekend may sit between two unusual working days
LONGEST_WITH_HOLIDAYS = 31  # days; for a longer incident the list of public holidays says nothing
# The holidays package uses American names. These are the ones people in Malaysia know.
LOCAL_NAMES = {
    "Diwali": "Deepavali",
    "Eid al-Fitr": "Hari Raya Aidilfitri",
    "Eid al-Adha": "Hari Raya Haji",
    "Vesak Day": "Wesak Day",
    "Labor Day": "Labour Day",
}


@dataclass(frozen=True)
class Rule:
    """When a day counts. A `strong` day starts an incident, a weaker one only continues it."""

    strong_score: float
    min_change: float
    min_trips: int


RULES: dict[Scope, Rule] = {
    "line": Rule(strong_score=3.5, min_change=0.15, min_trips=300),
    "station": Rule(strong_score=4.0, min_change=0.30, min_trips=200),
}


class Incident(BaseModel):
    """One unusual period on one line or station."""

    incident_id: str = Field(description="Use this id with explain_incident and save_incident")
    scope: Scope
    name: str
    direction: Direction
    first_day: date
    last_day: date
    unusual_days: int
    usual_trips_per_day: int
    actual_trips_per_day: int
    change_percent: int
    ongoing: bool = Field(description="True if it was not over yet in the newest data")
    summary: str = Field(description="All of the above in words, ready to quote")


# ---------------------------------------------------------------- scores (run once, after cleaning)

_SCORES = """
CREATE OR REPLACE TABLE {table} AS
WITH baseline AS (
    SELECT date, {column} AS name, trips,
           median(trips) FILTER (trips > 0) OVER same_weekday AS usual,
           mad(trips) FILTER (trips > 0) OVER same_weekday AS spread,
           count(*) FILTER (trips > 0) OVER same_weekday AS weeks
    FROM {source}
    WINDOW same_weekday AS (
        PARTITION BY {column}, dayofweek(date) ORDER BY date
        RANGE BETWEEN INTERVAL 56 DAYS PRECEDING AND INTERVAL 7 DAYS PRECEDING)
),
carried AS (
    -- During a long closure there is nothing recent to compare with. Then the last known usual counts.
    SELECT date, name, trips,
           last_value(if(weeks >= 6, usual, NULL) IGNORE NULLS) OVER until_now AS usual,
           last_value(if(weeks >= 6, spread, NULL) IGNORE NULLS) OVER until_now AS spread
    FROM baseline
    WINDOW until_now AS (PARTITION BY name, dayofweek(date) ORDER BY date ROWS UNBOUNDED PRECEDING)
)
SELECT date, name, trips, usual, spread,
       trips / nullif(usual, 0) - 1 AS change,
       0.6745 * (trips - usual) / greatest(spread, 0.04 * usual, 1) AS score
FROM carried WHERE usual >= {smallest}
"""


def add_scores(con: duckdb.DuckDBPyConnection) -> None:
    """Score every day. Each day only looks back, so replaying an old date never sees the future."""
    con.execute(_SCORES.format(table="line_scores", column="line", source="line_daily", smallest=500))
    con.execute(_SCORES.format(table="station_usual", column="station", source="station_daily", smallest=150))
    # A station's own change, and how far it is from what the whole line did that day.
    con.execute(
        """
        CREATE OR REPLACE TABLE station_scores AS
        SELECT s.date, s.name, s.trips, s.usual, s.spread, s.change, l.change AS line_change,
               s.trips / nullif(s.usual * (1 + l.change), 0) - 1 AS change_against_line,
               0.6745 * (s.trips - s.usual * (1 + l.change)) / greatest(s.spread, 0.08 * s.usual, 1) AS score
        FROM station_usual s JOIN line_scores l ON l.date = s.date AND l.name = $komuter
        """,
        {"komuter": KOMUTER},
    )


# ---------------------------------------------------------------- incidents


@dataclass
class _Day:
    date: date
    name: str
    trips: int
    usual: float
    strong: bool


def find_incidents(
    con: duckdb.DuckDBPyConnection, start: date, end: date, scope: Scope | None = None
) -> list[Incident]:
    """Incidents with unusual days since `start`, biggest first. `end` is the last day that may be used."""
    found: list[Incident] = []
    for one in (scope,) if scope else ("line", "station"):
        newest = newest_days(con, one, end)
        unusual = _unusual_days(con, one, end)
        last_unusual = {day.name: day.date for day in sorted(unusual, key=lambda d: d.date)}
        for days in _runs(unusual):
            name, last = days[0].name, days[-1].date
            if last < start:
                continue
            # Over when it turned the other way, or when normal days have passed since.
            ongoing = last == last_unusual[name] and (newest[name] - last).days < MAX_GAP_DAYS
            found.append(_describe(con, one, days, newest[name], ongoing))
    return sorted(
        found, key=lambda i: abs(i.actual_trips_per_day - i.usual_trips_per_day) * i.unusual_days, reverse=True
    )


def newest_days(con: duckdb.DuckDBPyConnection, scope: Scope, end: date) -> dict[str, date]:
    """The newest day with data for each line or station. The lines do not all end on the same day."""
    return dict(
        con.execute(f"SELECT {scope}, max(date) FROM {scope}_daily WHERE date <= ? GROUP BY 1", [end]).fetchall()
    )


def _unusual_days(con: duckdb.DuckDBPyConnection, scope: Scope, end: date) -> list[_Day]:
    rule = RULES[scope]
    against_line = "AND change_against_line * sign(change) >= $change" if scope == "station" else ""
    rows = con.execute(
        f"""
        SELECT date, name, trips, usual, abs(score) >= $score AS strong FROM {scope}_scores
        WHERE date <= $end AND abs(change) >= $change AND abs(trips - usual) >= $trips {against_line}
        ORDER BY name, change > 0, date
        """,
        {"end": end, "score": rule.strong_score, "change": rule.min_change, "trips": rule.min_trips},
    ).fetchall()
    return [_Day(*row) for row in rows]


def _runs(days: Iterable[_Day]) -> list[list[_Day]]:
    """Join days of the same line or station and the same direction when at most MAX_GAP_DAYS apart.

    A closure (0 trips) stays separate from days that were only quiet.
    """
    runs: list[list[_Day]] = []
    for day in days:
        last = runs[-1][-1] if runs else None
        if (
            last
            and last.name == day.name
            and (last.trips > last.usual) == (day.trips > day.usual)
            and (last.trips == 0) == (day.trips == 0)
            and 0 < (day.date - last.date).days <= MAX_GAP_DAYS
        ):
            runs[-1].append(day)
        else:
            runs.append([day])
    return [run for run in runs if any(day.strong for day in run)]


def _describe(con: duckdb.DuckDBPyConnection, scope: Scope, days: list[_Day], newest: date, ongoing: bool) -> Incident:
    first, last, name = days[0].date, days[-1].date, days[0].name
    usual = sum(d.usual for d in days) / len(days)
    actual = sum(d.trips for d in days) / len(days)
    change = round(100 * (actual / usual - 1))
    direction: Direction = "up" if change > 0 else "down"
    period = f"on {len(days)} days {period_in_words(first, last)}" if len(days) > 1 else period_in_words(first, last)
    if actual == 0:
        summary = (
            f"{name} reported 0 trips {period}. Before that it had about {round(usual):,} trips a day. "
            "The data does not say if the service stopped or only the reporting."
        )
    else:
        summary = (
            f"{name} was {abs(change)}% {'above' if change > 0 else 'below'} usual {period}: "
            f"about {round(actual):,} trips a day instead of {round(usual):,}."
        )
    if scope == "station":
        line = con.execute(
            "SELECT round(100 * avg(line_change)) FROM station_scores WHERE name = ? AND list_contains(?, date)",
            [name, [d.date for d in days]],
        ).fetchone()[0]
        summary += f" The whole Komuter line was at {line:+.0f}% on the same days."
    if (last - first).days < LONGEST_WITH_HOLIDAYS and (days_off := holidays_between(first, last)):
        summary += f" Public holidays in this period: {', '.join(days_off)}."
    summary += f" Not over yet: the newest data is from {in_words(newest)}." if ongoing else " It is over."
    return Incident(
        incident_id=_make_id(name, direction, first),
        scope=scope,
        name=name,
        direction=direction,
        first_day=first,
        last_day=last,
        unusual_days=len(days),
        usual_trips_per_day=round(usual),
        actual_trips_per_day=round(actual),
        change_percent=change,
        ongoing=ongoing,
        summary=summary,
    )


def in_words(day: date) -> str:
    """A date the way people write it and ask for it, for example "3 December 2026"."""
    return f"{day.day} {day:%B %Y}"


def period_in_words(first: date, last: date) -> str:
    """For example "from 1 to 30 December 2026". What both days have in common is said once."""
    if first == last:
        return f"on {in_words(first)}"
    start = in_words(first)
    if first.year == last.year:
        start = str(first.day) if first.month == last.month else f"{first.day} {first:%B}"
    return f"from {start} to {in_words(last)}"


def _make_id(name: str, direction: Direction, first: date) -> str:
    """A readable id that is the same every time, for example batu-caves-up-2026-11-08."""
    return f"{re.sub('[^a-z0-9]+', '-', name.lower()).strip('-')}-{direction}-{first}"


@cache
def _calendar(year: int) -> dict[date, str]:
    both = {}
    for state in ("SGR", "KUL"):
        both.update(holidays.country_holidays("MY", subdiv=state, years=year, language="en_US"))
    for american, local in LOCAL_NAMES.items():
        both = {day: name.replace(american, local) for day, name in both.items()}
    return both


def holidays_between(first: date, last: date) -> list[str]:
    """Public holidays in Kuala Lumpur or Selangor, for example ["Christmas Day (25 December)"]."""
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [f"{_calendar(day.year)[day]} ({day.day} {day:%B})" for day in days if day in _calendar(day.year)]


# ---------------------------------------------------------------- what is behind an incident


def explain(con: duckdb.DuckDBPyConnection, incident: Incident) -> dict[str, list[dict]]:
    """Which stations, hours and destinations moved most, and what the other lines did on the same days."""
    result = {"other_lines": _other_lines(con, incident)}
    if incident.name == KOMUTER:
        result["stations"] = _compare(con, incident, "origin", None)
        result["hours"] = _compare(con, incident, "hour", None)
    elif incident.scope == "station":
        result["destinations"] = _compare(con, incident, "destination", incident.name)
        result["hours"] = _compare(con, incident, "hour", incident.name)
    return result


def with_place(con: duckdb.DuckDBPyConnection, incident: Incident) -> Incident:
    """The same incident with one more sentence in the summary: where and when the change was biggest."""
    behind = explain(con, incident)
    places = [item["name"] for item in behind.get("stations", behind.get("destinations", []))[:3]]
    hours = sorted(item["name"] for item in behind.get("hours", [])[:3])
    if not places:  # another line, or no 8 weeks before it to compare with
        return incident
    where = "at" if incident.name == KOMUTER else "in trips to"
    sentence = f"The biggest change was {where} {_and(places)}, and at {_and(hours)}."
    return incident.model_copy(update={"summary": f"{incident.summary} {sentence}"})


def _and(items: list[str]) -> str:
    return " and ".join([", ".join(items[:-1]), items[-1]]) if len(items) > 1 else "".join(items)


def _other_lines(con: duckdb.DuckDBPyConnection, incident: Incident) -> list[dict]:
    own_line = KOMUTER if incident.scope == "station" else incident.name
    rows = con.execute(
        """
        SELECT name, round(100 * (sum(trips) / sum(usual) - 1))::INTEGER FROM line_scores
        WHERE date BETWEEN ? AND ? AND name <> ? GROUP BY name ORDER BY abs(sum(trips) / sum(usual) - 1) DESC LIMIT 6
        """,
        [incident.first_day, incident.last_day, own_line],
    ).fetchall()
    return [{"name": name, "change_percent": change} for name, change in rows]


def _compare(con: duckdb.DuckDBPyConnection, incident: Incident, column: str, station: str | None) -> list[dict]:
    """What moved most. Usual is again the median of the same weekday, here in the 8 weeks before the incident.

    A day without a row counts as 0, because then nobody travelled there or at that hour.
    """
    rows = con.execute(
        f"""
        WITH days AS (SELECT DISTINCT date FROM komuter WHERE date BETWEEN $first - 56 AND $last),
             travelled AS (SELECT {column} AS what, date, sum(trips) AS trips FROM komuter
                           WHERE date BETWEEN $first - 56 AND $last AND ($station IS NULL OR origin = $station)
                             AND {column}::VARCHAR NOT IN {NOT_STATIONS}
                           GROUP BY ALL),
             every_day AS (SELECT what, date, dayofweek(date) AS weekday, coalesce(trips, 0) AS trips
                           FROM (SELECT DISTINCT what FROM travelled) CROSS JOIN days
                           LEFT JOIN travelled USING (what, date)),
             before AS (SELECT what, weekday, median(trips) AS normal FROM every_day WHERE date < $first GROUP BY ALL)
        SELECT what, avg(normal) AS usual, avg(trips) AS actual
        FROM every_day JOIN before USING (what, weekday) WHERE date >= $first
        GROUP BY what ORDER BY abs(actual - usual) DESC, what LIMIT 5
        """,
        {"first": incident.first_day, "last": incident.last_day, "station": station},
    ).fetchall()
    return [
        {"name": f"{what:02d}:00" if column == "hour" else what, "usual_per_day": round(u), "actual_per_day": round(a)}
        for what, u, a in rows
    ]
