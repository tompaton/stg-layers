"""Run a user command on a chosen applied patch."""

import asyncio
import sqlite3
from io import StringIO
from time import monotonic, time

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Log, Static

from stg_layers.command_library import CommandLibrary, SavedCommand
from stg_layers.command_library_screen import LibraryScreen
from stg_layers.command_results import CommandResult
from stg_layers.command_results_screen import ResultsScreen
from stg_layers.command_stack import CommandStack
from stg_layers.errors import RepositoryError
from stg_layers.shell import run_shell


class CommandScreen(ModalScreen[bool]):
    BINDINGS = [
        Binding("escape", "cancel", "Cancel or close", show=False),
        Binding("ctrl+r", "results", "Results", show=False, priority=True),
        Binding("ctrl+o", "library", "Library", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    CommandScreen { align: center middle; }
    #shell-dialog {
        width: 95%; height: 90%; border: round $primary;
        background: $surface; padding: 0 1;
    }
    #shell-entry, #shell-recovery { height: auto; }
    #shell-recovery Static { width: 1fr; }
    #shell-entry Input { width: 1fr; }
    #shell-entry Button { width: auto; min-width: 9; }
    #library-note, #shell-help { color: $text-muted; }
    #shell-help { text-align: right; }
    #library-warning { color: $warning; }
    #output-notice { display: none; color: $warning; }
    #shell-output { height: 1fr; }
    #shell-status { color: $accent; }
    """

    def __init__(self, stack: CommandStack) -> None:
        super().__init__()
        self.stack = stack
        self.cancel = asyncio.Event()
        self.running = False
        self.refresh_needed = False
        self.output_command: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="shell-dialog"):
            yield Static(id="shell-title", markup=False)
            with Horizontal(id="shell-entry"):
                yield Input(placeholder="Shell command", id="shell-command")
                yield Button("Run", id="shell-run", variant="primary")
                yield Button("Close", id="shell-close")
                yield Button("Library", id="shell-library")
            with Horizontal(id="shell-recovery"):
                yield Static(id="shell-return", markup=False)
                yield Button("Restore", id="shell-restore")
                yield Button("Keep position", id="shell-keep")
            yield Static(
                "Commands and output are saved locally in plain text. Avoid secrets.",
                id="library-note",
            )
            yield Static(id="library-warning", markup=False)
            yield Static("Stale output · command text changed", id="output-notice")
            yield Log(id="shell-output", max_lines=10000)
            yield Static(
                "Requires a clean working tree and index.", id="shell-status", markup=False
            )
            yield Static(id="shell-help")

    def on_mount(self) -> None:
        self._update_controls(False)

    @on(Button.Pressed, "#shell-library")
    def action_library(self) -> None:
        if self.running:
            return
        warning = self.query_one("#library-warning", Static)
        try:
            library = CommandLibrary(self.stack.library_path)
        except (OSError, ValueError) as error:
            warning.update(f"Cannot open {self.stack.library_path} · {error}")
            return
        warning.update("")

        self.app.push_screen(LibraryScreen(library), self._load_command)

    @on(Input.Changed, "#shell-command")
    def command_changed(self, event: Input.Changed) -> None:
        changed = self.output_command is not None and event.value != self.output_command
        self.query_one("#output-notice", Static).display = changed

    async def _load_command(self, command: str | None) -> None:
        entry = self.query_one(Input)
        entry.focus()
        if command is None:
            return
        entry.value = command
        entry.cursor_position = len(command)
        self.output_command = None
        self.query_one("#output-notice", Static).display = False
        log = self.query_one(Log)
        log.clear()
        status = self.query_one("#shell-status", Static)
        try:
            saved = await asyncio.to_thread(self.stack.results.load, command)
            if saved is None:
                status.update("No saved result for this command.")
                return
            row, output = saved
            commit = await asyncio.to_thread(self.stack.target_commit)
            entries = self._commands()
            reason = row.stale_reason(commit, set(entries) if entries is not None else None)
            self.output_command = command
            log.write_lines([output])
            status.update(
                f"{reason or 'Saved'} · {row.verdict((entries or {}).get(command))}{row.details}"
            )
        except (RepositoryError, sqlite3.Error, OSError) as error:
            status.update(f"Cannot read saved result · {error}")

    def _commands(self) -> dict[str, SavedCommand] | None:
        try:
            library = CommandLibrary(self.stack.library_path)
            return {entry.command: entry for entry in library.entries}
        except OSError, ValueError:
            return None

    async def action_results(self) -> None:
        if self.running:
            return
        warning = self.query_one("#library-warning", Static)
        try:
            commit = await asyncio.to_thread(self.stack.target_commit)
            rows = await asyncio.to_thread(self.stack.results.list_results)
        except (RepositoryError, sqlite3.Error, OSError) as error:
            warning.update(f"Cannot open results · {error}")
            return
        self.app.push_screen(
            ResultsScreen(self.stack.results, rows, commit, self._commands()),
            self._load_command,
        )

    def _update_controls(self, running: bool) -> None:
        self.running = running
        self.query_one("#shell-help", Static).update(
            "Esc  Cancel" if running else "Ctrl+O  Library    Ctrl+R  Results    Esc  Close"
        )
        title = f"Run on patch · {self.stack.target}"
        if self.stack.base_commit:
            title = f"Run on stack base · {self.stack.base_commit[:12]}"
        if self.stack.target != self.stack.position.current:
            title += f" · Return to {self.stack.position.current} on success"
        self.query_one("#shell-title", Static).update(title)
        self.query_one(Input).disabled = running
        self.query_one("#shell-run", Button).disabled = running
        self.query_one("#shell-library", Button).disabled = running
        self.query_one("#shell-close", Button).label = "Cancel" if running else "Close"
        point = self.stack.pending
        self.query_one("#shell-recovery").display = bool(point and not running)
        if point:
            self.query_one("#shell-return", Static).update(
                f"Saved position · {point.branch} / {point.original}"
            )

    @on(Button.Pressed, "#shell-restore")
    @on(Button.Pressed, "#shell-keep")
    async def resolve(self, event: Button.Pressed) -> None:
        if self.running:
            return
        self.refresh_needed = True
        self._update_controls(True)
        status = self.query_one("#shell-status", Static)
        try:
            if event.button.id == "shell-restore":
                status.update("Restoring stack…")
                status.update(await asyncio.to_thread(self.stack.restore))
            else:
                await asyncio.to_thread(self.stack.forget)
                status.update("Kept current position.")
        except (RepositoryError, OSError) as error:
            status.update(f"Could not resolve saved position · {error}")
        finally:
            self._done()

    def _done(self) -> None:
        if self.stack.repo.stack_operation_pending:
            self.dismiss(True)
        else:
            self._update_controls(False)

    @on(Input.Submitted)
    @on(Button.Pressed, "#shell-run")
    def start_command(self) -> None:
        command = self.query_one(Input).value
        if self.running or not command.strip():
            return
        self.cancel.clear()
        self._update_controls(True)
        log = self.query_one(Log)
        log.focus()
        self.run_worker(self._run(command, log))

    async def _run(self, command: str, log: Log) -> None:
        status = self.query_one("#shell-status", Static)
        status.update("Checking repository…")
        self.refresh_needed = True
        try:
            entry = (self._commands() or {}).get(command) or SavedCommand(command, command)
            commit = await asyncio.to_thread(self.stack.prepare)
            if self.cancel.is_set():
                status.update("Cancelled")
                return
            log.clear()
            self.output_command = command
            self.query_one("#output-notice", Static).display = False
            await execute_command(
                self.stack,
                entry,
                commit,
                self.cancel,
                log,
                status,
                self.query_one("#library-warning", Static),
            )
        except (RepositoryError, OSError, ValueError) as error:
            status.update(f"Could not run command · {error}")
        finally:
            self._done()

    @on(Button.Pressed, "#shell-close")
    def action_cancel(self) -> None:
        if self.running:
            self.cancel.set()
        else:
            self.dismiss(self.refresh_needed)


async def execute_command(
    stack: CommandStack,
    entry: SavedCommand,
    commit: str,
    cancel: asyncio.Event,
    log: Log,
    status: Static,
    warning: Static,
    *,
    restore: bool = True,
) -> tuple[CommandResult, bool]:
    """Stream and persist a command. Report whether another cell can safely run."""
    command = entry.command
    output = StringIO()

    def capture(chunk: str) -> None:
        output.write(chunk)
        log.write(chunk)

    timestamp = time()
    started = monotonic()

    def update_time() -> None:
        state = "Stopping" if cancel.is_set() else "Running"
        status.update(f"{state} · {monotonic() - started:.1f}s")

    update_time()
    timer = status.set_interval(0.2, update_time)
    try:
        code = await run_shell(stack.repo.root, command, capture, cancel)
    finally:
        timer.stop()
    record = CommandResult(command, commit, timestamp, monotonic() - started, code)
    result = record.verdict(entry) + record.summary
    ready = False
    try:
        status.update(f"{result} · Checking stack…")
        detail = await asyncio.to_thread(stack.finish, restore and entry.succeeds(code))
        ready = not detail
        if detail:
            result += f" · {detail}"
    except (RepositoryError, OSError) as error:
        result += f" · Could not verify or restore stack: {error}"
    status.update(result)
    warnings = []
    try:
        CommandLibrary(stack.library_path).remember(command)
    except (OSError, ValueError) as error:
        warnings.append(f"Command not saved to {stack.library_path} · {error}")
    try:
        await asyncio.to_thread(stack.results.save, record, output.getvalue())
    except (sqlite3.Error, OSError) as error:
        warnings.append(f"Output not saved · {error}")
    warning.update("\n".join(warnings))
    return record.with_summary(entry, output.getvalue()), ready and not warnings
