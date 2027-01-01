"""Every tool and the resource, called the way Hermes calls them: through an MCP client."""

import json
import os
import sys

import pytest
from conftest import KOMUTER as CITY
from conftest import LINES, write_files
from mcp import StdioServerParameters
from mcp.client import Client
from starlette.testclient import TestClient

from transit_watch import data, server

DROP = "ktm-komuter-down-2026-04-13"
KUANTAN = "rapid-bus-kuantan-down-2026-04-01"
CHARLIE = "charlie-up-2026-03-10"
KNOWN, OVER = "Known already and still going on", "Known already and over now"

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def call(city):
    async def call(tool, **arguments):
        async with Client(city) as client:
            result = await client.call_tool(tool, arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return call


@pytest.fixture
def error(city):
    async def error(tool, **arguments):
        async with Client(city) as client:
            result = await client.call_tool(tool, arguments)
        assert result.is_error
        return result.content[0].text

    return error


# ---------------------------------------------------------------- what is offered


async def test_the_tools(city):
    async with Client(city) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    readers = {"find_incidents", "explain_incident", "get_ridership", "search_memory"}
    writers = {"save_incident", "save_fact"}
    assert set(tools) == readers | writers
    assert all(tool.description and tool.output_schema for tool in tools.values())
    assert {name for name, tool in tools.items() if tool.annotations.read_only_hint} == readers
    assert not any(tools[name].annotations.destructive_hint for name in writers)


async def test_the_schema_resource(city):
    async with Client(city) as client:
        [resource] = (await client.list_resources()).resources
        content = json.loads((await client.read_resource(resource.uri)).contents[0].text)
    assert str(resource.uri) == "transit://schema"
    assert {dataset["licence"] for dataset in content["datasets"]} == {"CC BY 4.0"}
    assert content["fields"]["trips"]
    assert content["stations"] == ["Alpha", "Bravo", "Charlie"]
    assert content["newest_data"]["Rapid Bus (Kuantan)"] == "2026-04-20"
    assert content["cleaning_report"]["same_total_in_both"]["days_different"] == 0


async def test_every_tool_also_answers_in_sentences(city):
    """This text is what the model reads. The other tests look at the same answers as data."""
    async with Client(city) as client:

        async def text(tool, **arguments):
            return (await client.call_tool(tool, arguments)).content[0].text

        found = await text("find_incidents")
        first, ids, report = found.split("\n", 2)
        assert (first, ids) == ("Today is 26 April 2026.", f"To save with save_incident: {KUANTAN}, {DROP}")
        title = "**Report for 26 April 2026 (last 7 days)**"
        in_short = "In short: Rapid Bus (Kuantan) reported 0 trips, KTM Komuter was 30% below usual."
        assert report.startswith(f"\n{title}\n\n{in_short}\n\n**New**\n- Rapid Bus (Kuantan) reported 0 trips on ")
        assert "\n- KTM Komuter was 30% below usual on " in report
        assert DROP not in report  # this part is copied into the report, so it has no ids
        quiet = await text("find_incidents", start_date="2026-03-20", end_date="2026-03-22")
        assert quiet.endswith("**Report from 20 to 22 March 2026**\n\nIn short: nothing was unusual.")
        assert "- From Alpha: 2,572 -> 1,800" in await text("explain_incident", incident_id=DROP)
        assert "no numbers for stations" in await text("explain_incident", incident_id=KUANTAN)
        week = await text("get_ridership", name="Alpha", start_date="2026-04-13", end_date="2026-04-14")
        assert "- Monday 13 April 2026: 2,098, usual 3,000 (-30%)" in week
        assert await text("search_memory", query="gate") == "Nothing is remembered about this."
        assert await text("save_incident", incident_id=DROP) == "created memory #1 about KTM Komuter"
        assert await text("save_fact", name="Alpha", fact='The "new" gate is open') == "created memory #2 about Alpha"
        assert "now:    Somebody said: \"The 'new' gate is open\"" in await text(
            "search_memory", query="gate", kind="fact"
        )
        assert f"#1 incident {DROP} about KTM Komuter, seen once" in await text("search_memory", query="Komuter")


async def test_the_agent_gets_only_the_text(database, tmp_path):
    """Hermes would give the model the text and the data. So docker-compose.yml turns the data off."""
    settings = {"ANSWER_WITH_DATA": "no", "DATA_DIR": str(database.parent), "MEMORY_DIR": str(tmp_path)}
    process = StdioServerParameters(
        command=sys.executable, args=["-m", "transit_watch.server", "--stdio"], env={**os.environ, **settings}
    )
    async with Client(process) as client:
        assert not any(tool.output_schema for tool in (await client.list_tools()).tools)
        found = await client.call_tool("find_incidents", {})
    assert found.structured_content is None
    assert "**Report for 26 April 2026" in found.content[0].text


# ---------------------------------------------------------------- find_incidents


async def test_find_incidents_looks_at_the_last_week_by_default(call):
    found = await call("find_incidents")
    assert (found["today"], found["period"]) == ("26 April 2026", "for 26 April 2026 (last 7 days)")
    assert [i["incident_id"] for i in found["incidents"]["New"]] == [KUANTAN, DROP]
    assert list(found["incidents"]) == ["New"]  # empty headings are left out

    await call("save_incident", incident_id=KUANTAN)  # the biggest one is known now, but "New" still comes first
    assert list((await call("find_incidents"))["incidents"]) == ["New", KNOWN]


async def test_find_incidents_knows_what_is_in_the_memory(call, monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-04-15")
    await call("save_incident", incident_id=DROP, note="Mostly Alpha.")
    [known] = (await call("find_incidents"))["incidents"][KNOWN]
    assert (known["needs_saving"], known["last_time"]) == (False, "Nothing new since the last report.")

    monkeypatch.setenv("AS_OF_DATE", "2026-04-26")
    [known] = (await call("find_incidents"))["incidents"][KNOWN]
    assert (known["incident_id"], known["needs_saving"]) == (DROP, True)
    assert "on 14 days from 13 to 26 April 2026" in known["summary"]
    assert known["last_time"] == (
        'Last time it was 30% below usual on 3 days from 13 to 15 April 2026. Note: "Mostly Alpha."'
    )


async def test_an_open_incident_is_checked_again_after_it_ended(call, monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-03-12")
    await call("save_incident", incident_id=CHARLIE, note="Mostly to Alpha.")
    monkeypatch.setenv("AS_OF_DATE", "2026-03-28")  # the last week does not contain 10 to 12 March any more
    [ended] = (await call("find_incidents"))["incidents"][OVER]
    assert (ended["incident_id"], ended["needs_saving"]) == (CHARLIE, True)
    await call("save_incident", incident_id=CHARLIE, note="Mostly to Alpha.")
    assert (await call("find_incidents"))["incidents"] == {}  # reported once, then closed


async def test_find_incidents_for_an_earlier_period(call):
    await call("save_incident", incident_id=DROP)  # open, but it has nothing to do with March
    march = await call("find_incidents", start_date="2026-03-01", end_date="2026-03-31")
    assert [i["incident_id"] for i in march["incidents"]["New"]] == [CHARLIE]
    [drop] = (await call("find_incidents", start_date="2026-04-14", end_date="2026-04-15"))["incidents"][KNOWN]
    assert "on 14 days from 13 to 26 April 2026" in drop["summary"]  # the whole incident, as it is known today


async def test_find_incidents_says_what_it_can_not_know(call):
    late = ["LRT Shah Alam Line, Rapid Bus (Kuantan): no numbers after 20 April 2026 yet."]
    assert (await call("find_incidents"))["no_data_yet"] == late
    assert (await call("find_incidents", start_date="2026-04-18", end_date="2026-04-21"))["no_data_yet"] == late
    assert (await call("find_incidents", start_date="2026-04-18", end_date="2026-04-20"))["no_data_yet"] == []
    assert (await call("find_incidents", scope="station"))["no_data_yet"] == []  # the question was not about lines


async def test_a_line_that_is_weeks_behind_is_still_in_the_report(call, tmp_path, monkeypatch):
    """The daily file comes out once a month. Its last 7 days are not the last 7 days of the hourly file."""
    lines = f"""
        SELECT * REPLACE (CASE WHEN date >= '2026-03-20' THEN 0
                               WHEN date IN ('2026-03-05', '2026-03-06') THEN 2000 ELSE bus_rkn END AS bus_rkn)
        FROM ({LINES}) WHERE date <= '2026-03-31'
    """
    data.build(write_files(tmp_path / "raw", CITY, lines), tmp_path / "transit.duckdb")
    monkeypatch.setattr(server, "TRANSIT_DB", tmp_path / "transit.duckdb")
    found = await call("find_incidents")
    assert [i["incident_id"] for i in found["incidents"]["New"]] == [DROP, "rapid-bus-kuantan-down-2026-03-20"]
    # Nobody has saved this one, but it is too old for the report. So the report says that it is there.
    assert found["older"] == "1 older incident from 5 to 6 March 2026, not saved yet. Ask about these days to see more."
    await call("save_incident", incident_id="rapid-bus-kuantan-up-2026-03-05")
    assert (await call("find_incidents"))["older"] is None


async def test_find_incidents_says_how_many_it_left_out(call, city, monkeypatch):
    everything = {"start_date": "2026-01-05", "end_date": "2026-04-26"}
    assert (await call("find_incidents", **everything))["not_shown"] == 0
    monkeypatch.setattr(server, "MOST_IN_ONE_ANSWER", 1)
    short = await call("find_incidents", **everything)
    [most_important] = short["incidents"]["New"]
    assert short["not_shown"] == 2
    async with Client(city) as client:
        text = (await client.call_tool("find_incidents", everything)).content[0].text
    assert "\n**Not in this report**\n- 2 more from the same days." in text
    await call("save_incident", incident_id=most_important["incident_id"])
    [next_one] = (await call("find_incidents", **everything))["incidents"]["New"]
    assert next_one["incident_id"] != most_important["incident_id"]  # there is only room for one, and it is a new one


async def test_wrong_dates(error):
    for tool, name in (("find_incidents", {}), ("get_ridership", {"name": "Alpha"})):
        assert "nothing from 2026-05-01 on yet" in await error(tool, **name, start_date="2026-05-01")
        swapped = {"start_date": "2026-04-20", "end_date": "2026-04-10"}
        assert "2026-04-20 is after end_date 2026-04-10" in await error(tool, **name, **swapped)
        assert "valid date" in await error(tool, **name, start_date="soon")


# ---------------------------------------------------------------- the other readers


async def test_explain_incident(call, error):
    behind = await call("explain_incident", incident_id=CHARLIE)
    assert behind["incident"]["change_percent"] == 100
    assert behind["destinations"][0]["name"] == "Alpha"
    assert behind["hours"][0]["name"] == "07:00"
    assert "Call find_incidents" in await error("explain_incident", incident_id="charlie-up-2020-01-01")


async def test_get_ridership(call, error):
    week = await call("get_ridership", name="komuter", start_date="2026-04-13", end_date="2026-04-14")
    assert week["name"] == "KTM Komuter"
    assert [day["weekday"] for day in week["days"]] == ["Monday", "Tuesday"]
    assert week["days"][0]["change_percent"] == -30
    assert "Did you mean: Charlie?" in await error("get_ridership", name="Charly")
    assert "at most 31 days" in await error("get_ridership", name="Alpha", start_date="2026-02-01")


async def test_a_day_without_a_number_is_not_a_quiet_day(call):
    opening = await call("get_ridership", name="LRT Shah Alam", start_date="2026-02-14", end_date="2026-02-16")
    assert [day["trips"] for day in opening["days"]] == [None, None, 5000]


async def test_search_memory_says_when_there_is_more(call):
    for fact in ("The lift is broken", "A car park opens in March", "Trains stop here at night"):
        await call("save_fact", name="Alpha", fact=fact)
    short = await call("search_memory", query="Alpha", limit=2)
    assert (len(short["memories"]), short["more"]) == (2, True)
    assert (await call("search_memory", query="Alpha", limit=3))["more"] is False


async def test_search_memory(call):
    assert (await call("search_memory", query="what happened to the trains"))["memories"] == []
    await call("save_incident", incident_id=DROP, note="Mostly Alpha.")
    [found] = (await call("search_memory", query="fewer passengers on the trains", name="komuter"))["memories"]
    assert (found["incident_id"], found["note"]) == (DROP, "Mostly Alpha.")


# ---------------------------------------------------------------- the writers


async def test_a_closed_incident_stays_the_same_later(call, monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-03-20")
    assert (await call("save_incident", incident_id=CHARLIE, note="To Alpha."))["action"] == "created"
    monkeypatch.setenv("AS_OF_DATE", "2026-04-26")
    assert (await call("save_incident", incident_id=CHARLIE, note="To Alpha."))["action"] == "unchanged"


async def test_save_incident(call, error, monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-04-15")
    first = await call("save_incident", incident_id=DROP, note="Mostly Alpha.")
    assert (first["action"], first["memory"]["data_until"]) == ("created", "2026-04-15")
    assert (await call("save_incident", incident_id=DROP, note=""))["action"] == "unchanged"
    monkeypatch.setenv("AS_OF_DATE", "2026-04-26")
    later = await call("save_incident", incident_id=DROP, note="Still mostly Alpha.")
    assert later["action"] == "updated"
    assert "on 3 days" in later["memory"]["earlier_versions"][0]["summary"]
    assert "no incident" in await error("save_incident", incident_id="made-up-down-2026-04-13", note="")
    assert "at most 400" in await error("save_incident", incident_id=DROP, note="x" * 401)


async def test_a_typing_mistake_in_the_id_is_fine_but_a_wrong_day_is_not(call, error):
    """The language model really does this: it writes tanjung-malim for tanjong-malim."""
    saved = await call("save_incident", incident_id=CHARLIE.replace("charlie", "charlje"))
    assert saved["memory"]["incident_id"] == CHARLIE
    assert "no incident" in await error("save_incident", incident_id=CHARLIE.replace("-10", "-11"))


async def test_the_name_of_another_station_is_not_a_typing_mistake(error, tmp_path, monkeypatch):
    """Kuang and Klang are both real. Something about one of them must never be saved for the other."""
    data.build(
        write_files(tmp_path / "raw", CITY.replace("Charlie", "Klang").replace("Bravo", "Kuang")),
        tmp_path / "transit.duckdb",
    )
    monkeypatch.setattr(server, "TRANSIT_DB", tmp_path / "transit.duckdb")
    assert "no incident" in await error("save_incident", incident_id="kuang-up-2026-03-10")


async def test_save_fact(call, error):
    saved = await call("save_fact", name="charlie", fact="The crowd plan is due on 8 January")
    assert (saved["action"], saved["memory"]["name"], saved["memory"]["name_kind"]) == ("created", "Charlie", "station")
    assert "replaces=1" in await error("save_fact", name="Charlie", fact="The crowd plan is due on 5 January")
    fixed = await call("save_fact", name="Charlie", fact="The crowd plan is due on 5 January", replaces=1)
    assert (fixed["action"], fixed["memory"]["memory_id"]) == ("updated", 1)
    assert "no fact with memory_id 99" in await error("save_fact", name="Charlie", fact="Something", replaces=99)
    assert "is empty" in await error("save_fact", name="Charlie", fact="         ")


# ---------------------------------------------------------------- replaying an earlier day, and HTTP


async def test_as_of_date_hides_what_was_published_later(call, error, monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-04-11")
    assert (await call("find_incidents", end_date="2026-12-31"))["today"] == "11 April 2026"
    assert (await call("get_ridership", name="Alpha", end_date="2026-04-20"))["days"][-1]["day"] == "2026-04-11"
    assert "no incident" in await error("explain_incident", incident_id=DROP)
    # The daily file for March came out on 12 April. Only KTM Komuter has newer numbers, from the hourly file.
    assert (await call("get_ridership", name="Kuantan"))["newest_data"] == "2026-02-28"
    monkeypatch.setenv("AS_OF_DATE", "2026-04-12")
    assert (await call("get_ridership", name="Kuantan"))["newest_data"] == "2026-03-31"
    assert (await call("get_ridership", name="KTM Komuter"))["newest_data"] == "2026-04-12"


def test_http_only_answers_to_known_host_names(city):
    app = city.streamable_http_app(transport_security=server.HOSTS)
    with TestClient(app, base_url="http://server:8000") as http:
        assert http.get("/health").text == "ok"
        assert http.post("/mcp", json={}, headers={"Host": "evil.example"}).status_code == 421
