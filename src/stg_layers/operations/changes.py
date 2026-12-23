"""Operations on working changes and move targets."""

import asyncio
from typing import TYPE_CHECKING, ClassVar

from stg_layers.change_moves import ChangeSelection, MoveTarget
from stg_layers.dialogs import DiscardChangesDialog, MoveTargetDialog, PatchMessageDialog
from stg_layers.models import TreeItem
from stg_layers.mover import MoveController, MoveSource
from stg_layers.tree_walker import capture_move_source

from .base import PreviewOperation, SelectionOperation

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


async def move_change(
    app: StgLayersApp,
    item: TreeItem | None,
    *,
    toward_newer: bool,
    advance_selection: bool = False,
    lines_only: bool = False,
) -> None:
    node = app.patch_tree.cursor_node
    if node is None or item is None:
        return
    if lines_only and not (item.is_working_change or item.is_patch or item.is_patch_change):
        return
    async with app._handle_repository_conflict_error():
        line_selection = app.diff_view.selected_lines(item) if lines_only else None
        if not await app._ensure_repository_ready():
            return
        source = capture_move_source(node, item, lines=line_selection, advance=advance_selection)
        direction = "up" if toward_newer == app.newest_first else "down"
        app._show_status(f"Moving {source.description} {direction}...")
        mover = MoveController(app.repository, app.patches)
        result = await mover.move(source, toward_newer=toward_newer)
        await app._reload_after_move(result)


class MoveTargetOperation(SelectionOperation):
    key, label = "m", "Move to…"
    lines_only: ClassVar[bool]

    async def execute(self, item: TreeItem) -> None:
        node = self.app.patch_tree.cursor_node
        if node is None:
            return
        if not (item.change_area or item.patch_name):
            return
        async with self.app._handle_repository_conflict_error():
            lines = self.app.diff_view.selected_lines(item) if self.lines_only else None
            source = capture_move_source(node, item, lines=lines)
            if not await self.app._ensure_repository_ready():
                return
            mover = MoveController(self.app.repository, self.app._require_loaded_patches())
            selection = mover.target_selection(source)
            targets = mover.move_targets(newest_first=self.app.newest_first)
            self.app.push_screen(
                MoveTargetDialog(
                    f"selected lines of {lines.path}" if lines else item.title,
                    targets,
                    source=selection.source,
                    patches=mover.patches,
                ),
                lambda target: self._on_move_target(selection, target),
            )

    def _on_move_target(self, selection: ChangeSelection, target: MoveTarget | None) -> None:
        if target is not None:
            self.app.run_worker(self._prepare_target_move(selection, target), exclusive=True)

    async def _prepare_target_move(self, selection: ChangeSelection, target: MoveTarget) -> None:
        if not selection.whole_patch or target.patch_name is None:
            await self._move_to_target(selection, target)
            return
        if not await self.app._ensure_repository_ready():
            return
        async with self.app._handle_repository_conflict_error():
            template = await asyncio.to_thread(
                self.app.repository.stg.squash_message_template,
                selection.source.patch_name or "",
                target.patch_name,
            )
            self.app.push_screen(
                PatchMessageDialog(template, submit_label="Update"),
                lambda message: self._on_squash_message(selection, target, message),
            )

    def _on_squash_message(
        self, selection: ChangeSelection, target: MoveTarget, message: str | None
    ) -> None:
        if message is not None:
            self.app.run_worker(
                self._move_to_target(selection, target, message=message), exclusive=True
            )

    async def _move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> None:
        if not await self.app._ensure_repository_ready():
            return
        async with self.app._handle_repository_conflict_error():
            self.app._show_status(f"Moving {selection.description} to {target.description}...")
            mover = MoveController(self.app.repository, self.app.patches)
            result = await mover.move_to_target(selection, target, message=message)
            await self.app._reload_after_move(result)


class MoveTo(MoveTargetOperation):
    lines_only = False

    def is_applicable(self, item: TreeItem) -> bool:
        return item.commit_id is None and (
            item.is_patch or item.is_file_or_hunk or item.is_change_group
        )


class MoveLinesTo(PreviewOperation, MoveTargetOperation):
    lines_only = True


class Stage(SelectionOperation):
    key = "a"

    def is_applicable(self, item: TreeItem) -> bool:
        return item.change_area is not None

    def label_for(self, item: TreeItem) -> str:
        return "Unstage" if item.is_staged else "Stage"

    async def execute(self, item: TreeItem) -> None:
        await move_change(self.app, item, toward_newer=item.is_staged, advance_selection=True)


class StagePreview(Stage):
    def is_applicable(self, item: TreeItem) -> bool:
        return super().is_applicable(item) and item.is_file_or_hunk


class DiscardChanges(SelectionOperation):
    key, label = "d", "Discard unstaged changes…"

    def is_applicable(self, item: TreeItem) -> bool:
        return item.is_unstaged

    async def execute(self, item: TreeItem) -> None:
        node = self.app.patch_tree.cursor_node
        if node is None:
            return
        if not await self.app._ensure_repository_ready():
            return
        async with self.app._handle_repository_conflict_error():
            source = capture_move_source(node, item, advance=True)

            def confirmed(result: bool | None) -> None:
                if result:
                    self.app.run_worker(self._discard_changes(source), exclusive=True)

            diffstat = await asyncio.to_thread(
                self.app.repository.git.unstaged_diffstat,
                source.paths,
                hunk_diff=item.diff_text if item.is_hunk else None,
            )
            self.app.push_screen(DiscardChangesDialog(item.title, diffstat=diffstat), confirmed)

    async def _discard_changes(self, source: MoveSource) -> None:
        if not await self.app._ensure_repository_ready():
            return
        async with self.app._handle_repository_conflict_error():
            self.app._show_status(f"Discarding {source.description}...")
            mover = MoveController(self.app.repository, self.app.patches)
            result = await mover.discard(source)
            await self.app._reload_after_move(result)
