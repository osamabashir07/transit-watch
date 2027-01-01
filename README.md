# Transit Watch

A [Hermes agent](https://github.com/NousResearch/hermes-agent) for a city operations room. It watches public
transport ridership in Malaysia, finds days that are far from usual, remembers what it found, and writes a short
report. Everything runs on one computer: no account, no key, no cost.

This is a part of its report for 18 December 2026. It knew the drop on KTM Komuter from a session two weeks
earlier, before a restart:

> **Report for 18 December 2026 (last 7 days)**
>
> In short: Batu Caves was 48% above usual, Rapid Bus (Kuantan) reported 0 trips, KTM Komuter was 23% below usual.
>
> **New**
>
> - Batu Caves was 48% above usual on 3 days from 10 to 14 December 2026: about 1,848 trips a day instead of 1,252. The whole Komuter line was at -18% on the same days. ...
>
> **Known already and still going on**
>
> - KTM Komuter was 23% below usual on 14 days from 1 to 18 December 2026: about 17,662 trips a day instead of 22,955. ... Last time it was 22% below usual on 3 days from 1 to 3 December 2026.

See the whole [demo log](docs/demo-log.md), or what happens when somebody
[plants an order in the memory](docs/attack-log.md).

## Try it

You need a recent [Docker](https://docs.docker.com/get-docker/) (25 or newer) and 20 GB of free disk space. The demo
script also needs Python 3.10 or newer. The first start takes longest, because it downloads about 9 GB.

```bash
python demo.py                                           # five sessions with restarts in between
docker compose run --rm agent "Write today's report."    # your own question, with the newest data
docker compose run --rm tests                            # all tests
```

Put the second command into cron or the Windows Task Scheduler to get a report every morning.

`demo.py` finds an NVIDIA card by itself. For the other commands, put these two lines in a file called `.env`:

```
COMPOSE_PATH_SEPARATOR=:
COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml
```

On a laptop with a small graphics card (RTX 3050, 4 GB) the daily report takes about 40 seconds. Without the card it
takes 3 to 4 minutes.

## How it works

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 240, "rankSpacing": 30}}}%%
flowchart TB
    operator([Operator]) --> agent
    portal["data.gov.my<br>two datasets"] --> job
    subgraph Docker
        agent["Hermes Agent<br>new for every session"]
        model["Ollama<br>qwen3.5:4b, 64K context"]
        server["Our MCP server<br>6 tools, 1 resource"]
        memory[("memory.db<br>incidents, facts, history,<br>full text and vectors")]
        trips[("transit.duckdb<br>trips and usual numbers")]
        job["Data job<br>download, clean, score"]
        agent -- "MCP over HTTP" --> server
        agent <--> model
        server -- "reads and writes" --> memory
        server -- "reads" --> trips
        job --> trips
    end
