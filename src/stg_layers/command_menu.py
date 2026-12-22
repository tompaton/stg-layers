from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option


@dataclass(frozen=True)
class MenuCommand:
    key: str
    label: str
    execute: Callable[[], Awaitable[None]] | None = None
    enabled: bool = True
    children: tuple["MenuCommand", ...] = ()


class CommandMenu(ModalScreen[MenuCommand | None]):
    """A temporary menu with mnemonic keys and arrow-key navigation."""

    BINDINGS = [Binding("escape", "cancel", "Close", show=False)]
    DEFAULT_CSS = """
    CommandMenu { align: center bottom; }
    #command-menu {
        width: 54;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
        margin-bottom: 1;
    }
    #command-menu-title { text-style: bold; }
    #command-options { height: auto; max-height: 65vh; }
    #command-menu-help { text-align: right; color: $text-muted; }
    """

    def __init__(self, title: str, commands: tuple[MenuCommand, ...]) -> None:
        super().__init__()
        self.menu_title = title
        self.commands = commands
        self._parents: list[tuple[str, tuple[MenuCommand, ...], int | None]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="command-menu"):
            yield Static(self.menu_title, id="command-menu-title", markup=False)
            yield OptionList(*self._options(), id="command-options")
            yield Static("Esc Close", id="command-menu-help", markup=False)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def _options(self) -> list[Option]:
        return [
            Option(
                Text.assemble((command.key, "bold"), "  ", command.label),
                disabled=not command.enabled,
            )
            for command in self.commands
        ]

    def on_key(self, event: events.Key) -> None:
        for index, command in enumerate(self.commands):
            if event.character == command.key:
                event.stop()
                self._activate(index)
                return

    @on(OptionList.OptionSelected)
    def _select_option(self, event: OptionList.OptionSelected) -> None:
        self._activate(event.option_index)

    def _activate(self, index: int) -> None:
        command = self.commands[index]
        if not command.enabled:
            return
        if not command.children:
            self.dismiss(command)
            return
        self._parents.append((self.menu_title, self.commands, index))
        self._show_level(command.label, command.children)

    def _show_level(
        self, title: str, commands: tuple[MenuCommand, ...], highlighted: int | None = None
    ) -> None:
        self.menu_title = title
        self.commands = commands
        options = self.query_one(OptionList)
        options.set_options(self._options())
        options.highlighted = (
            highlighted
            if highlighted is not None
            else next((index for index, command in enumerate(commands) if command.enabled), None)
        )
        self.query_one("#command-menu-title", Static).update(title)
        self.query_one("#command-menu-help", Static).update(
            "Esc Back" if self._parents else "Esc Close"
        )

    def action_cancel(self) -> None:
        if self._parents:
            self._show_level(*self._parents.pop())
        else:
            self.dismiss(None)
