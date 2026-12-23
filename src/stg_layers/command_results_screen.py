"""Inspect saved output without executing commands or moving the stack."""

import asyncio
import sqlite3

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Log, OptionList, Static

from stg_layers.command_library import SavedCommand
from stg_layers.command_results import CommandResult, CommandResults


class ResultsScreen(ModalScreen[str | None]):
    BINDINGS = [
        Binding("escape", "cancel", "Close", show=False),
        Binding("delete", "clear_result", "Clear result", show=False),
    ]
    DEFAULT_CSS = """
    ResultsScreen { align: center middle; }
    #saved-results {
        width: 95%; height: 90%; border: round $primary;
        background: $surface; padding: 0 1;
    }
    #saved-results OptionList { height: 1fr; min-height: 3; }
    #saved-results Log { height: 2fr; }
    #saved-results Horizontal { height: auto; }
    #saved-results Button { width: auto; min-width: 12; }
    #result-details { color: $accent; }
    """

    def __init__(
        self,
        store: CommandResults,
        rows: list[CommandResult],
        commit: str | None,
        entries: dict[str, SavedCommand] | None,
    ) -> None:
        super().__init__()
        self.store = store
        self.rows = rows
        self.entries = entries or {}
        commands = set(entries) if entries is not None else None
        self.stale = {r.command: r.stale_reason(commit, commands) for r in rows}
        self.confirming: CommandResult | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="saved-results"):
            yield Static(
                f"Saved results · {self.store.branch} · {self.store.patch or 'Stack base'}",
                markup=False,
            )
            yield OptionList()
            yield Static(id="result-details", markup=False)
            yield Log(auto_scroll=False)
            with Horizontal():
                yield Button("Use command", id="result-use", variant="primary")
                yield Button("Close", id="result-close")
                yield Button("Clear result", id="result-clear")

    def on_mount(self) -> None:
        self._populate(0)

    def _option(self, row: CommandResult) -> Text:
        entry = self.entries.get(row.command)
        passed = entry.succeeds(row.exit_code) if entry else row.exit_code == 0
        return Text.assemble(
            ("Stale · ", "yellow") if self.stale[row.command] else "",
            (row.verdict(entry) + row.summary, "green" if passed else "red"),
            "  ",
            entry.name if entry else row.command,
        )

    def _populate(self, index: int) -> None:
        options = self.query_one(OptionList)
        options.set_options(self._option(row) for row in self.rows)
        options.highlighted = min(index, len(self.rows) - 1) if self.rows else None
        options.focus()
        if not self.rows:
            self.query_one(Log).clear()
            self.query_one("#result-details", Static).update("No saved results for this position.")
            self.query_one("#result-use", Button).disabled = True
            self.query_one("#result-clear", Button).disabled = True

    def _selected(self) -> CommandResult | None:
        index = self.query_one(OptionList).highlighted
        return self.rows[index] if index is not None and index < len(self.rows) else None

    @on(OptionList.OptionHighlighted)
    async def preview(self) -> None:
        self.confirming = None
        self.query_one("#result-clear", Button).label = "Clear result"
        row = self._selected()
        if row is None:
            return
        reason = self.stale[row.command]
        details = row.details
        if reason:
            details += f" · {reason}"
        self.query_one("#result-details", Static).update(f"{details}\n$ {row.command}")
        log = self.query_one(Log)
        log.clear()
        try:
            output = await asyncio.to_thread(self.store.output, row)
        except (sqlite3.Error, OSError) as error:
            log.write(f"Could not load output · {error}")
            return
        if self._selected() == row:
            log.write_lines([output if output is not None else "Result changed. Reopen Results."])
            log.scroll_home(animate=False)

    @on(OptionList.OptionSelected)
    @on(Button.Pressed, "#result-use")
    def use(self) -> None:
        if row := self._selected():
            self.dismiss(row.command)

    @on(Button.Pressed, "#result-clear")
    async def action_clear_result(self) -> None:
        row = self._selected()
        if not row:
            return
        if self.confirming != row:
            self.confirming = row
            self.query_one("#result-clear", Button).label = "Confirm clear"
            return
        try:
            await asyncio.to_thread(self.store.clear, row)
        except (sqlite3.Error, OSError) as error:
            self.query_one("#result-details", Static).update(f"Cannot clear result · {error}")
            return
        self.confirming = None
        index = self.rows.index(row)
        self.rows.pop(index)
        self._populate(index)

    @on(Button.Pressed, "#result-close")
    def action_cancel(self) -> None:
        self.dismiss(None)