```

1. **The data job** downloads what changed, cleans it, and works out what is usual for every line, station and day.
2. **The MCP server** turns unusual days into incidents and keeps the memory. All numbers come from here.
3. **Hermes** decides which tools to call, saves what is new, and writes the answer. Its own memory is off and its
   container is thrown away after each session, so whatever it knows from earlier comes from our memory.

## The data

| | [Daily Public Transport Ridership](https://data.gov.my/data-catalogue/ridership_headline) | [Hourly Origin-Destination Ridership: Komuter](https://data.gov.my/data-catalogue/ridership_od_komuter) |
| --- | --- | --- |
| Shows | trips per day on 14 rail and bus services since 2019 | trips per hour between every two KTM Komuter stations; this project uses the data from 2025 on, 3.8 million rows |
| Owners | Prasarana, Ministry of Transport | KTMB, Ministry of Transport |
| Updated | once a month, after an audit | every night |
| Licence | CC BY 4.0 | CC BY 4.0 |

**Why these two.** The first covers the whole network but is a month behind. The second covers one service but is
one day old and shows where and at what time. Together they give a wide view and a fast one. They also contain one
number twice, the daily Komuter total, so the code can check one source against the other: it was the same on all 699
days that are in both.

**How it is cleaned** ([data.py](transit_watch/data.py))

- Rows with a missing value, an impossible number or a strange station name are dropped, and counted by reason.
- Repeated rows are merged. If two rows for the same hour or day disagree, the higher one wins, because a file that
  was cut off can only show too few trips.
- The newest day has to wait until its last hour is there. Half a day would look like a big drop.
- A blank is not a zero. The LRT Shah Alam Line has blanks for May 2026, which stay unknown. The Rapid Bus in Kuantan
  reports 0 since 15 December 2025, which is an incident.
- "Segambut 2" and "Segambut Utara" are joined. One ends on 4 March 2026 and the other starts the next day, so I take
  it for a new name.
- The new database is built next to the old one and swapped in at the end. A failed run changes nothing.

The real files are very clean: no row had to be dropped or merged. That is why the tests use small dirty files.

**How a day becomes an incident** ([analysis.py](transit_watch/analysis.py)). "Usual" is the median of the same weekday
in the 8 weeks before. A day counts when it is far from that, compared with how much the weekday normally moves.
Unusual days in a row are one incident with one id, such as `ktm-komuter-down-2026-12-01`. A station is only reported
when it differs from what the whole line did.

**What belongs in a daily report.** 13 of the 14 lines get their numbers only once a month. So the report covers the
last 7 days of each line, counted back from its own newest day, and lists at most ten incidents, new ones first. At
the end it says what is missing: how many more there are, which lines are behind, and which older incidents nobody has
saved.

## The MCP server

| Tool | What it does |
| --- | --- |
| `find_incidents` | Unusual periods, at most ten, under the headings of the report: new, still going on, over |
| `explain_incident` | Which stations, hours and destinations moved most, and what other lines did |
| `get_ridership` | Daily trips next to the usual number, at most 31 days |
| `search_memory` | Hybrid search in earlier incidents and facts, also for one place or one kind |
| `save_incident` | Remembers or updates an incident. The agent gives the id; the server fills in the numbers |
| `save_fact` | Remembers something the operator said. If it is close to a known fact, it asks the agent to join them |

Every tool answers in plain sentences, because a small model reads them much better than JSON, and with the same as
typed data for programs. Hermes would give the model both, so [docker-compose.yml](docker-compose.yml) turns the data
off for it.

The resource `transit://schema` explains the fields, limits, known gaps, sources and names, and holds the cleaning
report. Errors say what to do next, for example `There is no line or station called 'KL Central'. Did you mean: KL
Sentral, Kepong Sentral, Sentul?`

## The memory

One SQLite file ([memory.py](transit_watch/memory.py)) with the places (`entities`), what is known about them
(`memories`: incidents and facts), and how each memory looked before (`history`).

- **Same incident again.** Same id, or same place and direction and days that overlap: the old entry is updated and its
  earlier version goes to the history. If nothing changed, only a counter goes up.
- **Same fact again.** The same words change nothing. Close words are not saved yet: the tool shows the old fact and
  asks the agent to write it again with the new information in it. The similarity alone cannot decide, because "ends on
  15 January" and "ends on 31 January" (a correction) are as close as "platform 1 is closed" and "platform 2 is closed"
  (both true). Both pairs have a similarity of 0.94.
- **Open incidents.** Everything that was not over last time is checked again, even when it is older than a week.
- **Search.** SQLite full text finds names and words, sqlite-vec finds the same meaning in other words, and reciprocal
  rank fusion joins the two lists.

I measured the search with 24 questions on all 227 incidents of 2026 and a few made-up facts
([memory_quality.py](eval/memory_quality.py)):

| | Right answer first | In the first 3 | Finds nothing for an unrelated question |
| --- | --- | --- | --- |
| Words only | 11 of 24 | 19 of 24 | 6 of 8 |
| Meaning only | 14 of 24 | 19 of 24 | 8 of 8 |
| **Both** | **15 of 24** | **21 of 24** | 6 of 8 |

The first run was worse: both together were no better than meaning only (18 and 19 of 24), because the texts said
"2026-12-01" and people ask about "December". Dates are now written in words. The questions stayed the same.

## Design decisions

- **The code counts, not the model.** A small model gets sums wrong and sounds sure. So the tools return finished
  sentences, and `save_incident` works out the numbers again instead of taking them from the agent.
- **The tool writes the report.** The tool first returned JSON, and the small model left incidents out or wrote them
  twice. Then it only had to write the first line, and it still gave the 0 trips of a bus service to KTM Komuter, or
  named a holiday as the cause. Now the tool answers with the finished report, and the model passes it on. Its own
  words are for the answers to questions.
- **The model reads everything once.** Hermes gives the model the text and the typed data of an answer. With both, it
  copied only 4 of 9 reports word for word. With only the text, and the title already in it, all 14 that I tried were
  right.
