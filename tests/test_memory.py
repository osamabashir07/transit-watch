"""The memory: restarts, duplicates, updates and search."""

import subprocess
import sys
from datetime import date

import pytest

from transit_watch import memory
from transit_watch.analysis import Incident
from transit_watch.memory import SimilarFact, join_rankings


def incident(name="KTM Komuter", first="2026-12-01", last="2026-12-03", direction="down", **changes) -> Incident:
    values = {
        "incident_id": f"{name.lower().replace(' ', '-')}-{direction}-{first}",
        "scope": "line",
        "name": name,
        "direction": direction,
        "first_day": date.fromisoformat(first),
        "last_day": date.fromisoformat(last),
        "unusual_days": 3,
        "usual_trips_per_day": 23000,
        "actual_trips_per_day": 18000,
        "change_percent": -22,
        "ongoing": True,
        "summary": f"{name} was 22% below usual from {first} to {last}.",
    }
    return Incident(**{**values, **changes})


# ---------------------------------------------------------------- restarts


def test_memory_survives_a_restart(tmp_path):
    """One process saves and ends. A second one finds it again."""
    path = tmp_path / "memory.db"
    save = "from transit_watch.memory import MemoryStore; from pathlib import Path; import sys;"
    save += (
        "MemoryStore(Path(sys.argv[1])).save_fact('Batu Caves', 'station', 'Thaipusam brings big crowds', '2026-12-03')"
    )
    find = "from transit_watch.memory import MemoryStore; from pathlib import Path; import sys;"
    find += "print(MemoryStore(Path(sys.argv[1])).search('festival visitors')[0].summary)"
    subprocess.run([sys.executable, "-c", save, str(path)], check=True)
    found = subprocess.run([sys.executable, "-c", find, str(path)], check=True, capture_output=True, text=True)
    assert found.stdout.strip() == "Thaipusam brings big crowds"


# ---------------------------------------------------------------- incidents


def test_the_same_incident_is_not_stored_twice(store):
    assert store.save_incident(incident(), "Mostly mornings.", "2026-12-03").action == "created"
    again = store.save_incident(incident(), "", "2026-12-03")
    assert (again.action, again.memory.times_seen, again.memory.earlier_versions) == ("unchanged", 2, [])
    assert store.counts() == {"incident": 1}


def test_an_incident_that_grew_is_updated_and_keeps_its_history(store):
    store.save_incident(incident(), "Mostly mornings.", "2026-12-03")
    later = store.save_incident(incident(last="2026-12-18"), "Now all day.", "2026-12-18")
    assert later.action == "updated"
    assert later.memory.summary.endswith("to 2026-12-18.")
    assert later.memory.note == "Now all day."
    assert [(v.data_until, v.note) for v in later.memory.earlier_versions] == [("2026-12-03", "Mostly mornings.")]
    assert store.counts() == {"incident": 1}


def test_a_long_history_is_shortened_for_the_agent(store):
    for day in range(3, 9):
        saved = store.save_incident(incident(last=f"2026-12-0{day}"), "", f"2026-12-0{day}")
    assert [v.data_until[-2:] for v in saved.memory.earlier_versions] == ["03", "06", "07"]


def test_a_corrected_first_day_is_still_the_same_incident(store):
    store.save_incident(incident(first="2026-12-01"), "", "2026-12-03")
    moved = store.save_incident(incident(first="2026-11-30", last="2026-12-04"), "", "2026-12-04")
    assert moved.action == "updated"
    assert moved.memory.incident_id == "ktm-komuter-down-2026-12-01"  # the id people already know


def test_an_incident_that_a_corrected_file_splits_in_two(store):
    store.save_incident(incident(first="2026-12-01", last="2026-12-10"), "", "2026-12-10")
    for part in (incident(first="2026-12-01", last="2026-12-04"), incident(first="2026-12-08", last="2026-12-10")):
        store.save_incident(part, "", "2026-12-11")
    assert store.counts() == {"incident": 2}


@pytest.mark.parametrize(
    "other",
    [
        incident(first="2026-12-10", last="2026-12-12"),  # later
        incident(direction="up"),  # the other way
        incident(name="Monorail Line"),  # somewhere else
    ],
)
def test_other_incidents_stay_apart(store, other):
    store.save_incident(incident(), "", "2026-12-03")
    assert store.save_incident(other, "", "2026-12-12").action == "created"
    assert store.counts() == {"incident": 2}


def test_the_memory_knows_how_far_back_the_open_incidents_go(store):
    assert store.open_since() is None
    store.save_incident(incident(), "", "2026-12-03")
    store.save_incident(incident(first="2026-11-02", last="2026-11-03", ongoing=False), "", "2026-12-03")
    assert store.open_since() == date(2026, 12, 3)


