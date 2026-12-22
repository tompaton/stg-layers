"""Preview navigation, statistics and selected-line operations."""

import asyncio
from functools import cached_property
from typing import ClassVar

from stg_layers.command_menu import MenuCommand
from stg_layers.dialogs import DiffStatDialog, DiscardChangesDialog
from stg_layers.models import TreeItem
from stg_layers.mover import MoveController
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.tree_walker import selected_changes

from .base import MenuEntry, PreviewOperation, SelectionOperation, commands, supports_lines
from .changes import move_change


class ToggleFileView(SelectionOperation):
    key = "f"

    def is_applicable(self, item: TreeItem) -> bool:
        return self.app.file_view.display or (item.commit_id is None and item.is_file_or_hunk)

    def label_for(self, item: TreeItem) -> str:
        return "Patch Preview" if self.app.file_view.display else "File View"

    async def execute(self, item: TreeItem) -> None:
        self.app.active_preview.toggle_view()


class DiffStat(SelectionOperation):
    key, label = "s", "Diff stat…"

    def is_applicable(self, item: TreeItem) -> bool:
        return item.is_commit or item.is_patch or item.is_file_group or item.is_file_or_hunk

    async def execute(self, item: TreeItem) -> None:
        node = self.app.patch_tree.cursor_node
        if node is None:
            return
        if item.is_commit:
            worker = self.app._request_commit_details(item)
            if worker is not None:
                await worker.wait()
            if item.commit_id not in self.app._commit_details:
                return
        self.app.push_screen(DiffStatDialog(item.title, selected_changes(node)))


class LineOperation(PreviewOperation):
    toward_newer: ClassVar[bool]

    def is_enabled(self, item: TreeItem) -> bool:
        mover = MoveController(self.app.repository, self.app.patches)
        return mover.line_transfer_directions(item)[self.toward_newer]

    async def execute(self, item: TreeItem) -> None:
        await move_change(self.app, item, toward_newer=self.toward_newer, lines_only=True)


class MoveOlder(LineOperation):
    key = "s"
    toward_newer = False

    def label_for(self, item: TreeItem) -> str:
        if item.is_unstaged:
            return "Stage lines"
        if item.is_staged:
            return "Move lines into current patch"
        return "Move lines to older patch"


class MoveNewer(LineOperation):
    key = "d"
    toward_newer = True

    def is_applicable(self, item: TreeItem) -> bool:
        return super().is_applicable(item) and not item.is_unstaged

    def label_for(self, item: TreeItem) -> str:
        if item.is_staged:
            return "Unstage lines"
        current = MoveController(self.app.repository, self.app.patches).current_patch
        if current and current.name == item.patch_name:
            return "Move lines into staged changes"
        return "Move lines to newer patch"


class MoveLines(MenuEntry[TreeItem]):
    key, label = "l", "Move lines…"

    def is_applicable(self, item: TreeItem) -> bool:
        return supports_lines(item)

    @cached_property
    def children(self) -> tuple[MenuCommand, ...]:
        item = self.app._shown_item
        if item is None or not self.app.diff_view.has_selected_lines(item):
            return ()
        return commands((MoveOlder, MoveNewer), self.app, item)

    def is_enabled(self, item: TreeItem) -> bool:
        return any(child.enabled for child in self.children)

    def command(self, item: TreeItem) -> MenuCommand:
        return MenuCommand(
            self.key, self.label, enabled=self.is_enabled(item), children=self.children
        )


class DiscardLines(PreviewOperation):
    key, label = "d", "Discard selected lines…"

    def is_enabled(self, item: TreeItem) -> bool:
        shown = self.binding_item()
        return shown is not None and self.app.diff_view.has_selected_lines(shown)

    def check_binding(self) -> bool:
        # Let Delete explain invalid line ranges. The menu greys them out instead.
        item = self.binding_item()
        return item is not None and self.is_applicable(item)

    async def execute(self, item: TreeItem) -> None:
        if not (item.is_working_change or item.is_patch or item.is_patch_change):
            return
        async with self.app._handle_repository_conflict_error():
            selection = self.app.diff_view.selected_lines(item)
            if not await self.app._ensure_repository_ready():
                return

            def confirmed(result: bool | None) -> None:
                if result:
                    self.app.run_worker(self._discard_lines(item, selection), exclusive=True)
                else:
                    self.app._show_status("Discard cancelled.")

            diffstat = await asyncio.to_thread(
                self.app.repository.discarded_lines_diffstat,
                selection,
                staged=item.is_staged,
                patch_name=item.patch_name,
            )
            self.app.push_screen(
                DiscardChangesDialog(
                    f"selected lines of {selection.path}",
                    diffstat=diffstat,
                    source=f"patch {item.patch_name}" if item.patch_name else item.change_area,
                ),
                confirmed,
            )

    async def _discard_lines(self, item: TreeItem, selection: HunkLineSelection) -> None:
        if not await self.app._ensure_repository_ready():
            return
        async with self.app._handle_repository_conflict_error():
            self.app._show_status(f"Discarding {item.describe(selected_lines=True)}...")
            mover = MoveController(self.app.repository, self.app.patches)
            result = await mover.discard_lines(item, selection)
            await self.app._reload_after_move(result)
