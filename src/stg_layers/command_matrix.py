"""Explore command results across the stack and run selected cells."""

import asyncio
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import DataTable, Log, Static

from stg_layers.command_batch import BatchDialog, RunPlan
from stg_layers.command_library import CommandLibrary, SavedCommand
from stg_layers.command_library_screen import LibraryScreen
from stg_layers.command_results import CommandResult
from stg_layers.command_screen import execute_command
from stg_layers.command_stack import CommandStack
from stg_layers.errors import RepositoryError
from stg_layers.models import PatchStatus, TreeItem

if TYPE_CHECKING:
    from stg_layers.app import StackReader


@dataclass(frozen=True)
class Layer:
    name: str | None
    status: PatchStatus | None
    commit: str

    @property
    def runnable(self) -> bool:
        return self.status in (None, PatchStatus.APPLIED, PatchStatus.CURRENT)

    @property
    def label(self) -> Text:
        prefix = {
            PatchStatus.CURRENT: "> ",
            PatchStatus.APPLIED: "+ ",
            PatchStatus.UNAPPLIED: "- ",
            PatchStatus.HIDDEN: "! ",
            None: "  ",
        }[self.status]
        label = Text(prefix + (self.name or "Stack base"))
        label.truncate(28, overflow="ellipsis")
        return label


@dataclass(frozen=True)
class Cell:
    layer: Layer
    command: SavedCommand
    result: CommandResult | None

    @property
    def description(self) -> str:
        name = self.layer.name or "Stack base"
        access = "" if self.layer.runnable else " (view only)"
        return f"{name}{access} · {self.layer.commit[:12]}    $ {self.command.command}"

    @property
    def current_pass(self) -> bool:
        return (
            self.result is not None
            and self.command.succeeds(self.result.exit_code)
            and self.result.commit == self.layer.commit
        )

    @property
    def badge(self) -> Text:
        row = self.result
        if row is None:
            return Text("·", style="dim")
        if row.commit != self.layer.commit:
            return Text("Stale", style="yellow")
        if row.exit_code is None:
            return Text("Cancelled", style="magenta")
        if not self.command.succeeds(row.exit_code):
            return Text(f"Fail {row.exit_code}", style="bold red")
        badge = Text(row.cell_summary or "Pass", style="green")
        badge.truncate(24, overflow="ellipsis")
        return badge