def test_a_failed_save_changes_nothing(store, monkeypatch):
    store.save_incident(incident(), "", "2026-12-03")
    monkeypatch.setattr(memory, "embed", lambda text: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        store.save_incident(incident(last="2026-12-18"), "", "2026-12-18")
    monkeypatch.undo()
    [kept] = store.search("Komuter")
    assert (kept.data_until, kept.times_seen, kept.earlier_versions) == ("2026-12-03", 1, [])


# ---------------------------------------------------------------- facts


def fact(store, text, name="Klang", **more):
    return store.save_fact(name, "station", text, "2026-12-03", **more)


def test_the_same_fact_in_other_punctuation_is_unchanged(store):
    fact(store, "The gate at Klang is broken.")
    assert fact(store, "the gate at klang is broken").action == "unchanged"
    assert store.counts() == {"fact": 1}


def test_a_similar_fact_is_not_saved_until_it_is_joined_with_the_old_one(store):
    old = fact(store, "Track work at Klang ends on 15 January 2027").memory
    with pytest.raises(SimilarFact, match=f"(?s)15 January 2027.*replaces={old.memory_id}"):
        fact(store, "Track work at Klang ends on 31 January 2027")
    assert [m.summary for m in store.search("track work")] == ["Track work at Klang ends on 15 January 2027"]


def test_a_corrected_fact_keeps_its_history(store):
    old = fact(store, "Track work at Klang ends on 15 January 2027").memory
    new = fact(store, "Track work at Klang ends on 31 January 2027", replaces=old.memory_id)
    assert (new.action, new.memory.memory_id) == ("updated", old.memory_id)
    assert new.memory.earlier_versions[0].summary.endswith("15 January 2027")
    assert store.counts() == {"fact": 1}


def test_two_true_facts_that_look_alike_become_one(store):
    old = fact(store, "Platform 1 is closed").memory
    with pytest.raises(SimilarFact):
        fact(store, "Platform 2 is closed")
    both = fact(store, "Platforms 1 and 2 are closed", replaces=old.memory_id).memory
    assert (both.summary, both.earlier_versions[0].summary) == ("Platforms 1 and 2 are closed", "Platform 1 is closed")


def test_the_old_and_the_new_fact_one_after_the_other_are_not_joined(store):
    old = fact(store, "The crowd plan is due on 8 January.").memory
    both = "The crowd plan is due on 5 January. The crowd plan is due on 8 January"
    with pytest.raises(SimilarFact, match=f"(?s)Copy the old fact.*8 January.*replaces={old.memory_id}"):
        fact(store, both, replaces=old.memory_id)
    assert [m.summary for m in store.search("crowd plan")] == ["The crowd plan is due on 8 January."]


def test_facts_about_different_things_are_kept_apart(store):
    """The name of the place is in both. It must not make them look alike."""
    for text in ("The lift at {} is out of order", "{} gets a second entrance in 2028", "The gate at {} opens at 5:30"):
        assert fact(store, text.format("Batu Caves"), "Batu Caves").action == "created"


def test_a_fact_can_only_replace_a_fact_about_the_same_place(store):
    other = fact(store, "The lift is out of order", "Kajang").memory
    with pytest.raises(LookupError):
        fact(store, "The lift works", "Klang", replaces=other.memory_id)


# ---------------------------------------------------------------- search


@pytest.fixture
def filled(store):
    store.save_incident(incident(), "Fewer trips from KL Sentral in the morning.", "2026-12-03")
    store.save_incident(
        incident(name="Rapid Bus (Kuantan)", summary="Reported 0 trips since 2025-12-15."), "", "2026-11-30"
    )
    fact(store, "Thaipusam brings big crowds", "Batu Caves")
    fact(store, "The car park is closed on Sundays", "Kajang")
    return store


def test_search_finds_exact_names(filled):
    assert filled.search("Kuantan")[0].name == "Rapid Bus (Kuantan)"


def test_search_finds_the_meaning_without_a_shared_word(filled):
    assert filled.search("festival visitors")[0].name == "Batu Caves"


def test_search_can_be_limited(filled):
    assert {m.kind for m in filled.search("trips crowds", kind="fact")} == {"fact"}
    assert {m.name for m in filled.search("anything about trains or parking", name="Kajang")} <= {"Kajang"}
    assert len(filled.search("trips crowds closed", limit=1)) == 1


def test_an_unrelated_question_finds_nothing(filled):
    assert filled.search("recipe for chocolate cake") == []


@pytest.mark.parametrize("query", ['"', "a AND OR NOT", "x' OR '1'='1", "note:*", "(((", "", "🚆"])
def test_search_commands_in_a_question_are_just_text(filled, query):
    filled.search(query)  # must not fail
    assert filled.counts() == {"incident": 2, "fact": 2}


def test_joining_two_rankings():
    # 2 is second in both lists and beats 1 and 3, which are first in one list only.
    assert join_rankings([[1, 2], [3, 2]])[0] == 2
    assert join_rankings([[], []]) == []
