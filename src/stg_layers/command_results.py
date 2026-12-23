"""Latest shell output per branch, stack position and exact command."""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from stg_layers.command_library import SavedCommand


@dataclass(frozen=True)
class CommandResult:
    command: str
    commit: str
    started: float
    duration: float
    exit_code: int | None
    cell_summary: str = field(default="", compare=False)

    def with_summary(self, entry: SavedCommand, output: str) -> "CommandResult":
        if not entry.summary or self.exit_code is None or not entry.succeeds(self.exit_code):
            return self
        label = entry.cell_label(self.exit_code, self.duration, output)
        return replace(self, cell_summary=label)

    def verdict(self, entry: SavedCommand | None) -> str:
        if not entry or entry.success_codes == (0,) or self.exit_code is None:
            return ""
        return "Pass · " if entry.succeeds(self.exit_code) else "Fail · "

    @property
    def summary(self) -> str:
        outcome = "Cancelled" if self.exit_code is None else f"Exit {self.exit_code}"
        return f"{outcome} · {self.duration:.1f}s"

    @property
    def timestamp(self) -> str:
        return datetime.fromtimestamp(self.started).strftime("%Y-%m-%d %H:%M:%S")

    @property
    def details(self) -> str:
        return f"{self.timestamp} · {self.commit[:12]} · {self.summary}"

    def stale_reason(self, commit: str | None, commands: set[str] | None) -> str:
        reasons = []
        if self.commit != commit:
            reasons.append("commit changed")
        if commands is None:
            reasons.append("library unavailable")
        elif self.command not in commands:
            reasons.append("command changed or removed")
        return "Stale · " + ", ".join(reasons) if reasons else ""


@dataclass(frozen=True)
class CommandResults:
    path: Path
    branch: str
    patch: str | None

    @property
    def _key(self) -> tuple[str, str]:
        # The stack base has no patch name. StGit patch names are non-empty.
        return self.branch, self.patch or ""

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            with db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS results (
                        branch TEXT NOT NULL, patch TEXT NOT NULL, command TEXT NOT NULL,
                        commit_id TEXT NOT NULL, started REAL NOT NULL, duration REAL NOT NULL,
                        exit_code INTEGER, output TEXT NOT NULL,
                        PRIMARY KEY (branch, patch, command)
                    )
                """)
                yield db
        finally:
            db.close()

    def save(self, result: CommandResult, output: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    *self._key,
                    result.command,
                    result.commit,
                    result.started,
                    result.duration,
                    result.exit_code,
                    output,
                ),
            )

    def branch_results(
        self, entries: tuple[SavedCommand, ...] = ()
    ) -> dict[tuple[str | None, str], CommandResult]:
        """Load output only for commands whose summaries need it."""
        if not self.path.exists():
            return {}
        custom = {entry.command: entry for entry in entries if entry.summary}
        needs_output = {key for key, entry in custom.items() if entry.needs_output}
        results = {}
        with self._connect() as db:
            db.create_function("needs_output", 1, needs_output.__contains__)
            rows = db.execute(
                """SELECT patch, command, commit_id, started, duration, exit_code,
                          CASE WHEN needs_output(command) THEN output ELSE '' END
                   FROM results WHERE branch = ?""",
                (self.branch,),
            )
            for patch, *fields, output in rows:
                row = CommandResult(*fields)
                if entry := custom.get(row.command):
                    row = row.with_summary(entry, output)
                results[patch or None, row.command] = row
        return results

    def list_results(self) -> list[CommandResult]:
        if not self.path.exists():
            return []
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT command, commit_id, started, duration, exit_code FROM results
                WHERE branch = ? AND patch = ? ORDER BY started DESC
            """,
                self._key,
            )
            return [CommandResult(*row) for row in rows]

    def load(self, command: str) -> tuple[CommandResult, str] | None:
        if not self.path.exists():
            return None
        with self._connect() as db:
            row = db.execute(
                """
                SELECT command, commit_id, started, duration, exit_code, output FROM results
                WHERE branch = ? AND patch = ? AND command = ?
            """,
                (*self._key, command),
            ).fetchone()
            return (CommandResult(*row[:-1]), row[-1]) if row else None

    def output(self, result: CommandResult) -> str | None:
        saved = self.load(result.command)
        return saved[1] if saved and saved[0] == result else None

    def clear(self, result: CommandResult) -> None:
        with self._connect() as db:
            db.execute(
                """
                DELETE FROM results
                WHERE branch = ? AND patch = ? AND command = ? AND started = ?
            """,
                (*self._key, result.command, result.started),
            )
