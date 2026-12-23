import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    OptionList,
    RadioButton,
    RadioSet,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

from stg_layers.change_moves import MoveTarget
from stg_layers.errors import RepositoryError
from stg_layers.models import FileChange, FileConflict, FileStatus, Patch, PatchStatus, TreeItem
from stg_layers.settings import ViewSettings


class ViewSettingsDialog(ModalScreen[ViewSettings | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    ViewSettingsDialog { align: center middle; }
    #view-settings-dialog {
        width: 48;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }
    #view-settings-title { text-style: bold; }
    #view-settings-fields { height: auto; max-height: 45vh; margin: 1 0; }
    #display-order { width: 100%; height: auto; }
    #view-settings-actions { height: auto; align-horizontal: right; }
    """

    def __init__(self, settings: ViewSettings) -> None:
        super().__init__()
        self.settings = settings

    def compose(self) -> ComposeResult:
        with Vertical(id="view-settings-dialog"):
            yield Static("View Settings", id="view-settings-title")
            with VerticalScroll(id="view-settings-fields"):
                yield Static("Display order")
                yield RadioSet(
                    RadioButton(
                        "Newest first", value=self.settings.newest_first, id="newest-first"
                    ),
                    RadioButton(
                        "Oldest first", value=not self.settings.newest_first, id="oldest-first"
                    ),
                    id="display-order",
                )
                yield Checkbox(
                    "Show Hidden patches",
                    value=self.settings.show_hidden,
                    id="show-hidden",
                    compact=True,
                )
                yield Checkbox(
                    "Show Unapplied patches",
                    value=self.settings.show_unapplied,
                    id="show-unapplied",
                    compact=True,
                )
                yield Checkbox(
                    "Wrap lines in diff preview",
                    value=self.settings.word_wrap,
                    id="diff-word-wrap",
                    compact=True,
                )
                yield Checkbox(
                    "Show diff preview line numbers",
                    value=self.settings.show_diff_line_numbers,
                    id="show-diff-line-numbers",
                    compact=True,
                )
            with Horizontal(id="view-settings-actions"):
                yield Button("Cancel", id="cancel-view-settings")
                yield Button("Apply", id="apply-view-settings", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#display-order", RadioSet).focus()

    @on(Button.Pressed, "#cancel-view-settings")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#apply-view-settings")
    def apply_settings(self) -> None:
        newest_first = self.query_one("#newest-first", RadioButton).value
        word_wrap = self.query_one("#diff-word-wrap", Checkbox).value
        self.dismiss(
            ViewSettings(
                newest_first=newest_first,
                word_wrap=word_wrap,
                show_hidden=self.query_one("#show-hidden", Checkbox).value,
                show_unapplied=self.query_one("#show-unapplied", Checkbox).value,
                show_diff_line_numbers=self.query_one("#show-diff-line-numbers", Checkbox).value,
            )
        )


class RebaseDialog(ModalScreen[tuple[bool, bool] | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    RebaseDialog { align: center middle; }
    #rebase-dialog {
        width: 44;
        max-width: 95%;
        height: auto;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }
    #rebase-actions { height: auto; align-horizontal: right; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="rebase-dialog"):
            yield Static("Rebase patch stack")
            yield Checkbox("Fetch first", value=True, id="rebase-fetch")
            yield Checkbox("Detect merged patches", value=True, id="rebase-detect-merges")
            with Horizontal(id="rebase-actions"):
                yield Button("Cancel", id="cancel-rebase")
                yield Button("Rebase", id="confirm-rebase", variant="primary")

    @on(Button.Pressed, "#confirm-rebase")
    def confirm(self) -> None:
        self.dismiss(
            (
                self.query_one("#rebase-fetch", Checkbox).value,
                self.query_one("#rebase-detect-merges", Checkbox).value,
            )
        )

    @on(Button.Pressed, "#cancel-rebase")
    def action_cancel(self) -> None:
        self.dismiss(None)


class PatchMessageDialog(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    PatchMessageDialog {
        align: center middle;
    }

    #patch-dialog {
        width: 80%;
        height: 80%;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }

    #patch-message {
        height: 1fr;
    }

    #patch-dialog-actions {
        height: auto;
        align-horizontal: right;
    }
    """

    def __init__(self, message: str, *, submit_label: str = "Create") -> None:
        super().__init__()
        self.message = message
        self.submit_label = submit_label
        self.options: tuple[Checkbox, ...] = ()

    def compose(self) -> ComposeResult:
        with Vertical(id="patch-dialog"):
            yield Static(f"Edit the patch message, then select {self.submit_label}.")
            yield TextArea(self.message, id="patch-message", soft_wrap=True)
            yield from self.options
            with Horizontal(id="patch-dialog-actions"):
                yield Button("Cancel", id="cancel-patch")
                yield Button(self.submit_label, id="create-patch", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#patch-message", TextArea).focus()

    @on(Button.Pressed, "#create-patch")
    def create_patch(self) -> None:
        self.dismiss(self.query_one("#patch-message", TextArea).text)

    @on(Button.Pressed, "#cancel-patch")
    def cancel_patch(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class NewPatchDialog(PatchMessageDialog):
    def __init__(self, message: str, *, staged: bool, unstaged: bool) -> None:
        super().__init__(message)
        self.staged = Checkbox(
            "Include staged changes", value=staged, disabled=not staged, id="include-staged"
        )
        self.unstaged = Checkbox(
            "Include unstaged changes",
            value=unstaged and not staged,
            disabled=not unstaged,
            id="include-unstaged",
        )
        self.options = (self.staged, self.unstaged)

    def on_mount(self) -> None:
        self.query_one("#patch-message", TextArea).move_cursor((4, 0))


class DiffStatDialog(ModalScreen[None]):
    BINDINGS = [Binding("escape,enter", "close", "Close", show=False)]
    DEFAULT_CSS = """
    DiffStatDialog { align: center middle; }
    #diff-stat-dialog {
        width: 90;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }
    #diff-stat { height: auto; max-height: 50vh; margin: 1 0; }
    #diff-stat Static { width: auto; min-width: 100%; }
    #diff-stat-help { text-align: right; color: $text-muted; }
    """

    def __init__(self, title: str, files: tuple[FileChange, ...]) -> None:
        super().__init__()
        self.selection_title = title
        self.files = files

    def compose(self) -> ComposeResult:
        with Vertical(id="diff-stat-dialog"):
            yield Static(Text(f"Diff stat · {self.selection_title}", style="bold"))
            with VerticalScroll(id="diff-stat"):
                yield Static(self._summary())
            yield Static("Enter / Esc  Close", id="diff-stat-help")

    def _summary(self) -> Text:
        if not self.files:
            return Text("No changes.")
        rows = [
            (
                f"{file.source_path} → {file.target_path}"
                if file.status == FileStatus.RENAMED
                else file.path,
                file.insertions,
                file.deletions,
                file.status,
            )
            for file in self.files
        ]
        width = max(len(path) for path, *_ in rows)
        largest = max(added + removed for _, added, removed, _ in rows)
        tally_width = len(str(largest)) + 1  # Include the sign.
        scale = max(1, (largest + 29) // 30)
        result = Text(no_wrap=True)
        for path, added, removed, status in rows:
            result.append(f"{path:<{width}} | ")
            if status == FileStatus.BINARY:
                result.append("Bin")
            else:
                result.append(f"+{added}".rjust(tally_width) + " ", style="#98c379")
                result.append(f"-{removed}".rjust(tally_width) + " ", style="#e06c75")
                result.append("+" * ((added + scale - 1) // scale), style="#98c379")
                result.append("-" * ((removed + scale - 1) // scale), style="#e06c75")
            result.append("\n")
        additions = sum(row[1] for row in rows)
        deletions = sum(row[2] for row in rows)
        result.append(
            f"{len(rows)} file{'s' if len(rows) != 1 else ''} changed, "
            f"{additions} insertion{'s' if additions != 1 else ''}(+), "
            f"{deletions} deletion{'s' if deletions != 1 else ''}(-)",
            style="bold",
        )
        return result

    def action_close(self) -> None:
        self.dismiss()


class DeleteConfirmationDialog(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    DeleteConfirmationDialog { align: center middle; }
    #delete-dialog {
        width: 90;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: round $warning;
        background: $surface;
        padding: 1 2;
    }
    #delete-actions { height: auto; align-horizontal: right; }
    #delete-stat { height: auto; max-height: 50vh; margin: 1 0; }
    #delete-stat Static { width: auto; min-width: 100%; }
    """

    def __init__(self, prompt: str, details: str, confirm_label: str = "OK") -> None:
        super().__init__()
        self.prompt = prompt
        self.details = details
        self.confirm_label = confirm_label

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-dialog"):
            yield Static(Text(self.prompt))
            with VerticalScroll(id="delete-stat"):
                yield Static(Text(self.details, no_wrap=True))
            with Horizontal(id="delete-actions"):
                yield Button("Cancel", id="cancel-delete")
                yield Button(self.confirm_label, id="confirm-delete", variant="error")

    def on_mount(self) -> None:
        self.query_one("#cancel-delete", Button).focus()

    @on(Button.Pressed, "#cancel-delete")
    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm-delete")
    def confirm(self) -> None:
        self.dismiss(True)


class DeletePatchDialog(DeleteConfirmationDialog):
    def __init__(self, patch_name: str, *, diffstat: str = "") -> None:
        super().__init__(f"Delete patch {patch_name}?", diffstat or "No changes.")


class DiscardChangesDialog(DeleteConfirmationDialog):
    def __init__(
        self, patch_name: str, *, diffstat: str = "", source: str | None = "unstaged"
    ) -> None:
        super().__init__(
            f"Discard {source or 'unstaged'} changes in {patch_name}?\n"
            "This cannot be undone. Other changes will be kept.",
            diffstat or "No changes.",
            "Discard",
        )


class ConflictDialog(ModalScreen[str | None]):
    POLL_INTERVAL = 2.0
    BINDINGS = [
        Binding("escape", "quit", "Quit", show=False),
        Binding("q", "quit", "Quit", show=False),
    ]
    DEFAULT_CSS = """
    ConflictDialog {
        align: center middle;
    }

    #conflict-dialog {
        width: 72;
        max-width: 95%;
        height: auto;
        border: round $error;
        background: $surface;
        padding: 1 2;
    }

    #conflict-description {
        height: auto;
        padding-bottom: 1;
    }

    #conflict-file-list { height: auto; }
    #conflicting-files { height: auto; max-height: 30vh; margin-bottom: 1; }
    #conflict-actions {
        height: auto;
        align-horizontal: right;
    }
    """

    def __init__(
        self,
        *,
        operation_failed: bool,
        load_conflicting_files: Callable[[], tuple[FileConflict, ...]],
        conflicting_files: tuple[FileConflict, ...] = (),
        stash_reference: str | None = None,
        stash_restore_conflict: bool = False,
    ) -> None:
        super().__init__()
        self.operation_failed = operation_failed
        self._load_conflicting_files = load_conflicting_files
        self._conflicting_files = {file.path: file for file in conflicting_files}
        self._unresolved_paths = set(self._conflicting_files)
        self.stash_reference = stash_reference
        self.stash_restore_conflict = stash_restore_conflict

    def compose(self) -> ComposeResult:
        if self.stash_restore_conflict:
            description = (
                "Restoring your saved local changes conflicted. Undo rolls back the stack "
                "operation when applicable and retries restoring those changes. Resolve the "
                "conflicts in another terminal, then choose Refresh."
            )
        elif self.operation_failed:
            description = (
                "The patch stack operation caused merge conflicts. Undo uses "
                "`stg undo --hard` to restore the previous stack and discard the conflicted state. "
                "Choose Refresh after resolving the conflict in another terminal."
            )
        else:
            description = (
                "This repository has unresolved merge conflicts. StGit Layers is locked "
                "until they are resolved in another terminal. Refresh to check again, "
                "or quit to return to the terminal."
            )
        if self.stash_reference is not None:
            description += (
                f" Your local changes are safely saved in Git stash "
                f"{self.stash_reference}; Quit leaves that stash intact."
            )
        with Vertical(id="conflict-dialog"):
            yield Static("Repository conflict", classes="error")
            yield Static(description, id="conflict-description")
            file_list = Vertical(id="conflict-file-list")
            file_list.display = bool(self._conflicting_files)
            with file_list:
                yield Static("Conflicting files")
                with VerticalScroll(id="conflicting-files"):
                    yield Static(self._conflict_listing(), id="conflict-listing")
            with Horizontal(id="conflict-actions"):
                if self.operation_failed:
                    yield Button("Undo", id="undo-conflict", variant="warning")
                yield Button("Quit", id="quit-conflict")
                yield Button("Refresh", id="refresh-conflict", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#refresh-conflict", Button).focus()
        self.set_interval(self.POLL_INTERVAL, self._poll_conflicts)

    def _conflict_listing(self) -> Text:
        listing = Text()
        for path, file in self._conflicting_files.items():
            if listing:
                listing.append("\n")
            if path not in self._unresolved_paths:
                listing.append("✓ ", style="green")
            listing.append(f"{file.kind}: {path}")
        return listing

    async def _poll_conflicts(self) -> None:
        try:
            conflicts = await asyncio.to_thread(self._load_conflicting_files)
        except RepositoryError:
            return
        unresolved = {file.path: file for file in conflicts}
        if unresolved.keys() == self._unresolved_paths and all(
            self._conflicting_files[path] == file for path, file in unresolved.items()
        ):
            return
        self._conflicting_files.update(unresolved)
        self._unresolved_paths = set(unresolved)
        self.query_one("#conflict-file-list", Vertical).display = bool(self._conflicting_files)
        self.query_one("#conflict-listing", Static).update(self._conflict_listing())

    @on(Button.Pressed, "#undo-conflict")
    def undo_reorder(self) -> None:
        self.dismiss("undo")

    @on(Button.Pressed, "#refresh-conflict")
    def refresh_repository(self) -> None:
        self.dismiss("refresh")

    @on(Button.Pressed, "#quit-conflict")
    def quit_to_terminal(self) -> None:
        self.dismiss("quit")

    def action_quit(self) -> None:
        self.dismiss("quit")


class MoveTargetDialog(ModalScreen[MoveTarget | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    MoveTargetDialog { align: center middle; }
    #move-dialog {
        width: 110;
        max-width: 95%;
        height: auto;
        max-height: 85%;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }
    #move-targets { height: auto; max-height: 60vh; margin: 1 0; }
    #move-actions { height: auto; align-horizontal: right; }
    """

    def __init__(
        self,
        description: str,
        targets: tuple[MoveTarget, ...],
        *,
        source: MoveTarget,
        patches: tuple[Patch, ...],
    ) -> None:
        super().__init__()
        self.description = description
        self.targets = targets
        self.source = source
        self.patch_labels = {patch.name: TreeItem.for_patch(patch)[1] for patch in patches}
        # Patches arrive oldest first, regardless of the tree's display order.
        visible = [MoveTarget(patch_name=p.name) for p in patches if p.status != PatchStatus.HIDDEN]
        if source in visible:
            index = visible.index(source)
            self.default_target = visible[index - 1] if index else next(iter(visible[1:]), None)
        else:
            self.default_target = next(
                (MoveTarget(patch_name=p.name) for p in patches if p.status == PatchStatus.CURRENT),
                None,
            )

    def compose(self) -> ComposeResult:
        with Vertical(id="move-dialog"):
            yield Static(Text(f"Move {self.description} to:"))
            yield OptionList(
                *(
                    Option(
                        self.patch_labels.get(target.patch_name or "", Text(target.label)),
                        disabled=target == self.source,
                    )
                    for target in self.targets
                ),
                id="move-targets",
            )
            with Horizontal(id="move-actions"):
                yield Button("Cancel", id="cancel-move")
                yield Button(
                    "Move", id="confirm-move", variant="primary", disabled=not self.targets
                )

    def on_mount(self) -> None:
        options = self.query_one("#move-targets", OptionList)
        if self.default_target in self.targets:
            options.highlighted = self.targets.index(self.default_target)
        else:
            options.highlighted = next(
                (i for i, target in enumerate(self.targets) if target != self.source), None
            )
        options.focus()

    @on(OptionList.OptionSelected, "#move-targets")
    def select_target(self) -> None:
        self.query_one("#confirm-move", Button).focus()

    @on(Button.Pressed, "#cancel-move")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#confirm-move")
    def confirm(self) -> None:
        index = self.query_one("#move-targets", OptionList).highlighted
        if index is not None and self.targets[index] != self.source:
            self.dismiss(self.targets[index])


@dataclass(frozen=True)
class StashOptions:
    message: str | None
    staged: bool
    include_untracked: bool
    keep_index: bool


class StashDialog(ModalScreen[StashOptions | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    StashDialog { align: center middle; }
    #stash-dialog {
        width: 68; max-width: 95%; height: auto; max-height: 95%;
        border: round $primary; background: $surface; padding: 1 2;
    }
    #stash-actions { height: auto; align-horizontal: right; }
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="stash-dialog", can_focus=False):
            yield Static("Stash changes")
            yield Input(placeholder="Optional message", id="stash-message")
            yield Checkbox("Staged changes only", id="stash-staged")
            yield Checkbox("Include untracked files", value=True, id="stash-untracked")
            yield Checkbox("Keep staged changes in the index", id="stash-keep-index")
            with Horizontal(id="stash-actions"):
                yield Button("Cancel", id="cancel-stash")
                yield Button("Stash", id="confirm-stash", variant="primary")

    @on(Checkbox.Changed, "#stash-staged")
    def staged_changed(self, event: Checkbox.Changed) -> None:
        for selector in ("#stash-untracked", "#stash-keep-index"):
            self.query_one(selector, Checkbox).disabled = event.value

    @on(Button.Pressed, "#confirm-stash")
    def confirm(self) -> None:
        staged = self.query_one("#stash-staged", Checkbox).value
        self.dismiss(
            StashOptions(
                self.query_one("#stash-message", Input).value.strip() or None,
                staged,
                not staged and self.query_one("#stash-untracked", Checkbox).value,
                not staged and self.query_one("#stash-keep-index", Checkbox).value,
            )
        )

    @on(Button.Pressed, "#cancel-stash")
    def action_cancel(self) -> None:
        self.dismiss(None)
