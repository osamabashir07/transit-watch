"""How well does the memory find things? By words only, by meaning only, and by both together.

    docker compose run --rm server python -m eval.memory_quality

The memory is filled with every real incident of 2026 plus a few made-up facts. The questions were
written before the first run and not changed afterwards. Each one names the incidents or the fact
that a person would accept as the answer.
"""

import tempfile
from datetime import date
from pathlib import Path

import duckdb

from transit_watch.analysis import find_incidents, with_place
from transit_watch.config import TRANSIT_DB
from transit_watch.memory import SIMILAR_FACT, MemoryStore, join_rankings, similarity

FACTS = [  # made up
    ("Batu Caves", "Thaipusam is on 22 January 2027 and the crowd plan is due on 8 January"),
    ("Kajang", "The lift to platform 2 is out of order"),
    ("KL Sentral", "The main gate is closed for cleaning after 23:30"),
    ("Klang", "Track work is planned for the nights of 9 and 10 January 2027"),
    ("Rapid Bus (Kuantan)", "The operator was asked on 4 December if the buses still run"),
    ("Subang Jaya", "A new car park with 300 spaces opens in March 2027"),
    ("Rawang", "The station manager wants the weekly numbers every Monday"),
]

# A question, and what counts as a right answer: (name, direction, a day inside the incident) or (name, "fact").
# None means that any name is fine.
QUESTIONS = [
    ("How busy was Batu Caves for Thaipusam?", [("Batu Caves", "up", "2026-02-01")]),
    ("When did Seremban lose half of its passengers?", [("Seremban", "down", "2026-05-01")]),
    ("Why were there so few people at Subang Jaya in July?", [("Subang Jaya", "down", "2026-07-10")]),
    ("Klang station very quiet in July", [("Klang", "down", "2026-07-10")]),
    ("Crowds at Klang at the end of January", [("Klang", "up", "2026-01-31")]),
    ("Putra station busy in early June", [("Putra", "up", "2026-06-01")]),
    ("Was Tanjong Malim busy before Christmas?", [("Tanjong Malim", "up", "2026-12-22")]),
    ("Deepavali crowds", [(None, "up", "2026-11-08")]),
    ("Chinese New Year at Subang Jaya", [("Subang Jaya", "down", "2026-02-17")]),
    ("Hari Raya at Kuala Lumpur station", [("Kuala Lumpur", "up", "2026-03-21")]),
    ("Telok Gadong drop", [("Telok Gadong", "down", day) for day in ("2026-02-17", "2026-07-07", "2026-07-14")]),
    ("Kampung Batu in February", [("Kampung Batu", "up", day) for day in ("2026-02-01", "2026-02-07")]),
    ("Is the bus in Kuantan still running?", [("Rapid Bus (Kuantan)", "down", "2026-06-01")]),
    ("Which service stopped reporting numbers?", [("Rapid Bus (Kuantan)", "down", "2026-06-01")]),
    ("Fewer passengers on the commuter trains in December", [("KTM Komuter", "down", "2026-12-10")]),
    ("The busiest days of the whole Komuter line", [("KTM Komuter", "up", "2026-01-31")]),
    ("Trains during Wesak Day", [(None, "up", "2026-05-31"), (None, "down", "2026-05-31")]),
    ("National Day traffic", [(None, "up", "2026-08-31"), (None, "down", "2026-08-31")]),
    ("Which station has a broken elevator?", [("Kajang", "fact")]),
    ("When is the next big Hindu festival?", [("Batu Caves", "fact")]),
    ("Maintenance during the night", [("Klang", "fact")]),
    ("Did somebody contact the bus company?", [("Rapid Bus (Kuantan)", "fact")]),
    ("Where can people leave their vehicles?", [("Subang Jaya", "fact")]),
    ("Who needs a report every week?", [("Rawang", "fact")]),
]

# These have nothing to do with the memory, so the right answer is an empty list.
UNRELATED = [
    "recipe for chicken rice",
    "How do I renew my passport?",
    "football results from last night",
    "Who won the election in France?",
    "What does a new laptop cost?",
    "write a poem about the sea",
    "symptoms of the flu",
    "learn to play the guitar",
]

