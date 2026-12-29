"""Persist run state in SQLite and serialize changes across processes."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .workflow import WorkflowError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Checkpoint:
    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve()
        self.database = self.directory / "checkpoint.sqlite3"

    @contextmanager
    def exclusive(self):
        """Hold the lock until the command exits, including on process death."""
        if not self.directory.is_dir():
            raise WorkflowError(f"No run directory found at {self.directory}.")
        with (self.directory / ".lock").open("a+b") as handle:
            try:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WorkflowError(f"Cannot lock run (another command may own it): {self.directory}") from exc
            # Closing the handle releases the OS lock.
            yield

    def initialize(self, state: dict[str, Any]) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE checkpoint (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
            connection.execute("INSERT INTO checkpoint VALUES (1, ?)", (json.dumps(state),))

    def load(self) -> dict[str, Any]:
        if not self.database.is_file():
            raise WorkflowError(f"No checkpoint found in {self.directory}.")
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute("SELECT state FROM checkpoint WHERE id = 1").fetchone()
        if row is None:
            raise WorkflowError("The checkpoint has no run state.")
        state = json.loads(row[0])
        if state.get("format") != 1:
            raise WorkflowError("Unsupported checkpoint format.")
        return state

    def save(self, state: dict[str, Any]) -> None:
        state["updated_at"] = now()
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True)) as connection, connection:
            connection.execute("UPDATE checkpoint SET state = ? WHERE id = 1", (json.dumps(state),))
