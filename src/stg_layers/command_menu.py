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
    action: str
    enabled: bool = True


class CommandMenu(ModalScreen[str | None]):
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

    def compose(self) -> ComposeResult:
        with Vertical(id="command-menu"):
            yield Static(self.menu_title, id="command-menu-title", markup=False)
            yield OptionList(
                *(
                    Option(
                        Text.assemble((command.key, "bold"), "  ", command.label),
                        disabled=not command.enabled,
                    )
                    for command in self.commands
                ),
                id="command-options",
            )
            yield Static("Esc Close", id="command-menu-help", markup=False)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_key(self, event: events.Key) -> None:
        for command in self.commands:
            if event.character == command.key:
                event.stop()
                if command.enabled:
                    self.dismiss(command.action)
                return

    @on(OptionList.OptionSelected)
    def _select_option(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.commands[event.option_index].action)

    def action_cancel(self) -> None:
        self.dismiss(None)