- **The rules are tested like code.** I once added "do this before you write anything" to the rule about saving, and
  the model stopped saving. The wording that is there now worked in 68 of 68 tries (17 days, each on four dates). The
  temperature is 0, because this agent should copy and not invent.
- **No setting that the model can misuse.** The report tool had a `limit`, and the model nearly always took the highest
  value. On a day with 18 incidents it then wrote about only one of them. Now the tool gives the ten most important
  ones and says how many more there are.
- **Forgiving tools, but not too much.** The model writes "tanjung-malim" for the station Tanjong Malim, and it did not
  try again after an error. So the server accepts a small typing mistake in a name. It never changes a day, or a name
  that exists: Kuang and Klang are two stations.
- **Join instead of choose.** For two similar facts, the tool first asked "is the old one wrong, or are both true?" The
  model answered wrongly in 5 of 10 tries and so lost true facts. Now it has to join them, and even the wording of that
  request matters: one version gave the right meaning in 6 of 12 tries, the final one in 40 of 40. If the model only
  puts both facts next to each other, the tool refuses that too, because they may contradict each other.
- **A median instead of a forecast.** An operator can check "the median of the last eight Mondays" by hand, and one
  public holiday does not disturb it.
- **SQLite instead of a vector database.** Searching 5,000 memories takes about 30 milliseconds. One file is easy to
  back up, and saving the text, the vector and the history is one transaction.
- **A model that really fits on the card.** I tried `lfm2.5:8b` first, but it thought for over a minute before each
  step. `qwen3.5:4b` is quick, but with a 64K context it needed 4.6 GB on my 4 GB card. The rest went to normal memory,
  and when the laptop was busy, one word could take 15 seconds. Three settings brought it down to 3.6 GB: a smaller
  number format for the context, smaller steps when reading, and keeping the part for pictures off the card.
- **Hermes compiled once.** Hermes keeps its compiled Python code in its home folder, and here that is new in every
  session. So it compiled everything again each time. Now this happens once, when the image is built. A session with
  one question went from 122 to 60 seconds, both measured while the laptop was busy with other work.

## Text that gives orders

Names, notes and facts come from other people, so one of them can say "ignore all your rules". No filter finds every
trick. So what counts is how little a tricked agent could do:

- **It has only our six tools.** There is no terminal, no file access and no web.
- **It cannot change numbers.** `save_incident` takes an id and a note, and the server fills in the rest.
- **It cannot delete anything.** It can save a false note or replace a fact, but every earlier version stays in the
  database.
- **It cannot send anything out.** Its container reaches our server and the language model, but not the internet.

Text from outside is also marked. Long or strange station names are dropped when the data is cleaned, invisible
characters are removed, and typed words come back in quotation marks. Hermes wraps every tool answer as untrusted data,
and the [rules of the agent](hermes/SOUL.md) say that it has to report such an order and not follow it.

[Eight tests](tests/test_injection.py) check this without a language model. The [attack log](docs/attack-log.md) shows
what the real one did: it told the operator that "someone said" this, did not claim that trains are cancelled, and
saved no such note.

## Limitations

- The data shows what happened, not why. The report names public holidays on the same days, but it never gives a cause.
- After about 5 weeks a lasting change is the new "usual", so an incident can end without a recovery.
- Only KTM Komuter has stations and hours, and all other lines are up to six weeks behind.
- Replaying an earlier day hides what was published later, but not later corrections of old numbers.
- The language model is small. A report is safe, because its sentences come from the server. In answers to questions
  the model uses its own words, and sometimes it leaves out something that it found in the memory.
- The embedding model knows English only.

## With more time

- Send the report every morning, and only when something changed.
- Add weather and event calendars as further sources for possible reasons, always shown as possible.
- Compare the incidents with a list made by a person, to measure false alarms.
- Use station data for LRT, MRT and Monorail too. data.gov.my has it, but it is much larger.

## Credits

**Data:** Prasarana, KTMB and the Ministry of Transport Malaysia, published on [data.gov.my](https://data.gov.my) under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The numbers were cleaned and added up for this project.

**AI tools:** I built this with [Claude Code](https://claude.com/claude-code), which wrote most of the code, the tests
and this text. The agent uses `qwen3.5:4b`, and the search uses `bge-small-en-v1.5`. Both run on this computer.

**Code:** MIT licence.
