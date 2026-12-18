"""Coordinate moves of a captured tree selection and choose what to select afterwards."""

import asyncio
from dataclasses import dataclass
from typing import Protocol

from stg_layers.change_moves import ChangeSelection, MoveTarget
from stg_layers.models import Patch, PatchStatus, TreeItem
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.repository import PatchChangeMoveResult, PatchMoveResult


class MoveRepository(Protocol):
    def stage_files(self, paths: tuple[str, ...]) -> None: ...

    def unstage_files(self, paths: tuple[str, ...]) -> None: ...

    def refresh_staged_files_to_current_patch(self, paths: tuple[str, ...]) -> None: ...

    def spill_current_patch_files(self, paths: tuple[str, ...]) -> None: ...

    def move_patch_lines(
        self, patch_name: str, selection: HunkLineSelection, *, toward_newer: bool
    ) -> tuple[PatchChangeMoveResult, str | None]: ...

    def move_patch_changes(
        self, patch_name: str, paths: tuple[str, ...], *, toward_newer: bool
    ) -> tuple[PatchChangeMoveResult, str | None]: ...

    def refresh_staged_hunk_to_current_patch(self, path: str, hunk_diff: str) -> None: ...

    def refresh_staged_lines_to_current_patch(self, selection: HunkLineSelection) -> None: ...

    def move_current_patch_lines_to_staged(self, selection: HunkLineSelection) -> None: ...

    def spill_current_patch_hunk(self, path: str, hunk_diff: str) -> None: ...

    def discard_files(self, paths: tuple[str, ...]) -> None: ...

    def discard_hunk(self, path: str, hunk_diff: str) -> None: ...

    def move_selected_lines(self, selection: HunkLineSelection, *, stage: bool) -> None: ...

    def discard_selected_lines(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> None: ...

    def stage_hunk(self, path: str, hunk_index: int) -> None: ...

    def unstage_hunk(self, path: str, hunk_index: int) -> None: ...

    def move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> None: ...

    def move_patch_one_step(
        self,
        patch_name: str,
        *,
        toward_newer: bool,
    ) -> PatchMoveResult: ...

    def move_patch_change(
        self,
        patch_name: str,
        path: str,
        *,
        toward_newer: bool,
        hunk_diff: str | None = None,
    ) -> tuple[PatchChangeMoveResult, str | None]: ...


class MoveNotPerformed(Exception):
    """A move that should leave the tree alone, optionally with a status message."""


@dataclass(frozen=True)
class MoveResult:
    selection: TreeItem
    summary: str
    expansion_fallback_path: str | None = None


@dataclass(frozen=True)
class MoveSource:
    """The selected changes and optional next item in the source group."""

    item: TreeItem
    paths: tuple[str, ...]
    lines: HunkLineSelection | None = None
    next_item: TreeItem | None = None

    @property
    def description(self) -> str:
        return self.item.describe(selected_lines=self.lines is not None)

    def completed(self, destination: TreeItem, summary: str) -> MoveResult:
        # Line moves stay at the source. Enter advances within the source group.
        selection = self.item.as_selection() if self.lines else self.next_item or destination
        path = self.item.file_path if selection.file_path == self.item.file_path else None
        return MoveResult(selection, summary, path)


@dataclass(frozen=True)
class MoveController:
    """Dispatch moves against one stack snapshot without retaining UI state."""

    repository: MoveRepository
    patches: tuple[Patch, ...]

    @property
    def current_patch(self) -> Patch | None:
        return next((p for p in self.patches if p.status == PatchStatus.CURRENT), None)

    def get_patch(self, name: str | None) -> Patch | None:
        return next((p for p in self.patches if p.name == name), None)

    def line_transfer_directions(self, item: TreeItem) -> tuple[bool, bool]:
        if not (item.is_patch or item.is_file_or_hunk):
            return False, False
        if item.is_unstaged:
            return True, False
        if item.is_staged:
            return self.current_patch is not None, True
        patches = self.patches
        for index, patch in enumerate(patches):
            if patch.name == item.patch_name and patch.is_applied:
                return (
                    index > 0 and patches[index - 1].is_applied,
                    patch.status == PatchStatus.CURRENT
                    or (index + 1 < len(patches) and patches[index + 1].is_applied),
                )
        return False, False

    async def move(self, source: MoveSource, *, toward_newer: bool) -> MoveResult:
        item = source.item
        if item.is_patch and source.lines is None:
            return await self._reorder_selected_patch(item, toward_newer=toward_newer)
        if item.is_unstaged:
            if toward_newer:
                raise MoveNotPerformed(
                    "Unstaged changes are at the edge." if item.is_file_group else ""
                )
            return await self._move_changes_between_areas(source)
        if item.is_staged:
            if toward_newer:
                return await self._move_changes_between_areas(source)
            return await self._move_staged_changes_to_current_patch(source)
        if item.patch_name is not None:
            current = self.current_patch
            if toward_newer and current and item.patch_name == current.name:
                return await self._spill_current_patch_changes(source)
            return await self._move_patch_changes(source, toward_newer=toward_newer)
        raise MoveNotPerformed()

    async def _reorder_selected_patch(self, item: TreeItem, *, toward_newer: bool) -> MoveResult:
        patch_name = item.require_patch_name()

        direction = "toward newer patches" if toward_newer else "toward older patches"
        result = await asyncio.to_thread(
            self.repository.move_patch_one_step,
            patch_name,
            toward_newer=toward_newer,
        )

        if result == PatchMoveResult.STACK_EDGE:
            position = "top" if toward_newer else "bottom"
            raise MoveNotPerformed(f"Patch {patch_name} is already at the {position} of the stack.")
        elif result == PatchMoveResult.APPLICATION_BOUNDARY:
            raise MoveNotPerformed(
                "Patches cannot be reordered across the applied/unapplied boundary."
            )
        return MoveResult(item.as_selection(), f"Moved {item.describe()} one position {direction}.")

    async def _move_patch_changes(
        self,
        source: MoveSource,
        *,
        toward_newer: bool,
    ) -> MoveResult:
        item, line_selection = source.item, source.lines
        source_patch = self.get_patch(item.patch_name)
        if source_patch is None:
            raise MoveNotPerformed()
        patch_name = source_patch.name
        if line_selection is not None:
            result, moved_to = await asyncio.to_thread(
                self.repository.move_patch_lines,
                patch_name,
                line_selection,
                toward_newer=toward_newer,
            )
        elif item.is_hunk:
            result, moved_to = await asyncio.to_thread(
                self.repository.move_patch_change,
                patch_name,
                item.require_file_path(),
                toward_newer=toward_newer,
                hunk_diff=item.diff_text,
            )
        else:
            result, moved_to = await asyncio.to_thread(
                self.repository.move_patch_changes,
                patch_name,
                source.paths,
                toward_newer=toward_newer,
            )
        if result == PatchChangeMoveResult.STACK_EDGE:
            raise MoveNotPerformed(f"Patch {patch_name} is at the edge of the stack.")
        if result == PatchChangeMoveResult.APPLICATION_BOUNDARY:
            raise MoveNotPerformed("Changes can only be moved between adjacent applied patches.")
        if result == PatchChangeMoveResult.SOURCE_NOT_APPLIED:
            raise MoveNotPerformed("Changes can only be moved from applied patches.")
        if moved_to is None:
            raise MoveNotPerformed(f"Could not determine the destination patch for {item.title}.")
        return source.completed(
            item.as_selection(patch_name=moved_to),
            f"Moved {source.description} to patch {moved_to}.",
        )

    async def _move_changes_between_areas(self, source: MoveSource) -> MoveResult:
        item = source.item
        stage = item.is_unstaged
        if source.lines is not None:
            await asyncio.to_thread(self.repository.move_selected_lines, source.lines, stage=stage)
        elif item.hunk_index is None:
            operation = self.repository.stage_files if stage else self.repository.unstage_files
            await asyncio.to_thread(operation, source.paths)
        else:
            operation = self.repository.stage_hunk if stage else self.repository.unstage_hunk
            await asyncio.to_thread(operation, item.require_file_path(), item.hunk_index)

        verb = "Staged" if stage else "Unstaged"
        description = "all changes" if item.is_change_group else source.description
        return source.completed(
            item.as_selection(change_area="staged" if stage else "unstaged"),
            f"{verb} {description}.",
        )

    async def _move_staged_changes_to_current_patch(self, source: MoveSource) -> MoveResult:
        item, line_selection = source.item, source.lines
        paths = source.paths
        current_patch = self.current_patch
        if current_patch is None:
            raise MoveNotPerformed("There is no current patch to refresh.")
        if line_selection is not None:
            await asyncio.to_thread(
                self.repository.refresh_staged_lines_to_current_patch, line_selection
            )
        elif item.is_hunk:
            await asyncio.to_thread(
                self.repository.refresh_staged_hunk_to_current_patch,
                item.require_file_path(),
                item.diff_text,
            )
        else:
            await asyncio.to_thread(self.repository.refresh_staged_files_to_current_patch, paths)
        return source.completed(
            item.as_selection(patch_name=current_patch.name),
            f"Moved {source.description} to patch {current_patch.name}.",
        )

    async def _spill_current_patch_changes(self, source: MoveSource) -> MoveResult:
        item, line_selection = source.item, source.lines
        if line_selection is not None:
            await asyncio.to_thread(
                self.repository.move_current_patch_lines_to_staged, line_selection
            )
        elif item.is_hunk:
            await asyncio.to_thread(
                self.repository.spill_current_patch_hunk, item.require_file_path(), item.diff_text
            )
        else:
            await asyncio.to_thread(self.repository.spill_current_patch_files, source.paths)
        return source.completed(
            item.as_selection(change_area="staged"),
            f"Moved {source.description} to staged changes.",
        )

    def target_selection(self, source: MoveSource) -> ChangeSelection:
        item = source.item
        paths = source.paths
        whole_patch = item.is_patch and source.lines is None
        if whole_patch:
            patch = self.get_patch(item.patch_name)
            paths = tuple(file.path for file in patch.files) if patch else ()
        return ChangeSelection(
            MoveTarget(change_area=item.change_area, patch_name=item.patch_name),
            paths,
            hunk_diff=item.diff_text if item.is_hunk and source.lines is None else None,
            lines=source.lines,
            whole_patch=whole_patch,
        )

    def move_targets(self, source: MoveTarget, *, newest_first: bool) -> tuple[MoveTarget, ...]:
        """List working areas first, followed by non-hidden patches in tree order."""
        patches = reversed(self.patches) if newest_first else iter(self.patches)
        targets = [MoveTarget(change_area="unstaged"), MoveTarget(change_area="staged")]
        targets.extend(
            MoveTarget(patch_name=patch.name)
            for patch in patches
            if patch.status != PatchStatus.HIDDEN
        )
        return tuple(target for target in targets if target != source)

    async def move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> MoveResult:
        await asyncio.to_thread(self.repository.move_to_target, selection, target, message=message)
        if target.patch_name is not None:
            destination = TreeItem.for_patch_selection(target.patch_name)
        else:
            assert target.change_area is not None
            destination = TreeItem.for_change_group(target.change_area)[0].as_selection()
        if selection.whole_patch and target.patch_name:
            summary = f"Squashed {selection.source.description} into {target.description}."
        else:
            summary = f"Moved {selection.description} to {target.description}."
        return MoveResult(destination, summary)

    async def discard(self, source: MoveSource) -> MoveResult:
        item = source.item
        if item.is_hunk:
            await asyncio.to_thread(
                self.repository.discard_hunk, item.require_file_path(), item.diff_text
            )
        else:
            await asyncio.to_thread(self.repository.discard_files, source.paths)
        return MoveResult(
            source.next_item or item.as_group_selection(), f"Discarded {source.description}."
        )

    async def discard_lines(self, item: TreeItem, selection: HunkLineSelection) -> MoveResult:
        await asyncio.to_thread(
            self.repository.discard_selected_lines,
            selection,
            staged=item.is_staged,
            patch_name=item.patch_name,
        )
        return MoveResult(
            item.as_selection(), f"Discarded {item.describe(selected_lines=True)}.", selection.path
        )
