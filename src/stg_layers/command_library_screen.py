"""Browse and manage saved commands without executing them."""

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static

from stg_layers.command_library import CommandLibrary, SavedCommand


class CommandEditor(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    CommandEditor { align: center middle; }
    #command-editor {
        width: 90%; height: auto; max-height: 95%; border: round $primary;
        background: $surface; padding: 0 1;
    }
    #command-editor Horizontal { height: auto; align-horizontal: right; }
    #editor-fields { height: auto; max-height: 65vh; }
    #editor-error { color: $error; }
    """

    def __init__(self, library: CommandLibrary, index: int, *, delete: bool = False) -> None:
        super().__init__()
        self.library = library
        self.index = index
        self.delete = delete

    def compose(self) -> ComposeResult:
        entry = self.library.entries[self.index] if self.index < len(self.library.entries) else None
        with Vertical(id="command-editor"):
            with VerticalScroll(id="editor-fields", can_focus=False):
                yield Static("Delete saved command?" if self.delete else "Command name")
                yield Input(
                    entry.name if entry else "",
                    id="saved-name",
                    select_on_focus=False,
                    disabled=self.delete,
                )
                yield Static("Shell command")
                yield Input(
                    entry.command if entry else "",
                    id="saved-command",
                    select_on_focus=False,
                    disabled=self.delete,
                )
                if not self.delete:
                    yield Static("Success codes (comma-separated)")
                    codes = entry.success_codes if entry else (0,)
                    yield Input(", ".join(map(str, codes)), id="saved-codes", select_on_focus=False)
                    yield Static("Cell summary · {first} {last} {lines} {exit} {duration}")
                    yield Input(
                        entry.summary if entry else "",
                        placeholder="Pass",
                        id="saved-summary",
                        select_on_focus=False,
                    )
            yield Static(id="editor-error", markup=False)
            with Horizontal():
                yield Button("Cancel", id="editor-cancel")
                yield Button(
                    "Delete" if self.delete else "Save",
                    id="editor-save",
                    variant="error" if self.delete else "primary",
                )

    @on(Button.Pressed, "#editor-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Input.Submitted, "#saved-name")
    def focus_command(self) -> None:
        self.query_one("#saved-command", Input).focus()

    @on(Input.Submitted, "#saved-command")
    @on(Input.Submitted, "#saved-codes")
    @on(Input.Submitted, "#saved-summary")
    @on(Button.Pressed, "#editor-save")
    def save(self) -> None:
        entries = list(self.library.entries)
        try:
            if self.delete:
                del entries[self.index]
            else:
                name = self.query_one("#saved-name", Input).value.strip()
                command = self.query_one("#saved-command", Input).value
                raw = self.query_one("#saved-codes", Input).value.strip()
                try:
                    codes = tuple(int(code) for code in (raw or "0").split(","))
                except ValueError as error:
                    raise ValueError("Enter comma-separated exit codes, e.g. 0, 1.") from error
                summary = self.query_one("#saved-summary", Input).value.strip()
                entries[self.index : self.index + 1] = [
                    SavedCommand(name or command, command, codes, summary)
                ]
            self.library.save(tuple(entries))
        except (OSError, ValueError) as error:
            self.query_one("#editor-error", Static).update(str(error))
            return
        self.dismiss(True)


class LibraryScreen(ModalScreen[str | None]):
    BINDINGS = [
        Binding("escape", "cancel", "Close", show=False),
        Binding("ctrl+up", "move(-1)", "Move up", show=False, priority=True),
        Binding("ctrl+down", "move(1)", "Move down", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    LibraryScreen { align: center middle; }
    #command-library {
        width: 95%; height: 90%; border: round $primary;
        background: $surface; padding: 0 1;
    }
    #command-library OptionList { height: 1fr; }
    #command-library Horizontal { height: auto; }
    #command-library Button { width: auto; min-width: 7; }
    #library-info { color: $text-muted; }
    """

    def __init__(self, library: CommandLibrary) -> None:
        super().__init__()
        self.library = library

    def compose(self) -> ComposeResult:
        with Vertical(id="command-library"):
            yield Static("Command library · Enter to load · Ctrl+↑/↓ to reorder")
            yield OptionList()
            yield Static(id="library-info", markup=False)
            with Horizontal():
                yield Button("Use", id="library-use", variant="primary")
                yield Button("New", id="library-new")
                yield Button("Edit", id="library-edit")
                yield Button("Delete", id="library-delete")
                yield Button("↑", id="library-up")
                yield Button("↓", id="library-down")
                yield Button("Close", id="library-close")

    def on_mount(self) -> None:
        self._show_entries(0)

    def _show_entries(self, index: int) -> None:
        options = self.query_one(OptionList)
        rows = self.library.entries
        options.set_options(
            Text.assemble(
                (row.name, "bold"), "" if row.name == row.command else f"   {row.command}"
            )
            for row in rows
        )
        options.highlighted = min(index, len(rows) - 1) if rows else None
        for button in self.query(Button):
            button.disabled = not rows and button.id not in ("library-new", "library-close")
        message = "" if rows else "Run a command or choose New to add one.\n"
        self.query_one("#library-info", Static).update(message + str(self.library.path))
        options.focus()

    @on(Button.Pressed, "#library-close")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(OptionList.OptionSelected)
    @on(Button.Pressed, "#library-use")
    def use(self) -> None:
        index = self.query_one(OptionList).highlighted
        if index is not None:
            self.dismiss(self.library.entries[index].command)

    @on(Button.Pressed, "#library-new")
    @on(Button.Pressed, "#library-edit")
    @on(Button.Pressed, "#library-delete")
    def edit(self, event: Button.Pressed) -> None:
        index = self.query_one(OptionList).highlighted
        if event.button.id == "library-new":
            index = len(self.library.entries)
        if index is None:
            return
        editor = CommandEditor(self.library, index, delete=event.button.id == "library-delete")
        self.app.push_screen(editor, lambda saved: self._show_entries(index) if saved else None)

    @on(Button.Pressed, "#library-up")
    @on(Button.Pressed, "#library-down")
    def move_entry(self, event: Button.Pressed) -> None:
        self.action_move(-1 if event.button.id == "library-up" else 1)

    def action_move(self, delta: int) -> None:
        index = self.query_one(OptionList).highlighted
        entries = list(self.library.entries)
        if index is None or not 0 <= index + delta < len(entries):
            return
        entries.insert(index + delta, entries.pop(index))
        try:
            self.library.save(tuple(entries))
        except (OSError, ValueError) as error:
            self.query_one("#library-info", Static).update(str(error))
            return
        self._show_entries(index + delta)