# Two facts about Batu Caves. Are they the same, is the second a correction, or are both true?
PAIRS = [
    ("same", "The lift to platform 2 is out of order", "The platform 2 lift is broken"),
    ("same", "Batu Caves gets very busy on Thaipusam", "On Thaipusam there are big crowds at Batu Caves"),
    ("same", "The main gate closes at 23:30", "At 23:30 the main gate is closed"),
    ("corrected", "Track work ends on 15 January 2027", "Track work ends on 31 January 2027"),
    ("corrected", "The crowd plan is due on 8 January", "The crowd plan is now due on 5 January"),
    ("corrected", "The lift is out of order", "The lift works again"),
    ("both true", "Platform 1 is closed", "Platform 2 is closed"),
    ("both true", "The station is very busy on Thaipusam", "The station is very busy on Deepavali"),
    ("both true", "The lift is out of order", "A new car park opens in March"),
    ("both true", "The lift at Batu Caves is out of order", "Batu Caves gets a second entrance in 2028"),
    ("both true", "Track work is planned for the nights of 9 and 10 January 2027", "Thaipusam is on 22 January 2027"),
    ("both true", "Track work ends on 15 January 2027", "The station manager wants the numbers every Monday"),
]


def fill(store: MemoryStore) -> int:
    """Save all incidents of 2026 the way the server does it, and the made-up facts."""
    with duckdb.connect(str(TRANSIT_DB), read_only=True) as con:
        incidents = find_incidents(con, date(2026, 1, 1), date(2026, 12, 30))
        for incident in incidents:
            store.save_incident(with_place(con, incident), "", "2026-12-30")
    for name, fact in FACTS:
        store.save_fact(name, "line" if "Bus" in name else "station", fact, "2026-12-30")
    return len(incidents)


def right_answers(store: MemoryStore, wanted: list[tuple]) -> set[int]:
    with store._open() as db:
        found = set()
        for name, direction, *day in wanted:
            sql = "SELECT id FROM memories WHERE (?1 IS NULL OR entity = ?1) AND "
            sql += "kind = 'fact'" if direction == "fact" else "direction = ?2 AND ?3 BETWEEN first_day AND last_day"
            values = [name] if direction == "fact" else [name, direction, *day]
            found |= {row["id"] for row in db.execute(sql, values)}
    assert found, f"no memory fits {wanted}"
    return found


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        store = MemoryStore(Path(folder) / "memory.db")
        print(f"{fill(store)} incidents and {len(FACTS)} facts in the memory\n")

        ways = {
            "words only": lambda w, m: w,
            "meaning only": lambda w, m: m,
            "both": lambda w, m: join_rankings([w, m]),
        }
        first, top3, missed = dict.fromkeys(ways, 0), dict.fromkeys(ways, 0), []
        for question, wanted in QUESTIONS:
            right, rankings = right_answers(store, wanted), store.rankings(question)
            for way, order in ways.items():
                result = order(*rankings)
                first[way] += bool(right & set(result[:1]))
                top3[way] += bool(right & set(result[:3]))
                if way == "both" and not right & set(result[:3]):
                    missed.append(question)
        empty = {way: sum(not order(*store.rankings(q)) for q in UNRELATED) for way, order in ways.items()}

        print(f"{'':14} right answer first   in the first 3   nothing for an unrelated question")
        for way in ways:
            print(
                f"{way:14} {first[way]:>9} of {len(QUESTIONS)}   {top3[way]:>9} of {len(QUESTIONS)}"
                f"   {empty[way]:>9} of {len(UNRELATED)}"
            )
        print("\nNot in the first 3:", *(missed or ["none"]), sep="\n  ")

    print(f"\nHow close two facts are. From {SIMILAR_FACT} on, the agent is asked to join them.")
    for relation, a, b in PAIRS:
        print(f"  {similarity(a, b, 'Batu Caves'):.2f}  {relation:10} {a} / {b}")


if __name__ == "__main__":
    main()