class MatrixScreen(ModalScreen[bool]):
    BINDINGS = [
        Binding("escape", "close_matrix", show=False),
        Binding("enter", "run_cell", priority=True, show=False),
        Binding("ctrl+o", "library", show=False),
        Binding("r", "restore", show=False),
        Binding("b", "batch", show=False),
        Binding("space", "mark", show=False),
    ]
    DEFAULT_CSS = """
    MatrixScreen { padding: 0 1; }
    #matrix-title { text-style: bold; color: $accent; }
    #matrix-table { height: 2fr; min-height: 5; }
    #matrix-details { border-top: solid $primary; max-height: 5; }
    #matrix-output { height: 3fr; }
    #matrix-status { color: $accent; }
    #matrix-warning { color: $warning; }
    #matrix-help { color: $text-muted; }
    """

    def __init__(
        self, repo: StackReader, config: Path | None, newest_first: bool, selected: TreeItem | None
    ) -> None:
        super().__init__()
        self.repo = repo
        self.config = config
        self.newest_first = newest_first
        self.selection = selected
        self._displayed: Cell | None = None
        self.busy = False
        self.refresh_needed = False
        self.cancel = asyncio.Event()
        self.range_start: Coordinate | None = None
        self.marked: set[Cell] = set()
        self.locations: dict[Cell, Coordinate] = {}
        self.active: Cell | None = None

    def _snapshot(
        self,
    ) -> tuple[
        CommandStack, list[Layer], CommandLibrary, dict[tuple[str | None, str], CommandResult]
    ]:
        base = self.repo.stg.base_commit()
        stack = CommandStack(self.repo, self.config, None, base_commit=base)
        layers = [Layer(None, None, base)]
        layers.extend(Layer(*row) for row in self.repo.stg.series_with_ids())
        if self.newest_first:
            layers.reverse()
        library = CommandLibrary(stack.library_path)
        return stack, layers, library, stack.results.branch_results(library.entries)

    async def load_matrix(self) -> None:
        try:
            self.stack, self.rows, self.library, self.results = await asyncio.to_thread(
                self._snapshot
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            raise RepositoryError(f"Cannot load command matrix: {error}") from error

    def compose(self) -> ComposeResult:
        yield Static(id="matrix-title", markup=False)
        yield DataTable(id="matrix-table", zebra_stripes=True)
        yield Static(id="matrix-details", markup=False)
        yield Log(id="matrix-output")
        yield Static(id="matrix-status", markup=False)
        yield Static(id="matrix-warning", markup=False)
        yield Static(id="matrix-help")

    def on_mount(self) -> None:
        patch = self.stack.position.current
        if self.selection:
            if self.selection.commit_id == self.stack.base_commit:
                patch = None
            elif self.selection.patch_name:
                patch = self.selection.patch_name
        self._populate(patch)

    def _cell(self, layer: Layer, command: SavedCommand) -> Cell:
        return Cell(layer, command, self.results.get((layer.name, command.command)))

    def _selected(self) -> Cell | None:
        row, column = self.query_one(DataTable).cursor_coordinate
        if row >= len(self.rows) or column >= len(self.library.entries):
            return None
        return self._cell(self.rows[row], self.library.entries[column])

    def _populate(self, patch: str | None, command: str | None = None) -> None:
        table = self.query_one(DataTable)
        self._displayed = None
        self.range_start = None
        self.marked.clear()
        self.locations.clear()
        table.clear(columns=True)
        table.disabled = False
        columns = self.library.entries
        statuses = {layer.status for layer in self.rows}
        legend = "> current  + applied"
        if PatchStatus.UNAPPLIED in statuses:
            legend += "  - unapplied"
        if PatchStatus.HIDDEN in statuses:
            legend += "  ! hidden"
        self.query_one("#matrix-title", Static).update(
            f"Results matrix · {self.stack.position.branch}    {legend}"
        )
        self._help()
        if not columns:
            self.query_one("#matrix-details", Static).update(
                "No commands yet. Press Ctrl+O to add one."
            )
            self.query_one(Log).clear()
            return
        for entry in columns:
            label = Text(entry.name)
            label.truncate(24, overflow="ellipsis")
            table.add_column(label, width=24 if entry.summary else max(10, label.cell_len))
        # Textual clears this flag until its next idle pass. An earlier render
        # can cache every row without its label, leaving only padding to measure.
        # All matrix rows have labels, so make them visible from the first render.
        table._labelled_row_exists = True
        for row_index, layer in enumerate(self.rows):
            cells = [self._cell(layer, entry) for entry in columns]
            for col_index, cell in enumerate(cells):
                self.locations[cell] = Coordinate(row_index, col_index)
            table.add_row(*(cell.badge for cell in cells), label=layer.label)
        row = next((i for i, layer in enumerate(self.rows) if layer.name == patch), 0)
        col = next((i for i, entry in enumerate(columns) if entry.command == command), 0)
        table.move_cursor(row=row, column=col, animate=False)
        table.focus()

    def _help(self) -> None:
        text = "Enter Run  b Batch  Space Mark  Tab Output  Ctrl+O Library  Esc Close"
        if self.busy:
            text = "Esc  Cancel"
        elif self.range_start is not None:
            text = f"{len(self.marked)} marked  Arrows Extend  Enter Batch options  Esc Unmark"
        elif self.stack.pending:
            text = f"r Restore {self.stack.pending.original}  " + text
        self.query_one("#matrix-help", Static).update(Text(text))

    @on(DataTable.CellHighlighted)
    async def preview(self) -> None:
        cell = self._selected()
        if self.busy or cell is None or cell == self._displayed:
            return
        if self._displayed is not None:
            self.query_one("#matrix-status", Static).update("")
        self._displayed = cell
        if self.range_start is not None:
            self._highlight_range()
        layer, result = cell.layer, cell.result
        description = "Not run"
        if result:
            description = f"{result.timestamp} · {result.verdict(cell.command)}{result.summary}"
            if result.commit != layer.commit:
                description = f"Stale · {result.details}"
        self.query_one("#matrix-details", Static).update(f"{cell.description}\n{description}")
        log = self.query_one(Log)
        log.clear()
        if result:
            store = replace(self.stack.results, patch=layer.name)
            try:
                output = await asyncio.to_thread(store.output, result)
            except (OSError, sqlite3.Error) as error:
                output = f"Could not read output · {error}"
            if cell == self._selected() and not self.busy:
                log.write_lines(
                    [output if output is not None else "Result changed. Reopen the matrix."],
                    scroll_end=False,
                )
                log.scroll_home(animate=False)

    def _highlight_range(self) -> None:
        table = self.query_one(DataTable)
        selected = set()
        if self.range_start is not None:
            top, bottom = sorted((self.range_start.row, table.cursor_row))
            left, right = sorted((self.range_start.column, table.cursor_column))
            selected = {
                cell
                for cell, pos in self.locations.items()
                if cell.layer.runnable and top <= pos.row <= bottom and left <= pos.column <= right
            }
        for cell in self.marked ^ selected:
            badge = cell.badge
            if cell in selected:
                badge.stylize("bold reverse")
            table.update_cell_at(self.locations[cell], badge)
        self.marked = selected
        self._help()

    def action_mark(self) -> None:
        table = self.query_one(DataTable)
        if self.busy or not table.has_focus or not self._selected():
            return
        self.range_start = table.cursor_coordinate if self.range_start is None else None
        self._highlight_range()

    def action_batch(self) -> None:
        selected = self._selected()
        if self.busy or not self.query_one(DataTable).has_focus or not selected:
            return
        layers = reversed(self.rows) if self.newest_first else iter(self.rows)
        cells = tuple(
            self._cell(layer, entry)
            for layer in layers
            if layer.runnable
            for entry in self.library.entries
        )
        marked = tuple(cell for cell in cells if cell in self.marked)
        if self.range_start is not None and not marked:
            self.query_one("#matrix-status", Static).update(
                "Mark an applied patch or the stack base."
            )
            return

        def submit(plan: RunPlan | None) -> None:
            if plan is not None:
                self._start(plan)

        self.app.push_screen(BatchDialog(selected, cells, marked), submit)

    def action_library(self) -> None:
        if self.busy:
            return
        selected = self._selected()

        async def refresh(command: str | None) -> None:
            try:
                await self.load_matrix()
            except RepositoryError as error:
                self.query_one("#matrix-warning", Static).update(str(error))
                return
            patch = selected.layer.name if selected else self.stack.position.current
            self._populate(patch, command or (selected.command.command if selected else None))
            await self.preview()

        self.app.push_screen(LibraryScreen(self.library), refresh)

    def action_close_matrix(self) -> None:
        if self.busy:
            self.cancel.set()
        elif self.range_start is not None:
            self.range_start = None
            self._highlight_range()
        else:
            self.dismiss(self.refresh_needed)

    def action_restore(self) -> None:
        if not self.busy and self.stack.pending:
            self._start(None)

    def action_run_cell(self) -> None:
        table = self.query_one(DataTable)
        cell = self._selected()
        if self.busy or not table.has_focus or cell is None:
            return
        if self.range_start is not None:
            self.action_batch()
            return
        if not cell.layer.runnable:
            self.query_one("#matrix-status", Static).update(
                "Apply this patch before running commands."
            )
            return
        self._start(RunPlan((cell,)))

    def _start(self, plan: RunPlan | None) -> None:
        self.busy = True
        self.refresh_needed = True
        self.cancel.clear()
        self.active = None
        table = self.query_one(DataTable)
        table.disabled = True
        self.query_one(Log).focus()
        if plan:
            self.range_start = None
            self._highlight_range()
            for cell in plan.cells:
                table.update_cell_at(self.locations[cell], Text("Queued", style="yellow"))
        else:
            self.query_one("#matrix-help", Static).update("Restoring saved stack position…")
        self.query_one("#matrix-warning", Static).update("")
        self.run_worker(self._run(plan))

    def _prepare(self, cell: Cell, stack: CommandStack | None) -> tuple[CommandStack, str]:
        layer = cell.layer
        if CommandLibrary(self.stack.library_path).entries != self.library.entries:
            raise RepositoryError(
                "Command library changed. Review the updated matrix and try again."
            )
        if stack is None:
            stack = CommandStack(
                self.repo,
                self.config,
                layer.name,
                base_commit=layer.commit if layer.name is None else None,
            )
            if stack.position != self.stack.position or stack.target_commit() != layer.commit:
                raise RepositoryError("Stack changed. Review the updated matrix and try again.")
            commit = stack.prepare()
        else:
            commit = stack.advance(layer.name)
        if commit != layer.commit:
            raise RepositoryError("Unexpected patch commit. Stopped before execution.")
        return stack, commit

    async def _run_plan(self, plan: RunPlan, status: Static, warning: Static) -> None:
        stack = None
        failures = 0
        table = self.query_one(DataTable)
        total = len(plan.cells)
        single = total == 1 and not plan.continue_on_failure
        for index, cell in enumerate(plan.cells, 1):
            if self.cancel.is_set():
                status.update(f"Cancelled after {index - 1} of {total} runs.")
                return
            self.active = cell
            location = self.locations[cell]
            table.move_cursor(row=location.row, column=location.column, animate=False)
            self.query_one("#matrix-help", Static).update(
                f"Run {index}/{total}   {failures} failed   Esc Cancel"
            )
            status.update("Checking repository…")
            stack, commit = await asyncio.to_thread(self._prepare, cell, stack)
            if self.cancel.is_set():
                status.update("Cancelled")
                return
            table.update_cell_at(location, Text("Running", style="bold cyan"))
            self.query_one("#matrix-details", Static).update(cell.description)
            log = self.query_one(Log)
            log.clear()
            record, ready = await execute_command(
                stack,
                cell.command,
                commit,
                self.cancel,
                log,
                status,
                warning,
                restore=single,
            )
            table.update_cell_at(location, replace(cell, result=record).badge)
            failed = record.exit_code is not None and not cell.command.succeeds(record.exit_code)
            if failed:
                failures += 1
            if (
                not ready
                or record.exit_code is None
                or self.cancel.is_set()
                or (failed and not plan.continue_on_failure)
            ):
                if total > 1:
                    status.update(f"Stopped at {index}/{total} · {status.content}")
                return
        if not single and stack:
            detail = await asyncio.to_thread(stack.finish, True)
            summary = f"Completed {total} {'run' if total == 1 else 'runs'} · {failures} failed"
            status.update(f"{summary} · {detail}" if detail else summary)

    async def _run(self, plan: RunPlan | None) -> None:
        status = self.query_one("#matrix-status", Static)
        warning = self.query_one("#matrix-warning", Static)
        try:
            if plan is None:
                status.update("Restoring stack…")
                status.update(await asyncio.to_thread(self.stack.restore))
            else:
                await self._run_plan(plan, status, warning)
        except (RepositoryError, OSError, ValueError) as error:
            status.update(str(error))
        if self.repo.stack_operation_pending:
            self.dismiss(True)
            return
        try:
            await self.load_matrix()
        except RepositoryError as error:
            warning.update(str(error))
            self.busy = False
            self._help()
            return
        self.busy = False
        cell = self.active
        patch = cell.layer.name if cell else self.stack.position.current
        self._populate(patch, cell.command.command if cell else None)
        await self.preview()
