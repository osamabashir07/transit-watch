"""Settings. Each one can be changed with an environment variable of the same name."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

# Downloaded and cleaned data. Safe to delete: the next run downloads it again.
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
TRANSIT_DB = DATA_DIR / "transit.duckdb"

# What the agent remembers. This is the only folder worth backing up.
MEMORY_DIR = Path(os.getenv("MEMORY_DIR", "memory"))
MEMORY_DB = MEMORY_DIR / "memory.db"

# The small model that turns text into vectors. It is part of the Docker image.
EMBEDDING_DIR = Path(os.getenv("EMBEDDING_DIR", "models/bge-small-en-v1.5"))

# Every tool answers with text for the model and with the same as data for programs. Hermes gives the model both.
# A small model then reads everything twice and copies badly, so docker-compose.yml turns the data off.
ANSWER_WITH_DATA = os.getenv("ANSWER_WITH_DATA", "yes") == "yes"


def as_of_date() -> date | None:
    """Pretend it is an earlier day, for example AS_OF_DATE=2026-12-03. Empty means "use all the data"."""
    value = os.getenv("AS_OF_DATE", "").strip()
    return date.fromisoformat(value) if value else None
