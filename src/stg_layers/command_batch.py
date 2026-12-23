"""Choose the cells and stopping rules for one matrix run."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, RadioButton, RadioSet, Static

if TYPE_CHECKING:
    from stg_layers.command_matrix import Cell


@dataclass(frozen=True)
class RunPlan:
    cells: tuple[Cell, ...]
    continue_on_failure: bool = False


class BatchDialog(ModalScreen[RunPlan | None]):
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+enter", "submit", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    BatchDialog { align: center middle; }
    #batch-dialog {
        width: 72; max-width: 95%; height: auto; max-height: 95%;
        border: round $primary; background: $surface; padding: 0 1;
    }
    #batch-options { height: auto; max-height: 55vh; }
    #batch-options RadioSet { width: 100%; height: auto; }
    #batch-summary { color: $accent; }
    #batch-dialog Horizontal { height: auto; align-horizontal: right; }
    """

    def __init__(self, selected: Cell, cells: tuple[Cell, ...], marked: tuple[Cell, ...]) -> None:
        super().__init__()
        self.selected = selected
        self.cells = cells
        self.marked = marked
        self.base_only = all(cell.layer.name is None for cell in cells)

    def compose(self) -> ComposeResult:
        with Vertical(id="batch-dialog"):
            yield Static("Run commands · oldest patch first")
            with VerticalScroll(id="batch-options"):
                with RadioSet():
                    if self.marked:
                        yield RadioButton("Marked rectangle", value=True, id="batch-range")
                    row = self.selected.layer
                    yield RadioButton(
                        Text(f"Row · {row.name or 'Stack base'}"),
                        value=not self.marked and row.runnable,
                        disabled=not row.runnable,
                        id="batch-row",
                    )
                    yield RadioButton(
                        Text(f"Column · {self.selected.command.name}"),
                        value=not self.marked and not row.runnable,
                        id="batch-column",
                    )
                    yield RadioButton("All commands on all applied patches", id="batch-all")
                yield Checkbox(
                    "Include stack base", value=self.base_only, id="batch-base", compact=True
                )
                yield Checkbox("Skip current passes", id="batch-skip", compact=True)
                yield Checkbox("Continue after clean failures", id="batch-continue", compact=True)
            yield Static(id="batch-summary", markup=False)
            with Horizontal():
                yield Button("Cancel", id="batch-cancel")
                yield Button("Run batch", id="batch-run", variant="primary")

    def _scope(self) -> str | None:
        button = self.query_one(RadioSet).pressed_button
        return button.id if button else None

    def _plan(self) -> RunPlan:
        scope = self._scope()
        if scope == "batch-range":
            cells = self.marked
        elif scope == "batch-row":
            cells = tuple(c for c in self.cells if c.layer == self.selected.layer)
        else:
            base = self.query_one("#batch-base", Checkbox).value
            cells = tuple(
                c
                for c in self.cells
                if (base or c.layer.name is not None)
                and (scope == "batch-all" or c.command == self.selected.command)
            )
        if self.query_one("#batch-skip", Checkbox).value:
            cells = tuple(c for c in cells if not c.current_pass)
        return RunPlan(cells, self.query_one("#batch-continue", Checkbox).value)

    def on_mount(self) -> None:
        self.query_one(RadioSet).focus()
        self._update_summary()

    @on(RadioSet.Changed)
    @on(Checkbox.Changed)
    def _update_summary(self) -> None:
        self.query_one("#batch-base", Checkbox).disabled = self.base_only or self._scope() not in (
            "batch-column",
            "batch-all",
        )
        plan = self._plan()
        positions = len({cell.layer for cell in plan.cells})
        count = len(plan.cells)
        runs = "run" if count == 1 else "runs"
        layers = "position" if positions == 1 else "positions"
        message = f"{count} {runs} across {positions} stack {layers}"
        self.query_one("#batch-summary", Static).update(
            message if plan.cells else "Nothing to run."
        )
        self.query_one("#batch-run", Button).disabled = not plan.cells

    @on(Button.Pressed, "#batch-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#batch-run")
    def action_submit(self) -> None:
        plan = self._plan()
        if plan.cells:
            self.dismiss(plan)
