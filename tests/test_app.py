import asyncio
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from rich.style import Style
from rich.text import Text
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, Input, OptionList, RadioButton, Static, TextArea, Tree
from textual.widgets._footer import FooterKey
from textual.widgets.text_area import Selection

from stg_layers.app import StgLayersApp
from stg_layers.change_moves import ChangeSelection, MoveTarget
from stg_layers.command_menu import CommandMenu
from stg_layers.commands import CommandRunner
from stg_layers.dialogs import (
    ConflictDialog,
    DeletePatchDialog,
    DiffStatDialog,
    DiscardChangesDialog,
    MoveTargetDialog,
    PatchMessageDialog,
    RebaseDialog,
    ViewSettingsDialog,
)
from stg_layers.diff_preview import DiffTextArea
from stg_layers.errors import RepositoryError
from stg_layers.file_preview import FilePreview, _align_rows, _HunkBlock, _HunkRow
from stg_layers.git import Git, parse_diff
from stg_layers.models import (
    ChangeArea,
    Commit,
    CommitDetails,
    DiffHunk,
    FileChange,
    FileConflict,
    FileStatus,
    Patch,
    PatchStatus,
    hunk_key,
)
from stg_layers.operations.changes import move_change
from stg_layers.operations.preview import DiffStat
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.repository import PatchChangeMoveResult, PatchMoveResult, StGitRepository
from stg_layers.search import Search, TreeMatch
from stg_layers.settings import ViewSettings
from stg_layers.stg import StGit
from stg_layers.stg_commands import StgCommands
from stg_layers.tree_builder import TreeBuilder
from stg_layers.tree_view import LayerTree
from stg_layers.tree_walker import walk_nodes


@pytest.fixture(autouse=True)
def disable_periodic_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    # Most tests trigger refresh explicitly; automatic-refresh tests opt into a short interval.
    monkeypatch.setattr(StgLayersApp, "AUTO_REFRESH_INTERVAL", 3600.0)


async def set_display_order(pilot: Pilot[None], *, newest_first: bool = False) -> None:
    await pilot.press("v")
    assert isinstance(pilot.app.screen, ViewSettingsDialog)
    await pilot.click("#newest-first" if newest_first else "#oldest-first")
    await pilot.click("#apply-view-settings")
    await pilot.pause()


class FixtureRepository:
    @property
    def current_patch(self) -> Patch | None:
        return self.load_stack()[0]

    root = Path("/tmp/stg-layers-test")
    remote_url: str | None = "https://example.com/stg-layers.git"
    branch: str | None = "feature/read-browser"

    def __init__(self) -> None:
        self.git = Mock(spec=Git, wraps=self)
        self.stg = Mock(spec=StGit, wraps=self)
        self.actions: list[tuple[str, str, int | None]] = []
        self.discarded_hunks: list[tuple[str, str]] = []
        self.created_messages: list[str] = []
        self.edited_patches: list[tuple[str, str]] = []
        self.moved_files: list[str] = []
        self.spilled_files: list[str] = []
        self.patch_moves: list[tuple[str, bool]] = []
        self.patch_change_moves: list[tuple[str, str, bool, str | None]] = []
        self.patch_pushes: list[str] = []
        self.patch_pops: list[str] = []
        self.patch_operations: list[tuple[str, str | None]] = []
        self.undo_count = 0
        self.conflicted = False
        self.conflict_on_older_move = False
        self.conflict_on_push = False
        self.pending_stash_reference: str | None = None
        self.restore_stash_conflict = False

    def refresh_identity(self) -> None:
        pass

    def goto_clean_patch(self, name: str | None) -> None:
        self.actions.append(("goto", name or "base", None))

    def empty_patches(self) -> tuple[str, ...]:
        return ("todo", "future")

    def clean(self, patches: tuple[str, ...]) -> None:
        assert patches == ("todo", "future")
        self.actions.append(("clean", "", None))

    def rebase(self, *, fetch: bool, detect_merges: bool) -> None:
        self.actions.append(("rebase", str(fetch), int(detect_merges)))

    def list_stashes(self) -> tuple[Commit, ...]:
        return ()

    def load_history(self) -> tuple[Commit, ...]:
        return ()

    def commit_details(self, oid: str) -> CommitDetails:
        return CommitDetails("", ())

    def conflicting_files(self) -> tuple[FileConflict, ...]:
        if not self.conflicted:
            return ()
        return (
            FileConflict("src/conflict.py", "both modified"),
            FileConflict("other [conflict].txt", "both added"),
        )

    def _file_change(self, path: str, prefix: str, content: str) -> FileChange:
        hunk = DiffHunk(
            index=0,
            header="@@ -1 +1 @@",
            diff_text=f"@@ -1 +1 @@\n-{prefix}\n+{content}\n",
            source_start=1,
            source_length=1,
            target_start=1,
            target_length=1,
        )
        return FileChange(
            path=path,
            source_path=f"a/{path}",
            target_path=f"b/{path}",
            status=FileStatus.MODIFIED,
            diff_text=f"diff --git a/{path} b/{path}\n{hunk.diff_text}",
            hunks=(hunk,),
        )

    def load_stack(self) -> tuple[Patch, ...]:
        return (
            Patch(
                name="types [notes]",
                status=PatchStatus.CURRENT,
                description="Type [annotations]",
                files=(self._file_change("example [typing].py", "before", "after"),),
            ),
        )

    def load_staged_changes(self) -> tuple[FileChange, ...]:
        return (self._file_change("staged.py", "old staged", "new staged"),)

    def load_unstaged_changes(self) -> tuple[FileChange, ...]:
        return (self._file_change("unstaged.py", "old unstaged", "new unstaged"),)

    def stage_files(self, paths: tuple[str, ...]) -> None:
        for path in paths:
            self.actions.append(("stage_files", path, None))

    def unstage_files(self, paths: tuple[str, ...]) -> None:
        for path in paths:
            self.actions.append(("unstage_files", path, None))

    def refresh_staged_files_to_current_patch(self, paths: tuple[str, ...]) -> None:
        self.moved_files.extend(paths)

    def spill_current_patch_files(self, paths: tuple[str, ...]) -> None:
        self.spilled_files.extend(paths)

    def move_patch_lines(
        self, patch_name: str, selection: HunkLineSelection, *, toward_newer: bool
    ) -> tuple[PatchChangeMoveResult, str | None]:
        self.actions.append(("move_patch_lines", selection.path, selection.first_line))
        return PatchChangeMoveResult.STACK_EDGE, None

    def move_patch_changes(
        self, patch_name: str, paths: tuple[str, ...], *, toward_newer: bool
    ) -> tuple[PatchChangeMoveResult, str | None]:
        result, target = PatchChangeMoveResult.STACK_EDGE, None
        for path in paths:
            result, target = self.move_patch_change(patch_name, path, toward_newer=toward_newer)
            if result != PatchChangeMoveResult.MOVED:
                break
        return result, target

    def refresh_staged_hunk_to_current_patch(self, path: str, hunk_diff: str) -> None:
        self.actions.append(("refresh_hunk", path, None))

    def refresh_staged_lines_to_current_patch(self, selection: HunkLineSelection) -> None:
        self.actions.append(("refresh_lines", selection.path, selection.first_line))

    def move_current_patch_lines_to_staged(self, selection: HunkLineSelection) -> None:
        self.actions.append(("patch_lines_to_staged", selection.path, selection.first_line))

    def spill_current_patch_hunk(self, path: str, hunk_diff: str) -> None:
        self.actions.append(("spill_hunk", path, None))

    def patch_diffstat(self, patch_name: str) -> str:
        return f" {patch_name}.txt | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)"

    def unstaged_diffstat(self, paths: tuple[str, ...], *, hunk_diff: str | None = None) -> str:
        return "\n".join(f" {path} | 2 +-" for path in paths)

    def discarded_lines_diffstat(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> str:
        return f" {selection.path} | 1 +\n 1 file changed, 1 insertion(+)"

    def discard_files(self, paths: tuple[str, ...]) -> None:
        self.actions.extend(("discard_files", path, None) for path in paths)

    def discard_hunk(self, path: str, hunk_diff: str) -> None:
        self.actions.append(("discard_hunk", path, None))
        self.discarded_hunks.append((path, hunk_diff))

    def move_selected_lines(self, selection: HunkLineSelection, *, stage: bool) -> None:
        self.actions.append(
            ("stage_lines" if stage else "unstage_lines", selection.path, selection.first_line)
        )

    def discard_selected_lines(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> None:
        self.actions.append(("discard_lines", selection.path, selection.first_line))

    def stage_hunk(self, path: str, hunk_index: int) -> None:
        self.actions.append(("stage_hunk", path, hunk_index))

    def unstage_hunk(self, path: str, hunk_index: int) -> None:
        self.actions.append(("unstage_hunk", path, hunk_index))

    def new_patch_template(self) -> str:
        return "Patch: \nAuthor: Test <test@example.invalid>\n\n# Edit this message\n"

    def create_patch(self, message: str) -> None:
        self.created_messages.append(message)

    def edit_patch_template(self, patch_name: str) -> str:
        return f"Patch: {patch_name}\nAuthor: Test <test@example.invalid>\n\nPatch body\n"

    def edit_patch(self, patch_name: str, message: str) -> None:
        self.edited_patches.append((patch_name, message))

    def move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> None:
        self.actions.append(("move_to_target", target.label, None))

    def squash_message_template(self, source: str, target: str) -> str:
        return f"{target} message\n\n{source} message\n"

    def move_patch_one_step(self, patch_name: str, *, toward_newer: bool) -> PatchMoveResult:
        self.patch_moves.append((patch_name, toward_newer))
        if self.conflict_on_older_move and not toward_newer:
            self.conflicted = True
            raise RepositoryError("Merge conflict")
        return PatchMoveResult.MOVED

    def move_patch_change(
        self,
        patch_name: str,
        path: str,
        *,
        toward_newer: bool,
        hunk_diff: str | None = None,
    ) -> tuple[PatchChangeMoveResult, str | None]:
        self.patch_change_moves.append((patch_name, path, toward_newer, hunk_diff))
        return PatchChangeMoveResult.STACK_EDGE, None

    def patch_operation(self, operation: str, patch_name: str | None = None) -> None:
        if operation == "push":
            assert patch_name is not None
            self.patch_pushes.append(patch_name)
        elif operation == "pop":
            assert patch_name is not None
            self.patch_pops.append(patch_name)
        else:
            self.patch_operations.append((operation, patch_name))
        if operation in {"push", "commit"} and self.conflict_on_push:
            self.conflicted = True
            raise RepositoryError("Merge conflict")

    def undo_stack_operation(self) -> None:
        self.undo_count += 1
        self.conflicted = False
        self.pending_stash_reference = None
        self.restore_stash_conflict = False

    def refresh_stack_operation(self) -> str | None:
        retained = self.pending_stash_reference if self.restore_stash_conflict else None
        self.conflicted = False
        self.pending_stash_reference = None
        self.restore_stash_conflict = False
        return retained

    @property
    def stack_operation_pending(self) -> bool:
        return self.conflicted or self.pending_stash_reference is not None

    @property
    def stack_operation_stash_reference(self) -> str | None:
        return self.pending_stash_reference

    @property
    def stash_restore_conflict(self) -> bool:
        return self.restore_stash_conflict


class MutableFixtureRepository(FixtureRepository):
    def __init__(
        self,
        *,
        staged: tuple[FileChange, ...] = (),
        unstaged: tuple[FileChange, ...] = (),
    ) -> None:
        super().__init__()
        self.staged = list(staged)
        self.unstaged = list(unstaged)
        self.patch_files = list(super().load_stack()[0].files)

    def load_stack(self) -> tuple[Patch, ...]:
        patch = super().load_stack()[0]
        return (replace(patch, files=tuple(self.patch_files)),)

    def load_staged_changes(self) -> tuple[FileChange, ...]:
        return tuple(self.staged)

    def load_unstaged_changes(self) -> tuple[FileChange, ...]:
        return tuple(self.unstaged)

    @staticmethod
    def _file_with_hunks(path: str, hunks: tuple[DiffHunk, ...]) -> FileChange:
        base = FixtureRepository()._file_change(path, "old", "new")
        indexed_hunks = tuple(replace(hunk, index=index) for index, hunk in enumerate(hunks))
        diff_text = f"diff --git a/{path} b/{path}\n"
        diff_text += "".join(hunk.diff_text for hunk in indexed_hunks)
        return replace(base, diff_text=diff_text, hunks=indexed_hunks)

    def _move_file(
        self,
        source: list[FileChange],
        target: list[FileChange],
        path: str,
    ) -> None:
        file_index = next(index for index, file in enumerate(source) if file.path == path)
        target.append(source.pop(file_index))

    def _move_hunk(
        self,
        source: list[FileChange],
        target: list[FileChange],
        path: str,
        hunk_index: int,
    ) -> None:
        file_index = next(index for index, file in enumerate(source) if file.path == path)
        source_file = source[file_index]
        moved_hunk = source_file.hunks[hunk_index]
        remaining_hunks = tuple(
            hunk for index, hunk in enumerate(source_file.hunks) if index != hunk_index
        )
        if remaining_hunks:
            source[file_index] = self._file_with_hunks(path, remaining_hunks)
        else:
            source.pop(file_index)

        target_index = next(
            (index for index, file in enumerate(target) if file.path == path),
            None,
        )
        target_hunks = target[target_index].hunks if target_index is not None else ()
        target_file = self._file_with_hunks(path, (*target_hunks, moved_hunk))
        if target_index is None:
            target.append(target_file)
        else:
            target[target_index] = target_file

    def stage_files(self, paths: tuple[str, ...]) -> None:
        super().stage_files(paths)
        for path in paths:
            self._move_file(self.unstaged, self.staged, path)

    def unstage_files(self, paths: tuple[str, ...]) -> None:
        super().unstage_files(paths)
        for path in paths:
            self._move_file(self.staged, self.unstaged, path)

    def stage_hunk(self, path: str, hunk_index: int) -> None:
        super().stage_hunk(path, hunk_index)
        self._move_hunk(self.unstaged, self.staged, path, hunk_index)

    def unstage_hunk(self, path: str, hunk_index: int) -> None:
        super().unstage_hunk(path, hunk_index)
        self._move_hunk(self.staged, self.unstaged, path, hunk_index)

    def refresh_staged_files_to_current_patch(self, paths: tuple[str, ...]) -> None:
        super().refresh_staged_files_to_current_patch(paths)
        for path in paths:
            self._move_file(self.staged, self.patch_files, path)

    def spill_current_patch_files(self, paths: tuple[str, ...]) -> None:
        super().spill_current_patch_files(paths)
        for path in paths:
            self._move_file(self.patch_files, self.staged, path)

    def refresh_staged_hunk_to_current_patch(self, path: str, hunk_diff: str) -> None:
        super().refresh_staged_hunk_to_current_patch(path, hunk_diff)
        file = next(file for file in self.staged if file.path == path)
        index = next(hunk.index for hunk in file.hunks if hunk.diff_text == hunk_diff)
        self._move_hunk(self.staged, self.patch_files, path, index)

    def spill_current_patch_hunk(self, path: str, hunk_diff: str) -> None:
        super().spill_current_patch_hunk(path, hunk_diff)
        file = next(file for file in self.patch_files if file.path == path)
        index = next(hunk.index for hunk in file.hunks if hunk.diff_text == hunk_diff)
        self._move_hunk(self.patch_files, self.staged, path, index)


class PatchChangeFixtureRepository(FixtureRepository):
    def __init__(self) -> None:
        super().__init__()
        self.patch_files = {
            "older": [
                self._file_with_hunks(
                    "shared.py",
                    (
                        self._hunk(1, "old first", "new first"),
                        self._hunk(20, "old second", "new second"),
                    ),
                )
            ],
            "current": [],
        }

    @staticmethod
    def _hunk(line: int, old: str, new: str) -> DiffHunk:
        return DiffHunk(
            index=0,
            header=f"@@ -{line} +{line} @@",
            diff_text=f"@@ -{line} +{line} @@\n-{old}\n+{new}\n",
            source_start=line,
            source_length=1,
            target_start=line,
            target_length=1,
        )

    @staticmethod
    def _file_with_hunks(path: str, hunks: tuple[DiffHunk, ...]) -> FileChange:
        base = FixtureRepository()._file_change(path, "old", "new")
        indexed_hunks = tuple(replace(hunk, index=index) for index, hunk in enumerate(hunks))
        diff_text = f"diff --git a/{path} b/{path}\n"
        diff_text += "".join(hunk.diff_text for hunk in indexed_hunks)
        return replace(base, diff_text=diff_text, hunks=indexed_hunks)

    def load_stack(self) -> tuple[Patch, ...]:
        return (
            Patch("older", PatchStatus.APPLIED, "Older patch", tuple(self.patch_files["older"])),
            Patch(
                "current",
                PatchStatus.CURRENT,
                "Current patch",
                tuple(self.patch_files["current"]),
            ),
        )

    def move_patch_change(
        self,
        patch_name: str,
        path: str,
        *,
        toward_newer: bool,
        hunk_diff: str | None = None,
    ) -> tuple[PatchChangeMoveResult, str | None]:
        self.patch_change_moves.append((patch_name, path, toward_newer, hunk_diff))
        source_index = ("older", "current").index(patch_name)
        target_name = ("older", "current")[source_index + (1 if toward_newer else -1)]
        source_files = self.patch_files[patch_name]
        file_index = next(index for index, file in enumerate(source_files) if file.path == path)
        source_file = source_files[file_index]
        if hunk_diff is None:
            moved_file = source_files.pop(file_index)
            self.patch_files[target_name].append(moved_file)
        else:
            hunk_index = next(
                index for index, hunk in enumerate(source_file.hunks) if hunk.diff_text == hunk_diff
            )
            moved_hunk = source_file.hunks[hunk_index]
            remaining_hunks = tuple(
                hunk for index, hunk in enumerate(source_file.hunks) if index != hunk_index
            )
            if remaining_hunks:
                source_files[file_index] = self._file_with_hunks(path, remaining_hunks)
            else:
                source_files.pop(file_index)
            target_files = self.patch_files[target_name]
            target_index = next(
                (index for index, file in enumerate(target_files) if file.path == path),
                None,
            )
            target_hunks = target_files[target_index].hunks if target_index is not None else ()
            moved_file = self._file_with_hunks(path, (*target_hunks, moved_hunk))
            if target_index is None:
                target_files.append(moved_file)
            else:
                target_files[target_index] = moved_file
        return PatchChangeMoveResult.MOVED, target_name


@pytest.mark.parametrize("reversed_order", [False, True])
def test_preview_navigates_hunks_across_collapsed_files(reversed_order: bool) -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            if reversed_order:
                await set_display_order(pilot)
                await pilot.pause()
            hunks = [
                node
                for node in walk_nodes(tree.root)
                if node.data is not None and node.data.hunk_index is not None
            ]
            tree.move_cursor(tree.root)
            preview.focus()
            for hunk in hunks:
                await pilot.press("n")
                await pilot.pause()
                assert tree.cursor_node is hunk
                assert hunk.parent is not None and hunk.parent.is_expanded
                assert preview.has_focus
                assert hunk.data is not None and preview.text == hunk.data.diff_text
            await pilot.press("n")
            assert tree.cursor_node is hunks[-1]
            for hunk in reversed(hunks[:-1]):
                await pilot.press("p")
                await pilot.pause()
                assert tree.cursor_node is hunk
                assert preview.has_focus
                assert hunk.data is not None and preview.text == hunk.data.diff_text
            await pilot.press("p")
            assert tree.cursor_node is hunks[0]
            assert not repository.created_messages
            assert not repository.patch_pushes

            patch_hunk = next(hunk for hunk in hunks if hunk.data and hunk.data.patch_name)
            tree.move_cursor(patch_hunk)
            await pilot.pause()
            await pilot.press("enter")
            assert repository.actions == []

    asyncio.run(run_app())


class FailingRepository(FixtureRepository):
    failure: str | None = None
    loads = 0
    templates = 0

    def fail(self, operation: str) -> None:
        if self.failure == operation:
            raise RepositoryError(f"injected {operation}")

    def load_stack(self) -> tuple[Patch, ...]:
        self.loads += 1
        self.fail("load")
        return super().load_stack()

    def conflicting_files(self) -> tuple[FileConflict, ...]:
        self.fail("ready")
        return super().conflicting_files()

    def new_patch_template(self) -> str:
        self.templates += 1
        self.fail("template")
        return super().new_patch_template()

    def stage_files(self, paths: tuple[str, ...]) -> None:
        self.fail("stage")
        super().stage_files(paths)

    def stage_hunk(self, path: str, hunk_index: int) -> None:
        self.fail("hunk")
        super().stage_hunk(path, hunk_index)

    def patch_operation(self, operation: str, patch_name: str | None = None) -> None:
        self.fail("patch")
        super().patch_operation(operation, patch_name)


@pytest.mark.parametrize("failure", ["stage", "hunk", "template", "patch", "load", "ready"])
def test_repository_errors_are_reported_without_running_success_steps(failure: str) -> None:
    async def run_app() -> None:
        repository = FailingRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            original_loads = repository.loads
            repository.failure = failure
            if failure in {"stage", "hunk"}:
                file = tree.root.children[0].children[0]
                file.expand()
                await pilot.pause()
                selected = file.children[0] if failure == "hunk" else file
                tree.move_cursor(selected)
                await pilot.press("enter")
                assert tree.cursor_node is selected
                assert repository.actions == []
            elif failure == "patch":
                tree.move_cursor(tree.root.children[2].children[0])
                await pilot.press("space", "c")
            else:
                await pilot.press("r" if failure == "load" else "n")
            await pilot.pause()
            assert str(app.query_one("#status", Static).render()) == f"Error: injected {failure}"
            assert app.screen is app.screen_stack[0]
            if failure == "load":
                assert str(tree.root.children[0].label) == "Unable to load StGit stack"
            else:
                assert repository.loads == original_loads
            if failure == "ready":
                assert repository.templates == 0

    asyncio.run(run_app())


def test_conflict_after_nontransactional_error_does_not_offer_undo() -> None:
    class ConflictingStageRepository(FixtureRepository):
        @property
        def stack_operation_pending(self) -> bool:
            return False

        def stage_files(self, paths: tuple[str, ...]) -> None:
            self.conflicted = True
            raise RepositoryError("stage failed")

    async def run_app() -> None:
        repository = ConflictingStageRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            tree.move_cursor(tree.root.children[0].children[0])
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, ConflictDialog)
            assert not app.screen.operation_failed
            assert not list(app.screen.query("#undo-conflict"))
            repository.conflicted = False
            await pilot.click("#refresh-conflict")
            await pilot.pause()
            assert app.screen is app.screen_stack[0]
            assert repository.undo_count == 0

    asyncio.run(run_app())


@pytest.mark.parametrize("selection", ["patch", "file", "spill"])
def test_move_error_aborts_dispatch_without_spilling(selection: str) -> None:
    class FailedMoveRepository(FixtureRepository):
        def move_patch_one_step(self, patch_name: str, *, toward_newer: bool) -> PatchMoveResult:
            raise RepositoryError("move failed")

        def spill_current_patch_files(self, paths: tuple[str, ...]) -> None:
            raise RepositoryError("move failed")

        def move_patch_change(
            self,
            patch_name: str,
            path: str,
            *,
            toward_newer: bool,
            hunk_diff: str | None = None,
        ) -> tuple[PatchChangeMoveResult, str | None]:
            raise RepositoryError("move failed")

    async def run_app() -> None:
        repository = FailedMoveRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            patch = tree.root.children[2].children[0]
            selected = patch if selection == "patch" else patch.children[0]
            tree.focus()
            tree.move_cursor(selected)
            await pilot.press("ctrl+down" if selection == "file" else "ctrl+up")
            await pilot.pause()
            assert tree.cursor_node is selected
            assert str(app.query_one("#status", Static).render()) == "Error: move failed"
            assert repository.spilled_files == repository.moved_files == repository.actions == []

    asyncio.run(run_app())


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (PatchChangeMoveResult.STACK_EDGE, "Patch types [notes] is at the edge of the stack."),
        (
            PatchChangeMoveResult.APPLICATION_BOUNDARY,
            "Changes can only be moved between adjacent applied patches.",
        ),
        (
            PatchChangeMoveResult.SOURCE_NOT_APPLIED,
            "Changes can only be moved from applied patches.",
        ),
    ],
)
def test_rejected_patch_change_reports_status_without_reloading(
    result: PatchChangeMoveResult, message: str
) -> None:
    class RejectedMoveRepository(FixtureRepository):
        def move_patch_change(
            self,
            patch_name: str,
            path: str,
            *,
            toward_newer: bool,
            hunk_diff: str | None = None,
        ) -> tuple[PatchChangeMoveResult, str | None]:
            return result, None

    async def run_app() -> None:
        repository = RejectedMoveRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            # Rejected transfers between patches must not reload the tree.
            patch = tree.root.children[2].children[0]
            patch.expand()
            file = patch.children[0]
            file.expand()
            selected = file.children[0]
            tree.focus()
            await pilot.pause()
            tree.move_cursor(selected)
            await pilot.press("ctrl+down")
            await pilot.pause()
            assert tree.cursor_node is selected
            assert str(app.query_one("#status", Static).render()) == message
            assert repository.spilled_files == repository.actions == []

    asyncio.run(run_app())


@pytest.mark.parametrize("resolution", ["undo", "refresh"])
def test_recovery_failure_keeps_pending_transaction_recoverable(resolution: str) -> None:
    class FailedRecoveryRepository(FixtureRepository):
        probe_failed = False

        def conflicting_files(self) -> tuple[FileConflict, ...]:
            if self.probe_failed:
                raise RepositoryError("conflict check failed")
            return ()

        def undo_stack_operation(self) -> None:
            self.probe_failed = True
            raise RepositoryError("undo failed")

        def refresh_stack_operation(self) -> str | None:
            self.probe_failed = True
            raise RepositoryError("refresh failed")

    async def run_app() -> None:
        repository = FailedRecoveryRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            repository.pending_stash_reference = "saved-changes"
            app._conflict_locked = True
            await app._finish_stack_operation_conflict_resolution(resolution)
            await pilot.pause()
            assert isinstance(app.screen, ConflictDialog)
            assert app.screen.operation_failed
            assert list(app.screen.query("#undo-conflict"))
            assert repository.stack_operation_stash_reference == "saved-changes"

    asyncio.run(run_app())


def test_move_dispatch_keeps_the_original_selection_across_awaits() -> None:
    class SwitchingSelectionApp(StgLayersApp):
        switched = False

        async def _ensure_repository_ready(self) -> bool:
            ready = await super()._ensure_repository_ready()
            if ready and not self.switched:
                self.switched = True
                tree = self.query_one("#patch-tree", Tree)
                tree.move_cursor(tree.root.children[2].children[0].children[1])
            return ready

    async def run_app() -> None:
        repository = MutableFixtureRepository()
        fixture = FixtureRepository()
        repository.patch_files = [
            fixture._file_change(path, "old", "new") for path in ("first.py", "second.py")
        ]
        app = SwitchingSelectionApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            tree.move_cursor(tree.root.children[2].children[0].children[0])
            await pilot.press("ctrl+up")
            await pilot.pause()

            assert repository.spilled_files == ["first.py"]
            assert [file.path for file in repository.patch_files] == ["second.py"]
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.file_path == "first.py" and selected.data.is_staged

    asyncio.run(run_app())


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("action", ["spill", "refresh", "stage", "preview"])
def test_move_and_enter_check_readiness_once_before_dispatch(ready: bool, action: str) -> None:
    class ReadinessApp(StgLayersApp):
        readiness_checks = 0

        async def _ensure_repository_ready(self) -> bool:
            self.readiness_checks += 1
            return ready and await super()._ensure_repository_ready()

    async def run_app() -> None:
        repository = MutableFixtureRepository(
            unstaged=(FixtureRepository()._file_change("unstaged.py", "old", "new"),),
            staged=(FixtureRepository()._file_change("staged.py", "old", "new"),),
        )
        app = ReadinessApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            nodes = {
                "spill": tree.root.children[2].children[0].children[0],
                "refresh": tree.root.children[1].children[0],
            }
            tree.move_cursor(nodes.get(action, tree.root.children[0].children[0]))
            if action == "preview":
                app.query_one("#diff-view", TextArea).focus()
            else:
                tree.focus()
            key = {"spill": "ctrl+up", "refresh": "ctrl+down"}.get(action, "enter")
            await pilot.press(key)
            await pilot.pause()

            assert app.readiness_checks == 1
            if not ready:
                assert repository.actions == []
                assert repository.spilled_files == repository.moved_files == []
                assert repository.patch_change_moves == []
            elif action == "spill":
                assert repository.spilled_files == ["example [typing].py"]
            elif action == "refresh":
                assert repository.moved_files == ["staged.py"]
            else:
                assert repository.actions == [("stage_files", "unstaged.py", None)]

    asyncio.run(run_app())


def test_repository_error_context_does_not_suppress_other_errors() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            status = app.query_one("#status", Static)
            original = str(status.render())
            with pytest.raises(ValueError, match="programming error"):
                async with app._report_repository_errors():
                    raise ValueError("programming error")
            assert str(status.render()) == original

    asyncio.run(run_app())


def test_preview_enter_stages_and_unstages_only_the_selected_hunk() -> None:
    async def run_app() -> None:
        hunk_one = PatchChangeFixtureRepository._hunk(1, "old one", "new one")
        hunk_two = PatchChangeFixtureRepository._hunk(20, "old two", "new two")
        repository = MutableFixtureRepository(
            unstaged=(
                MutableFixtureRepository._file_with_hunks("src/shared.py", (hunk_one, hunk_two)),
                FixtureRepository()._file_change("tests/other.py", "old", "new"),
            )
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            file = next(
                node
                for node in walk_nodes(tree.root)
                if node.data is not None
                and node.data.file_path == "src/shared.py"
                and node.data.hunk_index is None
            )
            tree.move_cursor(file)
            preview.focus()
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert repository.actions == [("stage_hunk", "src/shared.py", 0)]
            assert repository.staged[0].hunks[0].diff_text == hunk_one.diff_text
            assert repository.unstaged[0].hunks[0].diff_text == hunk_two.diff_text
            assert preview.has_focus
            assert preview.text == hunk_two.diff_text
            await pilot.press("enter")
            await pilot.pause()
            assert len(repository.staged[0].hunks) == 2
            assert [file.path for file in repository.unstaged] == ["tests/other.py"]
            assert preview.has_focus

            staged_hunk = next(
                node
                for node in walk_nodes(tree.root)
                if node.data is not None
                and node.data.change_area == "staged"
                and node.data.hunk_index == 0
            )
            assert staged_hunk.parent is not None
            staged_hunk.parent.expand()
            await pilot.pause()
            tree.move_cursor(staged_hunk)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert repository.actions[-1] == ("unstage_hunk", "src/shared.py", 0)
            assert len(repository.staged[0].hunks) == 1
            assert preview.has_focus

    asyncio.run(run_app())


@pytest.mark.parametrize("stage", [False, True])
def test_preview_enter_operates_on_the_whole_selected_file(stage: bool) -> None:
    async def run_app() -> None:
        selected = MutableFixtureRepository._file_with_hunks(
            "src/selected.py",
            (
                PatchChangeFixtureRepository._hunk(1, "old one", "new one"),
                PatchChangeFixtureRepository._hunk(20, "old two", "new two"),
            ),
        )
        sibling = FixtureRepository()._file_change("tests/other.py", "old", "new")
        files = (selected, sibling)
        repository = MutableFixtureRepository(
            unstaged=files if stage else (), staged=() if stage else files
        )
        source, target = ("unstaged", "staged") if stage else ("staged", "unstaged")
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            group = next(
                node for node in tree.root.children if node.data and node.data.change_area == source
            )
            preview.focus()
            for node in (group, group.children[0]):
                tree.move_cursor(node)
                await pilot.press("enter")
                assert repository.actions == []
            file = group.children[0].children[0]
            tree.move_cursor(file)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            verb = "stage_files" if stage else "unstage_files"
            assert repository.actions == [(verb, "src/selected.py", None)]
            assert getattr(repository, source) == [sibling]
            assert getattr(repository, target) == [selected]
            assert preview.has_focus

    asyncio.run(run_app())


def test_right_on_a_hunk_focuses_the_diff_preview() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            hunks = [
                node
                for node in walk_nodes(tree.root)
                if node.data is not None and node.data.hunk_index is not None
            ]
            for hunk in hunks:
                assert hunk.parent is not None
                hunk.parent.expand()
                await pilot.pause()
                tree.focus()
                tree.move_cursor(hunk)
                await pilot.pause()
                await pilot.press("right")
                assert preview.has_focus
                assert tree.cursor_node is hunk
                assert hunk.data is not None and preview.text == hunk.data.diff_text
                await pilot.press("tab")
                assert tree.has_focus

    asyncio.run(run_app())


@pytest.mark.parametrize("reversed_order", [False, True])
def test_change_group_actions_move_all_files(reversed_order: bool) -> None:
    async def run_app() -> None:
        paths = ("root.txt", "dir/one.txt", "dir/nested/two.txt")
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            unstaged=tuple(fixture._file_change(path, "old", "new") for path in paths)
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
                await pilot.pause()
            older = "ctrl+up" if reversed_order else "ctrl+down"
            newer = "ctrl+down" if reversed_order else "ctrl+up"

            def select_group(area: str) -> None:
                group = next(
                    node
                    for node in tree.root.children
                    if node.data is not None and node.data.change_area == area
                )
                group.collapse()
                tree.move_cursor(group)

            select_group("staged")
            await pilot.press("enter", older)
            assert repository.moved_files == []
            assert repository.actions == []

            for key, source, target in (
                ("enter", "unstaged", "staged"),
                ("enter", "staged", "unstaged"),
                (older, "unstaged", "staged"),
                (newer, "staged", "unstaged"),
                (older, "unstaged", "staged"),
            ):
                select_group(source)
                await pilot.press(key)
                await pilot.pause()
                assert {file.path for file in getattr(repository, target)} == set(paths)
                assert not getattr(repository, source)
                selected = tree.cursor_node
                assert selected is not None and selected.data is not None
                assert selected.data.change_area == (source if key == "enter" else target)

            select_group("staged")
            await pilot.press(older)
            await pilot.pause()
            assert repository.moved_files == list(paths)
            assert not repository.staged
            assert set(paths) <= {file.path for file in repository.patch_files}
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.patch_name == "types [notes]"
            assert selected.data.file_path is None

    asyncio.run(run_app())


@pytest.mark.parametrize("reversed_order", [False, True])
def test_directory_actions_include_descendants_and_follow_selection(reversed_order: bool) -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        paths = ("dir/root.txt", "dir/nested/one.txt", "dir/nested/deep/two.txt")
        repository = MutableFixtureRepository(
            unstaged=tuple(
                fixture._file_change(path, "old", "new")
                for path in (*paths, "dir-other/outside.txt")
            ),
            staged=(fixture._file_change("other/staged.txt", "old", "new"),),
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
                await pilot.pause()
            older = "ctrl+up" if reversed_order else "ctrl+down"
            newer = "ctrl+down" if reversed_order else "ctrl+up"
            directory = next(
                node
                for node in walk_nodes(tree.root)
                if node.data is not None
                and node.data.directory_path == "dir"
                and node.data.change_area == "unstaged"
            )
            tree.move_cursor(directory)
            for key, area, patch_name in (
                (older, "staged", None),
                (older, None, "types [notes]"),
                (newer, "staged", None),
                (newer, "unstaged", None),
            ):
                assert tree.cursor_node is not None
                tree.cursor_node.collapse()
                await pilot.press(key)
                await pilot.pause()
                selected = tree.cursor_node
                assert selected is not None and selected.data is not None
                assert selected.data.directory_path == "dir"
                assert selected.data.change_area == area
                assert selected.data.patch_name == patch_name
            assert repository.moved_files == list(paths)
            assert repository.spilled_files == list(paths)
            assert {file.path for file in repository.staged} == {"other/staged.txt"}
            assert {file.path for file in repository.unstaged} == {*paths, "dir-other/outside.txt"}

            await pilot.press("enter")
            await pilot.pause()
            assert {file.path for file in repository.unstaged} == {"dir-other/outside.txt"}
            staged_directory = next(
                node
                for node in walk_nodes(tree.root)
                if node.data is not None
                and node.data.directory_path == "dir"
                and node.data.change_area == "staged"
            )
            tree.move_cursor(staged_directory)
            await pilot.press("enter")
            await pilot.pause()
            assert {file.path for file in repository.staged} == {"other/staged.txt"}
            assert {file.path for file in repository.unstaged} == {*paths, "dir-other/outside.txt"}

    asyncio.run(run_app())


def test_directory_moves_between_patches() -> None:
    async def run_app() -> None:
        repository = PatchChangeFixtureRepository()
        fixture = FixtureRepository()
        paths = ("dir/first.txt", "dir/nested/second.txt")
        repository.patch_files["older"] = [
            fixture._file_change(path, "old", "new") for path in paths
        ]
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            directory = next(
                node
                for node in walk_nodes(tree.root)
                if node.data is not None and node.data.directory_path == "dir"
            )
            tree.focus()
            tree.move_cursor(directory)
            for key, target in (("ctrl+up", "current"), ("ctrl+down", "older")):
                await pilot.press(key)
                await pilot.pause()
                selected = tree.cursor_node
                assert selected is not None and selected.data is not None
                assert selected.data.directory_path == "dir"
                assert selected.data.patch_name == target
                assert {file.path for file in repository.patch_files[target]} == set(paths)

    asyncio.run(run_app())


def test_directory_grouping_compacts_single_directory_chains() -> None:
    fixture = FixtureRepository()
    paths = (
        "README.md",
        "src/stg_layers/app.py",
        "src/stg_layers/models.py",
        "tests/test_app.py",
        "pkg/root.txt",
        "pkg/nested/deep/file.txt",
        "branches/left/file.txt",
        "branches/right/file.txt",
    )
    files = tuple(fixture._file_change(path, "old", "new") for path in paths)
    tree = Tree("root")
    TreeBuilder.add_change_group(tree.root, "staged", files)
    TreeBuilder.add_change_group(tree.root, "unstaged", files)
    TreeBuilder.add_patch(tree.root, Patch("patch", PatchStatus.CURRENT, "", files))

    for group in tree.root.children:
        assert [str(node.label) for node in group.children] == [
            "README.md [modified] +1 -1",
            "branches",
            "pkg",
            "src/stg_layers",
            "tests",
        ]
        branches, pkg, src, tests = group.children[1:]
        assert [str(node.label) for node in branches.children] == ["left", "right"]
        assert [str(node.label) for node in pkg.children] == [
            "root.txt [modified] +1 -1",
            "nested/deep",
        ]
        assert [str(node.label) for node in src.children] == [
            "app.py [modified] +1 -1",
            "models.py [modified] +1 -1",
        ]
        assert [str(node.label) for node in tests.children] == ["test_app.py [modified] +1 -1"]
        assert src.is_expanded
        assert src.data is not None and src.data.directory_path == "src/stg_layers"
        file = src.children[0]
        assert file.is_collapsed
        assert file.data is not None and file.data.file_path == "src/stg_layers/app.py"
        assert "src/stg_layers/app.py" in file.data.title
        assert file.children[0].data is not None
        assert file.children[0].data.file_path == "src/stg_layers/app.py"
        assert group.data is not None
        assert src.data.selection_key != group.data.selection_key


def test_grouped_tree_preserves_state_and_file_actions() -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            staged=(fixture._file_change("src/stg_layers/staged.py", "old", "new"),),
            unstaged=tuple(
                fixture._file_change(path, "old", "new")
                for path in ("src/stg_layers/app.py", "tests/test_app.py")
            ),
        )
        repository.patch_files = [fixture._file_change("src/stg_layers/patch.py", "old", "new")]
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            staged_directory = tree.root.children[1].children[0]
            tree.move_cursor(staged_directory)
            staged_directory.collapse()
            await pilot.press("r")
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.directory_path == "src/stg_layers"
            assert tree.cursor_node.is_collapsed
            await set_display_order(pilot)
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.is_collapsed
            await set_display_order(pilot, newest_first=True)
            await pilot.pause()

            patch_directory = tree.root.children[2].children[0].children[0]
            tree.move_cursor(patch_directory)
            await pilot.press("enter", "c", "h", "shift+h", "delete", "e", "p")
            assert repository.patch_moves == []
            assert repository.patch_operations == []
            assert repository.edited_patches == []
            assert repository.patch_pushes == []
            assert repository.actions == []
            assert app.screen is app.screen_stack[0]

            directory = tree.root.children[0].children[0]
            tree.move_cursor(directory)
            file = directory.children[0]
            file.expand()
            tree.move_cursor(file)
            await pilot.press("enter")
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.file_path == "tests/test_app.py"
            assert tree.cursor_node.parent is not None and tree.cursor_node.parent.is_expanded
            assert repository.actions == [("stage_files", "src/stg_layers/app.py", None)]

            staged_directory = tree.root.children[1].children[0]
            staged_directory.expand()
            staged_file = staged_directory.children[1]
            staged_file.expand()
            tree.move_cursor(staged_file)
            await pilot.press("ctrl+up")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.file_path == "src/stg_layers/app.py"
            assert selected.data.change_area == "unstaged"
            assert selected.is_expanded
            assert "+new" in app.query_one("#diff-view", TextArea).text
            tree.root.children[1].children[0].collapse()
            await pilot.press("ctrl+down")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.file_path == "src/stg_layers/app.py"
            assert selected.data.change_area == "staged"
            assert selected.parent is not None and selected.parent.is_expanded

    asyncio.run(run_app())


def test_app_renders_patch_file_hunk_tree() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            assert [str(child.label) for child in tree.root.children] == [
                "Unstaged changes",
                "Staged changes",
                "Patch stack",
            ]
            patch_stack = tree.root.children[2]
            patch_node = patch_stack.children[0]
            file_node = patch_node.children[0]
            hunk_node = file_node.children[0]
            assert "types [notes]" in str(patch_node.label)
            assert "example [typing].py" in str(file_node.label)
            assert "@@ -1 +1 @@" in str(hunk_node.label)
            assert isinstance(patch_stack.label, Text)
            assert isinstance(patch_node.label, Text)
            assert isinstance(file_node.label, Text)
            assert isinstance(hunk_node.label, Text)
            assert str(patch_stack.label.style) == "bold cyan"
            assert str(patch_node.label) == "[>types [notes]] Type [annotations]"
            assert str(patch_node.label.spans[0].style) == "bold green"
            assert str(file_node.label.spans[0].style) == "cyan"
            assert str(file_node.label.spans[1].style) == "blue"
            assert str(hunk_node.label.style) == "yellow"
            assert hunk_node.data is not None
            assert hunk_node.data.patch_name == "types [notes]"
            assert hunk_node.data.file_path == "example [typing].py"
            assert hunk_node.data.hunk_index == 0
            assert app.sub_title == "https://example.com/stg-layers.git"

            assert patch_stack.is_expanded
            assert patch_node.is_expanded
            assert file_node.is_collapsed

            staged_group = tree.root.children[1]
            staged_file = staged_group.children[0]
            staged_hunk = staged_file.children[0]
            assert "staged.py" in str(staged_file.label)
            assert staged_hunk.data is not None
            assert staged_hunk.data.change_area == "staged"

            unstaged_group = tree.root.children[0]
            unstaged_file = unstaged_group.children[0]
            unstaged_hunk = unstaged_file.children[0]
            assert "unstaged.py" in str(unstaged_file.label)
            assert unstaged_hunk.data is not None
            assert unstaged_hunk.data.change_area == "unstaged"

            assert tree.root.is_expanded
            assert tree.styles.overflow_x == "hidden"
            tree.focus()
            await pilot.press("down", "down", "down", "down", "down", "down")
            await pilot.pause()
            title = app.query_one("#selection-title", Static).render()
            assert "Patch: types [notes]" in str(title)
            preview = app.query_one("#diff-view", TextArea)
            patch_diff = preview.text

            await pilot.press("enter")
            await pilot.pause()
            assert tree.cursor_node is patch_node
            assert preview.text == patch_diff

            await pilot.press("right")
            await pilot.pause()
            assert tree.cursor_node is file_node
            assert "example [typing].py" in str(app.query_one("#selection-title", Static).render())
            await pilot.press("right")
            await pilot.pause()
            assert tree.cursor_node is file_node
            assert file_node.is_expanded
            await pilot.press("right")
            await pilot.pause()
            assert tree.cursor_node is hunk_node
            assert "hunk 1" in str(app.query_one("#selection-title", Static).render())
            assert "+after" in preview.text
            assert preview.read_only
            assert preview.show_line_numbers
            assert [str(preview.get_line(row).spans[0].style) for row in range(3)] == [
                "#c678dd",
                "#e06c75",
                "#98c379",
            ]

            await pilot.press("left")
            await pilot.pause()
            assert tree.cursor_node is file_node
            assert "example [typing].py" in preview.text
            await pilot.press("left")
            await pilot.pause()
            assert file_node.is_collapsed
            await pilot.press("right")
            await pilot.pause()
            assert file_node.is_expanded
            assert tree.cursor_node is file_node

    asyncio.run(run_app())


@pytest.mark.parametrize("from_tree", [True, False])
def test_file_view_combines_patch_hunks_and_keeps_patch_actions_separate(from_tree: bool) -> None:
    path = "src/shared.py"

    class FileViewRepository(FixtureRepository):
        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return (
                self._file_change(path, "staged before", "staged after"),
                self._file_change("other.py", "unrelated staged before", "unrelated staged after"),
            )

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return (
                self._file_change(path, "unstaged before", "unstaged after"),
                self._file_change(
                    "other.py", "unrelated unstaged before", "unrelated unstaged after"
                ),
            )

        def load_stack(self) -> tuple[Patch, ...]:
            shared = self._file_change(path, "older before", "older after")
            second = replace(
                shared.hunks[0],
                index=1,
                header="@@ -20 +21 @@",
                diff_text="@@ -20 +21 @@\n-before second\n+after second\n",
                source_start=20,
                target_start=21,
            )
            return (
                Patch(
                    "older",
                    PatchStatus.APPLIED,
                    "",
                    (replace(shared, hunks=(*shared.hunks, second)),),
                ),
                Patch(
                    "newer",
                    PatchStatus.CURRENT,
                    "",
                    (self._file_change(path, "newer before", "newer after"),),
                ),
                Patch(
                    "hidden",
                    PatchStatus.HIDDEN,
                    "",
                    (self._file_change(path, "hidden before", "hidden after"),),
                ),
                Patch(
                    "unrelated",
                    PatchStatus.UNAPPLIED,
                    "",
                    (self._file_change("other.py", "unrelated before", "unrelated after"),),
                ),
                Patch(
                    "queued",
                    PatchStatus.UNAPPLIED,
                    "",
                    (self._file_change(path, "queued before", "queued after"),),
                ),
            )

    async def run_app() -> None:
        repository = FileViewRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            tree = app.query_one("#patch-tree", Tree)
            patch_preview = app.query_one("#diff-view", TextArea)
            file_preview = app.query_one("#file-view", TextArea)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_file and node.data.patch_name == "newer"
            )
            tree.move_cursor(node)
            await pilot.pause()
            (tree if from_tree else patch_preview).focus()
            await pilot.press("f")
            assert file_preview.has_focus and file_preview.read_only
            assert not patch_preview.display
            sections = file_preview.text.split("\n\n")
            assert [section.splitlines()[0] for section in sections] == [
                "Patch: older",
                "Patch: newer",
                "Staged changes",
                "Unstaged changes",
                "Patch: older",
            ]
            assert "+older after" in sections[0]
            assert "+staged after" in sections[2]
            assert "+unstaged after" in sections[3]
            assert "@@ -20 +21 @@\n-before second\n+after second" in sections[4]
            assert "unrelated" not in file_preview.text

            row = file_preview.text.splitlines().index("-newer before")
            file_preview.move_cursor((row, 0))
            await pilot.press("shift+down")
            assert file_preview.selected_text == "-newer before\n+newer after"
            await pilot.press("s", "d", "m", "delete", "enter")
            assert not repository.actions
            assert not repository.discarded_hunks
            assert tree.cursor_node is node
            assert file_preview.has_focus and app.screen is app.screen_stack[0]

            await pilot.press("f")
            assert patch_preview.has_focus and not file_preview.display
            hunk = node.children[0]
            assert hunk.data is not None
            assert patch_preview.text == hunk.data.diff_text
            assert tree.cursor_node is hunk
            assert patch_preview.cursor_location[0] == 2

    asyncio.run(run_app())


def test_file_view_pins_scrolled_off_change_group_labels() -> None:
    path = "shared.py"
    diff_header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    context = "".join(f" context {index}\n" for index in range(30))
    patch = parse_diff("older", diff_header + "@@ -1,31 +1,31 @@\n-one\n+two\n" + context)
    staged = parse_diff(
        "staged",
        diff_header
        + "@@ -1,31 +1,31 @@\n-two\n+three\n"
        + context
        + "@@ -70,31 +70,31 @@\n-before\n+after\n"
        + context,
    )

    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test(size=(110, 24)) as pilot:
            await pilot.pause()
            preview = app.query_one(FilePreview)
            header = app.query_one("#file-sticky-header", Static)
            app.query_one("#diff-view", TextArea).display = False
            preview.display = True
            preview.show_file(path, (Patch("older", PatchStatus.APPLIED, "", patch),), staged, ())
            await pilot.pause()
            assert not header.display
            lines = preview.text.splitlines()
            preview.scroll_to(y=lines.index(" context 10"), animate=False, immediate=True)
            await pilot.pause()
            assert header.display
            labels = str(header.render()).splitlines()
            assert [line.split("─ ")[-1] for line in labels] == ["Patch: older", "Staged changes"]
            assert all("╭" in line and "@@" not in line for line in labels)
            assert (
                header.content_region.x + labels[0].index("Patch: older")
                == preview.content_region.x + preview.gutter_width
            )

            preview.scroll_to(y=lines.index("+after") + 3, animate=False, immediate=True)
            await pilot.pause()
            assert str(header.render()).strip().endswith("Staged changes")
            assert "Patch: older" not in str(header.render())
            preview.scroll_home(animate=False, immediate=True)
            await pilot.pause()
            assert not header.display

    asyncio.run(run_app())


def test_file_view_toggles_to_the_hunk_at_the_current_line() -> None:
    class FileViewRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            header = "diff --git a/shared b/shared\n--- a/shared\n+++ b/shared\n"
            return (
                Patch(
                    "older",
                    PatchStatus.APPLIED,
                    "",
                    parse_diff(
                        "older",
                        header + "@@ -1,5 +1,5 @@\n-old\n+first\n two\n three\n four\n five\n",
                    ),
                ),
                Patch(
                    "newer",
                    PatchStatus.CURRENT,
                    "",
                    parse_diff(
                        "newer", header + "@@ -3,3 +3,3 @@\n three\n-four\n+second\n five\n"
                    ),
                ),
            )

    async def run_app() -> None:
        app = StgLayersApp(FileViewRepository())
        async with app.run_test() as pilot:
            tree = app.query_one("#patch-tree", Tree)
            hunks = {
                node.data.patch_name: node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_hunk and node.data.patch_name in ("older", "newer")
            }
            newer = hunks["newer"]
            assert newer.parent is not None
            newer.parent.expand()
            await pilot.pause()
            tree.move_cursor(newer)
            tree.focus()
            await pilot.press("f")
            file_preview = app.query_one("#file-view", FilePreview)
            assert app.active_preview is file_preview
            assert file_preview.has_focus
            assert "Patch: older" in file_preview.text
            assert file_preview.document.get_line(file_preview.cursor_location[0]) == " three"

            row = file_preview.text.splitlines().index("+first")
            file_preview.move_cursor((row, 0))
            await pilot.press("f")
            patch_preview = app.query_one("#diff-view", TextArea)
            assert app.active_preview is patch_preview
            assert patch_preview.has_focus
            assert tree.cursor_node is hunks["older"]
            assert patch_preview.cursor_location[0] == 2

            await pilot.press("f")
            assert app.active_preview is file_preview
            assert file_preview.has_focus
            assert file_preview.document.get_line(file_preview.cursor_location[0]) == "+first"

    asyncio.run(run_app())


def test_file_view_follows_files_and_closes_for_other_tree_levels() -> None:
    class FileViewRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (
                Patch(
                    "older", PatchStatus.APPLIED, "", (self._file_change("src/shared", "a", "b"),)
                ),
                Patch(
                    "current",
                    PatchStatus.CURRENT,
                    "",
                    (
                        self._file_change("src/shared", "b", "c"),
                        self._file_change("src/other", "d", "e"),
                    ),
                ),
            )

    async def run_app() -> None:
        app = StgLayersApp(FileViewRepository())
        async with app.run_test() as pilot:
            tree = app.query_one("#patch-tree", Tree)
            file_preview = app.query_one("#file-view", FilePreview)
            patch_preview = app.query_one("#diff-view", TextArea)
            nodes = walk_nodes(tree.root)
            older = next(
                node
                for node in nodes
                if node.data and node.data.is_file and node.data.patch_name == "older"
            )
            current = next(
                node
                for node in nodes
                if node.data
                and node.data.is_file
                and node.data.patch_name == "current"
                and node.data.file_path == "src/shared"
            )
            other = next(
                node
                for node in nodes
                if node.data and node.data.is_file and node.data.file_path == "src/other"
            )
            tree.focus()
            tree.move_cursor(older)
            await pilot.press("f")
            assert file_preview.display
            shared_text = file_preview.text
            older_addition = shared_text.splitlines().index("~b")
            current_addition = shared_text.splitlines().index("+c")
            assert str(file_preview.get_line(older_addition).spans[-1].style) == "bold"
            assert str(file_preview.get_line(current_addition).spans[-1].style) == "#98c379"

            def bold_gutter_number(row: int, column_offset: int) -> bool:
                segment = next(
                    iter(file_preview.render_line(row).crop(column_offset, column_offset + 1))
                )
                assert segment.text.isdecimal()
                return bool(segment.style and segment.style.bold)

            assert bold_gutter_number(older_addition, 2)
            assert not bold_gutter_number(current_addition, 4)
            tree.focus()
            tree.move_cursor(current)
            await pilot.pause()
            assert file_preview.display and file_preview.text == shared_text
            assert str(file_preview.get_line(older_addition).spans[-1].style) == "bold"
            assert str(file_preview.get_line(current_addition).spans[-1].style) == "bold"
            assert not bold_gutter_number(older_addition, 2)
            assert bold_gutter_number(current_addition, 4)
            tree.move_cursor(other)
            await pilot.pause()
            assert file_preview.display and file_preview.text != shared_text

            other.expand()
            await pilot.pause()
            group = tree.root.children[0]
            directory = other.parent
            assert directory is not None
            for node in (other.children[0], directory, group):
                tree.move_cursor(node)
                await pilot.pause()
                assert patch_preview.display and not file_preview.display
                assert node.data is not None
                assert patch_preview.text == (node.data.diff_text or "No text diff available.")
                tree.move_cursor(other)
                await pilot.press("f")
                assert file_preview.display
                tree.focus()

    asyncio.run(run_app())


@pytest.mark.parametrize("newest_first", [True, False])
def test_file_view_keys_navigate_file_layers_in_chronological_order(newest_first: bool) -> None:
    path = "src/shared"

    class FileViewRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (
                Patch("older", PatchStatus.APPLIED, "", (self._file_change(path, "zero", "one"),)),
                Patch(
                    "unrelated",
                    PatchStatus.APPLIED,
                    "",
                    (self._file_change("different", "before", "after"),),
                ),
                Patch("current", PatchStatus.CURRENT, "", (self._file_change(path, "one", "two"),)),
                Patch(
                    "queued", PatchStatus.UNAPPLIED, "", (self._file_change(path, "two", "queue"),)
                ),
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return (self._file_change(path, "two", "three"),)

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return (self._file_change(path, "three", "four"),)

    async def run_app() -> None:
        app = StgLayersApp(FileViewRepository())
        async with app.run_test() as pilot:
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if not newest_first:
                await set_display_order(pilot)
            files = {
                node.data.patch_name or node.data.change_area: node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_file and node.data.file_path == path
            }
            older = files["older"]
            current = files["current"]
            tree.move_cursor(older)
            await pilot.press("f")
            preview = app.query_one("#file-view", FilePreview)
            assert current.parent is not None
            current.parent.collapse()
            await pilot.press("t", "p")
            assert tree.cursor_node is older
            assert not app.tree_pane.display

            for layer, addition in (
                ("current", "~two"),
                ("staged", "~three"),
                ("unstaged", "+four"),
            ):
                await pilot.press("n")
                assert tree.cursor_node is files[layer]
                assert app.tree_pane.display
                assert preview.has_focus
                row = preview.text.splitlines().index(addition)
                assert str(preview.get_line(row).spans[-1].style) == "bold"

            await pilot.press("n")
            assert tree.cursor_node is files["unstaged"]
            for layer in ("staged", "current", "older", "older"):
                await pilot.press("p")
                assert tree.cursor_node is files[layer]
                assert preview.has_focus

    asyncio.run(run_app())


def test_file_view_collapses_consecutive_temporary_pairs_for_display() -> None:
    one = (None, 1, 2)
    two = (None, 2, None)
    three = (None, 3, None)
    added_one = _HunkRow("+one", (None, 1, None), one, layer=0)
    removed_one = _HunkRow("-one", (None, None, 2), one, layer=1)
    added_two = _HunkRow("+two", two, two, layer=0)
    removed_two = _HunkRow("-two", two, two, layer=1)
    added_three = _HunkRow("+three", three, three, layer=0)
    removed_three = _HunkRow("-three", three, three, layer=1)
    later_numbers = (None, None, 2)
    later_addition = _HunkRow("+later", later_numbers, later_numbers, layer=1)
    later_removal = _HunkRow("-later", later_numbers, later_numbers, layer=2)
    context = _HunkRow(" context", (3, 4, 4), (3, 4, 4))
    block = _HunkBlock(
        [],
        [
            added_one,
            removed_one,
            added_two,
            removed_two,
            later_addition,
            later_removal,
            context,
            added_three,
            removed_three,
        ],
        1,
    )
    assert list(block.display_rows()) == [
        _HunkRow("~one", one, one, layer=0, removing_layer=1),
        _HunkRow("~two", two, two, layer=0, removing_layer=1),
        _HunkRow("~later", later_numbers, later_numbers, layer=1, removing_layer=2),
        context,
        _HunkRow("~three", three, three, layer=0, removing_layer=1),
    ]


def test_file_view_extends_aligned_block_with_an_add_remove_pair() -> None:
    temporary_numbers = (None, 2, None, None)
    shared_numbers = (3, 4, 3, 3)
    first = [
        _HunkRow("+temporary", temporary_numbers, temporary_numbers),
        _HunkRow("-temporary", temporary_numbers, temporary_numbers),
        _HunkRow(" shared", (3, 4, 3, None), shared_numbers),
    ]
    second = [
        _HunkRow(" shared", (None, None, 3, 3), shared_numbers),
        _HunkRow("+new", (None, None, None, 4), (None, None, None, 4)),
    ]
    assert _align_rows(first, second) == [
        *first[:2],
        _HunkRow(" shared", shared_numbers, shared_numbers),
        second[1],
    ]


def test_file_view_aligns_edits_from_different_layers_between_shared_rows() -> None:
    before = _HunkRow(" before", (1, 1, 1), (1, 1, 1))
    after = _HunkRow(" after", (3, 2, 3), (3, 2, 3))
    removed = _HunkRow("-old", (2, None, None), (2, None, None), layer=0)
    added = _HunkRow("+new", (None, None, 2), (None, None, 2), layer=1)

    first = [before, removed, after]
    second = [before, added, after]
    assert _align_rows(first, second) == [before, removed, added, after]
    assert _align_rows(second, first) == [before, removed, added, after]


def test_file_view_aligns_through_an_intermediate_patch_before_sorting() -> None:
    path = "file"

    def changes(diff: str) -> tuple[FileChange, ...]:
        return parse_diff("file view test", diff)

    preview = FilePreview()
    preview.show_file(
        path,
        (
            Patch(
                "create",
                PatchStatus.APPLIED,
                "",
                changes(
                    "diff --git a/file b/file\n--- /dev/null\n+++ b/file\n"
                    "@@ -0,0 +1,4 @@\n+one\n+two\n+old doc\n+four\n"
                ),
            ),
            Patch(
                "edit",
                PatchStatus.APPLIED,
                "",
                changes(
                    "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
                    "@@ -2,3 +2,3 @@\n two\n-old doc\n+new doc\n four\n"
                ),
            ),
            Patch(
                "prepend",
                PatchStatus.CURRENT,
                "",
                changes(
                    "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
                    "@@ -1,4 +1,5 @@\n+bootstrap\n one\n two\n new doc\n four\n"
                ),
            ),
        ),
        (),
        (),
    )

    assert len(preview.text.split("\n\n")) == 1
    assert [row for row in preview.text.splitlines() if row.startswith("Patch: ")] == [
        "Patch: create",
        "Patch: edit",
        "Patch: prepend",
    ]
    assert "+bootstrap\n+one\n+two\n~old doc\n+new doc\n+four" in preview.text


def test_file_view_aligns_hunks_and_shows_only_their_line_numbers() -> None:
    def changes(diff: str) -> tuple[FileChange, ...]:
        return parse_diff(
            "file view test", "diff --git a/file b/file\n--- a/file\n+++ b/file\n" + diff
        )

    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            preview = app.query_one("#file-view", FilePreview)
            preview.display = True
            app.query_one("#diff-view", TextArea).display = False
            preview.show_file(
                "file",
                (
                    Patch(
                        "insert",
                        PatchStatus.APPLIED,
                        "",
                        changes("@@ -1,0 +2 @@\n+inserted\n"),
                    ),
                    Patch(
                        "replace",
                        PatchStatus.CURRENT,
                        "",
                        changes(
                            "@@ -1,6 +1,6 @@\n original-one\n inserted\n"
                            "-original-two\n+replacement\n"
                            " original-three\n original-four\n original-five\n"
                        ),
                    ),
                ),
                changes(
                    "@@ -3 +2,0 @@\n-replacement\n"
                    "@@ -5,2 +4,2 @@ a long hunk header that wraps in the preview"
                    "\n original-four\n-original-five\n+staged-five\n"
                ),
                (),
            )
            await pilot.pause()
            first_block = preview.text.split("\n\n")[0]
            assert "Patch: insert" in first_block
            assert "Patch: replace" in first_block
            assert first_block.splitlines().count("+inserted") == 1
            assert " inserted" not in first_block.splitlines()
            assert first_block.splitlines().count("Staged changes") == 1
            headers = first_block.splitlines()
            staged_header = headers.index("Staged changes")
            assert all(
                line.startswith("@@") for line in headers[staged_header + 1 : staged_header + 3]
            )
            assert first_block.splitlines().count("~replacement") == 1
            expected = {
                " original-one": (None, 1, 1, None),
                "+inserted": (None, 2, 2, None),
                "-original-two": (None, 3, None, None),
                "~replacement": (None, None, 3, None),
                " original-three": (None, 4, 4, None),
                " original-four": (None, 5, 5, 4),
                "-original-five": (None, 6, 6, None),
                "+staged-five": (None, None, None, 5),
            }
            guides = {
                "Patch: insert": "  ╭───── ",
                "Patch: replace": "  │ ╭─── ",
                "Staged changes": "  │ │ ╭─ ",
            }
            lines = preview.text.splitlines()
            for change, color in (
                ("~replacement", "#7f848e"),
                ("+inserted", "#98c379"),
                ("-original-two", "#e06c75"),
                ("+staged-five", "#98c379"),
            ):
                assert str(preview.get_line(lines.index(change)).spans[-1].style) == color

            header_guide = ""
            for row, line in enumerate(lines):
                numbers = expected.get(line, (None,) * 4)
                gutter = " ".join(" " if number is None else str(number) for number in numbers)
                guide = guides.get(line, gutter + "  ")
                if line.startswith("@@"):
                    guide = header_guide
                elif line in guides:
                    header_guide = guide.replace("╭", "│").replace("─", " ")
                assert preview.render_line(row).text[: preview.gutter_width] == guide
            assert not any(character in preview.text for character in "╭─│")

            preview.soft_wrap = True
            await pilot.pause()
            wrapped_header = staged_header + 2
            assert preview.wrapped_document.get_offsets(wrapped_header)
            first_row = preview.wrapped_document.location_to_offset((wrapped_header, 0)).y
            gutter_width = preview.gutter_width
            assert (
                preview.render_line(first_row + 1 - preview.scroll_offset.y).text[:gutter_width]
                == "  │ │ │  "
            )

    asyncio.run(run_app())


def test_view_settings_word_wrap_persists_across_hunk_navigation() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            tree.move_cursor(tree.root)
            preview.focus()
            assert not preview.soft_wrap
            text = preview.text
            await pilot.press("w")
            assert not preview.soft_wrap
            await pilot.press("v")
            assert not app.screen.query_one("#diff-word-wrap", Checkbox).value
            await pilot.click("#diff-word-wrap")
            await pilot.press("escape")
            assert not preview.soft_wrap

            await pilot.press("v")
            await pilot.click("#diff-word-wrap")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert preview.soft_wrap
            assert preview.text == text
            assert preview.has_focus
            await pilot.press("n")
            await pilot.pause()
            assert preview.soft_wrap
            text = preview.text
            await pilot.press("v")
            assert app.screen.query_one("#diff-word-wrap", Checkbox).value
            await pilot.click("#diff-word-wrap")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert not preview.soft_wrap
            assert preview.text == text
            assert preview.has_focus

    asyncio.run(run_app())


def test_diff_preview_gutter_uses_old_and_new_hunk_line_numbers() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            preview = app.query_one("#diff-view", TextArea)
            diff = (
                "--- a/file\n"
                "+++ b/file\n"
                "@@ -97,2 +1001,3 @@\n"
                " context " + "long line " * 10 + "\n"
                "-removed\n"
                "+added\n"
                "+new last line\n"
                "\\ No newline at end of file\n"
                "@@ -200 +5000 @@\n"
                " next hunk\n"
                "@@ -0,0 +1 @@\n"
                "+new file\n"
                "@@ -401 +0,0 @@\n"
                "-deleted file\n"
            )
            preview.load_text(diff)
            await pilot.pause()
            gutters = [
                preview.render_line(row).text[: preview.gutter_width]
                for row in range(preview.document.line_count)
            ]
            assert gutters == [
                "           ",
                "           ",
                "           ",
                "  97 1001  ",
                "  98       ",
                "     1002  ",
                "     1003  ",
                "           ",
                "           ",
                " 200 5000  ",
                "           ",
                "        1  ",
                "           ",
                " 401       ",
                "           ",
            ]

            preview.soft_wrap = True
            await pilot.pause()
            first_row = preview.wrapped_document.location_to_offset((3, 0)).y
            assert preview.wrapped_document.get_offsets(3)
            scroll_y = preview.scroll_offset.y
            assert preview.render_line(first_row - scroll_y).text.startswith("  97 1001  ")
            assert preview.render_line(first_row + 1 - scroll_y).text.startswith("           ")
            assert preview.text == diff
            preview.load_text("No text diff available.")
            await pilot.pause()
            assert not preview.render_line(0).text[: preview.gutter_width].strip()

    asyncio.run(run_app())


def test_diff_preview_can_focus_and_scroll_without_editing() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            original_text = "\n".join(f"+added line {index}" for index in range(100))
            preview.load_text(original_text)
            tree.focus()
            await pilot.press("tab")
            await pilot.pause()

            assert preview.has_focus
            assert preview.read_only
            await pilot.press("pagedown")
            await pilot.pause()
            assert preview.scroll_y > 0
            await pilot.press("a")
            assert preview.text == original_text

    asyncio.run(run_app())


def test_app_shows_empty_staged_and_unstaged_sections() -> None:
    class EmptyRepository(FixtureRepository):
        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

    async def run_app() -> None:
        app = StgLayersApp(EmptyRepository())
        async with app.run_test():
            tree = app.query_one("#patch-tree", Tree)
            assert "No staged changes." in str(tree.root.children[1].children[0].label)
            assert "No unstaged changes." in str(tree.root.children[0].children[0].label)
            assert tree.root.children[1].is_expanded
            assert tree.root.children[2].is_expanded

    asyncio.run(run_app())


def test_enter_advances_through_files_in_the_source_group() -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository(
            unstaged=(
                FixtureRepository()._file_change("first.py", "old first", "new first"),
                FixtureRepository()._file_change("second.py", "old second", "new second"),
            )
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            first_file = tree.root.children[0].children[0]
            tree.focus()
            tree.move_cursor(first_file)
            await pilot.press("enter")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.file_path == "second.py"
            await pilot.press("enter")
            await pilot.pause()

            assert repository.actions == [
                ("stage_files", "first.py", None),
                ("stage_files", "second.py", None),
            ]
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.title == "Unstaged changes"

    asyncio.run(run_app())


def test_enter_advances_while_unstaging_files() -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository(
            staged=(
                FixtureRepository()._file_change("first.py", "old first", "new first"),
                FixtureRepository()._file_change("second.py", "old second", "new second"),
            )
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            first_file = tree.root.children[1].children[0]
            tree.move_cursor(first_file)
            tree.focus()
            await pilot.press("enter")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.file_path == "second.py"
            await pilot.press("enter")
            await pilot.pause()

            assert repository.actions == [
                ("unstage_files", "first.py", None),
                ("unstage_files", "second.py", None),
            ]
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.title == "Staged changes"

    asyncio.run(run_app())


def test_staging_hunk_refreshes_preview_and_preserves_expanded_file() -> None:
    async def run_app() -> None:
        first_hunk = DiffHunk(
            index=0,
            header="@@ -1 +1 @@ first",
            diff_text="@@ -1 +1 @@ first\n-old first\n+new first\n",
            source_start=1,
            source_length=1,
            target_start=1,
            target_length=1,
        )
        second_hunk = DiffHunk(
            index=1,
            header="@@ -10 +10 @@ second",
            diff_text="@@ -10 +10 @@ second\n-old second\n+new second\n",
            source_start=10,
            source_length=1,
            target_start=10,
            target_length=1,
        )
        change = MutableFixtureRepository._file_with_hunks(
            "multi.txt",
            (first_hunk, second_hunk),
        )
        repository = MutableFixtureRepository(unstaged=(change,))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            file_node = tree.root.children[0].children[0]
            tree.move_cursor(file_node)
            tree.focus()
            await pilot.press("right", "right")
            await pilot.press("enter")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.change_area == "unstaged"
            assert selected.data.hunk_index == 0
            assert selected.data.hunk_key == hunk_key(second_hunk.diff_text)
            unstaged_file = tree.root.children[0].children[0]
            assert unstaged_file.is_expanded
            assert "+new second" in app.query_one("#diff-view", TextArea).text
            assert "Unstaged changes / multi.txt / hunk 1" in str(
                app.query_one("#selection-title", Static).render()
            )

            await pilot.press("enter")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.title == "Unstaged changes"
            assert repository.actions == [
                ("stage_hunk", "multi.txt", 0),
                ("stage_hunk", "multi.txt", 0),
            ]

    asyncio.run(run_app())


def test_move_progress_and_reload_failure_status() -> None:
    class FailingReloadRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            if self.actions:
                raise RepositoryError("reload failed")
            return super().load_stack()

    async def run_app() -> None:
        app = StgLayersApp(FailingReloadRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            tree.move_cursor(tree.root.children[0].children[0])
            tree.focus()
            messages: list[str] = []
            app._show_status = lambda message: messages.append(message)
            await pilot.press("ctrl+down")
            await pilot.pause()
            assert messages == ["Moving unstaged.py down...", "Error: reload failed"]

    asyncio.run(run_app())


def test_ctrl_down_moves_file_from_unstaged_to_staged_then_current_patch() -> None:
    async def run_app() -> None:
        change = FixtureRepository()._file_change("moving.py", "old", "new")
        repository = MutableFixtureRepository(unstaged=(change,))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.move_cursor(tree.root.children[0].children[0])
            tree.focus()
            await pilot.press("ctrl+down")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            status = app.query_one("#status", Static)
            assert str(status.render()) == "Staged moving.py."
            assert selected.data.change_area == "staged"
            assert selected.data.file_path == "moving.py"
            await pilot.press("ctrl+down")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.patch_name == "types [notes]"
            assert selected.data.file_path == "moving.py"
            assert repository.moved_files == ["moving.py"]
            assert str(status.render()) == "Moved moving.py to patch types [notes]."

    asyncio.run(run_app())


def test_ctrl_up_and_down_move_hunks_between_changes_and_follow_selection() -> None:
    async def run_app() -> None:
        hunk = DiffHunk(
            index=0,
            header="@@ -1 +1 @@",
            diff_text="@@ -1 +1 @@\n-old\n+new\n",
            source_start=1,
            source_length=1,
            target_start=1,
            target_length=1,
        )
        change = MutableFixtureRepository._file_with_hunks("move.txt", (hunk,))
        repository = MutableFixtureRepository(unstaged=(change,))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            unstaged_file = tree.root.children[0].children[0]
            tree.move_cursor(unstaged_file)
            tree.focus()
            await pilot.press("right", "right")
            await pilot.press("ctrl+down")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.change_area == "staged"
            assert selected.data.file_path == "move.txt"
            assert selected.data.hunk_index == 0
            assert "+new" in app.query_one("#diff-view", TextArea).text

            await pilot.press("ctrl+up")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.change_area == "unstaged"
            assert selected.data.file_path == "move.txt"
            assert selected.data.hunk_index == 0
            assert "+new" in app.query_one("#diff-view", TextArea).text

    asyncio.run(run_app())


def test_ctrl_shortcuts_follow_reversed_tree_direction() -> None:
    async def run_app() -> None:
        moving_file = FixtureRepository()._file_change("moving.py", "old", "new")
        repository = MutableFixtureRepository(staged=(moving_file,))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            await set_display_order(pilot)
            await pilot.pause()

            tree = app.query_one("#patch-tree", Tree)
            staged_file = tree.root.children[1].children[0]
            tree.move_cursor(staged_file)
            tree.focus()
            await pilot.press("ctrl+up")
            await pilot.pause()

            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.patch_name == "types [notes]"
            assert selected.data.file_path == "moving.py"
            assert repository.moved_files == ["moving.py"]

            await pilot.press("ctrl+down")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.change_area == "staged"
            assert selected.data.file_path == "moving.py"
            assert repository.spilled_files == ["moving.py"]

            await pilot.press("ctrl+down")
            await pilot.pause()
            selected = tree.cursor_node
            assert selected is not None and selected.data is not None
            assert selected.data.change_area == "unstaged"
            assert selected.data.file_path == "moving.py"
            assert repository.actions[-1] == ("unstage_files", "moving.py", None)

    asyncio.run(run_app())


def test_patch_management_shortcuts_and_delete_confirmation() -> None:
    class PatchRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (
                Patch("hidden", PatchStatus.HIDDEN, "", ()),
                *super().load_stack(),
            )

    async def run_app() -> None:
        repository = PatchRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            tree.move_cursor(tree.root.children[2].children[0])
            await pilot.pause()
            assert {"e", "m", "delete"} <= app.screen.active_bindings.keys()
            await pilot.press("c", "shift+c", "h", "shift+h", "p", "shift+p")
            assert repository.patch_operations == []
            assert repository.patch_pushes == repository.patch_pops == []
            for key in ("c", "h"):
                await pilot.press("space", key)
                await pilot.pause()
            tree.move_cursor(tree.root.children[2].children[1])
            await pilot.pause()
            await pilot.press("space", "H")
            await pilot.pause()
            tree.move_cursor(tree.root.children[2].children[0])
            await pilot.pause()
            name = "types [notes]"
            assert repository.patch_operations == [
                ("commit", name),
                ("hide", name),
                ("unhide", "hidden"),
            ]

            await pilot.press("delete")
            assert isinstance(app.screen, DeletePatchDialog)
            summary = app.screen.query_one("#delete-stat", VerticalScroll).query_one(Static)
            assert "types [notes].txt" in str(summary.render())
            assert "1 insertion(+)" in str(summary.render())
            assert len(repository.patch_operations) == 3
            await pilot.click("#cancel-delete")
            await pilot.pause()
            assert len(repository.patch_operations) == 3

            await pilot.press("delete")
            await pilot.press("escape")
            await pilot.pause()
            assert len(repository.patch_operations) == 3

            await pilot.press("delete")
            await pilot.click("#confirm-delete")
            await pilot.pause()
            assert repository.patch_operations[-1] == ("delete", name)
            assert not isinstance(app.screen, DeletePatchDialog)

            tree.move_cursor(tree.root.children[2].children[0].children[0])
            await pilot.pause()
            assert {"c", "e", "h", "shift+h", "delete"}.isdisjoint(app.screen.active_bindings)
            await pilot.press("c", "h", "shift+h", "delete", "shift+c")
            assert len(repository.patch_operations) == 4

    asyncio.run(run_app())


def test_conflicting_commit_offers_undo() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        repository.conflict_on_push = True
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            tree.move_cursor(tree.root.children[2].children[0])
            await pilot.press("space", "c")
            await pilot.pause()
            assert isinstance(app.screen, ConflictDialog)
            await pilot.click("#undo-conflict")
            await pilot.pause()
            assert repository.undo_count == 1
            assert not repository.conflicted

    asyncio.run(run_app())


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("unstaged", [False, True])
def test_create_patch_dialog_defaults(staged: bool, unstaged: bool) -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            staged=fixture.load_staged_changes() if staged else (),
            unstaged=fixture.load_unstaged_changes() if unstaged else (),
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("n")
            message = app.screen.query_one("#patch-message", TextArea)
            assert message.has_focus and message.cursor_location == (4, 0)
            index = app.screen.query_one("#include-staged", Checkbox)
            worktree = app.screen.query_one("#include-unstaged", Checkbox)
            assert (index.disabled, index.value) == (not staged, staged)
            assert (worktree.disabled, worktree.value) == (not unstaged, unstaged and not staged)
            await pilot.press("escape")
            assert not repository.created_messages

    asyncio.run(run_app())


def test_create_patch_dialog_passes_edited_template_to_repository() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#patch-tree", Tree).focus()
            await pilot.press("n")
            await pilot.pause()

            message = app.screen.query_one("#patch-message", TextArea)
            assert message.text == repository.stg.new_patch_template()
            edited_message = "Patch: dialog-created\nAuthor: Test <test@example.invalid>\n"
            message.load_text(edited_message)
            await pilot.click("#create-patch")
            await pilot.pause()

            assert repository.created_messages == [edited_message]
            assert not list(app.query("#patch-message"))

    asyncio.run(run_app())


def test_create_patch_dialog_can_be_cancelled() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#patch-tree", Tree).focus()
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()

            assert repository.created_messages == []
            assert not list(app.query("#patch-message"))
            assert "cancelled" in str(app.query_one("#status", Static).render()).lower()

    asyncio.run(run_app())


def test_edit_selected_patch_opens_template_and_updates_patch_message() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            patch_node = tree.root.children[2].children[0]
            tree.move_cursor(patch_node)
            await pilot.press("e")
            await pilot.pause()

            dialog = app.screen
            message = dialog.query_one("#patch-message", TextArea)
            assert message.text == repository.stg.edit_patch_template("types [notes]")
            edited_message = "Patch: types [notes]\n\nEdited patch body\n"
            message.load_text(edited_message)
            await pilot.click("#create-patch")
            await pilot.pause()

            assert repository.edited_patches == [("types [notes]", edited_message)]

    asyncio.run(run_app())


def test_edit_patch_is_ignored_when_a_file_is_selected_and_cancel_works() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            file_node = tree.root.children[2].children[0].children[0]
            tree.move_cursor(file_node)
            await pilot.press("e")
            await pilot.pause()
            assert app.screen is app.screen_stack[0]

            patch_node = tree.root.children[2].children[0]
            tree.move_cursor(patch_node)
            await pilot.press("e")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()

            assert repository.edited_patches == []
            assert "cancelled" in str(app.query_one("#status", Static).render()).lower()

    asyncio.run(run_app())


def test_ctrl_down_moves_staged_file_and_hunk_to_current_patch() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            staged_file = tree.root.children[1].children[0]
            tree.move_cursor(staged_file)
            await pilot.press("ctrl+down")
            await pilot.pause()

            assert repository.moved_files == ["staged.py"]

            staged_file = tree.root.children[1].children[0]
            staged_file.expand()
            staged_hunk = staged_file.children[0]
            tree.move_cursor(staged_hunk)
            await pilot.press("ctrl+down")
            patch_node = tree.root.children[2].children[0]
            tree.move_cursor(patch_node)
            await pilot.press("ctrl+down")
            assert repository.moved_files == ["staged.py"]

    asyncio.run(run_app())


def test_ctrl_up_spills_current_patch_file_and_hunk() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            current_patch_file = tree.root.children[2].children[0].children[0]
            tree.move_cursor(current_patch_file)
            await pilot.press("ctrl+up")
            await pilot.pause()
            assert repository.spilled_files == ["example [typing].py"]

            current_patch_file = tree.root.children[2].children[0].children[0]
            current_patch_file.expand()
            tree.move_cursor(current_patch_file.children[0])
            await pilot.press("ctrl+up")
            staged_file = tree.root.children[1].children[0]
            tree.move_cursor(staged_file)
            await pilot.press("ctrl+up")
            assert repository.spilled_files == ["example [typing].py"]

    asyncio.run(run_app())


def test_ctrl_up_down_move_selected_hunks_between_adjacent_patches() -> None:
    async def run_app() -> None:
        repository = PatchChangeFixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            patch_stack = tree.root.children[2]
            older_patch = next(
                node
                for node in patch_stack.children
                if node.data is not None and node.data.patch_name == "older"
            )
            older_file = older_patch.children[0]
            older_file.expand()
            await pilot.pause()
            selected_hunk = older_file.children[0]
            selected_hunk_data = selected_hunk.data
            assert selected_hunk_data is not None
            tree.move_cursor(selected_hunk)

            await pilot.press("ctrl+up")
            await pilot.pause()

            selected_node = tree.cursor_node
            assert selected_node is not None
            selected = selected_node.data
            assert selected is not None
            assert selected.patch_name == "current"
            assert selected.file_path == "shared.py"
            assert selected.hunk_key == hunk_key(
                repository.patch_files["current"][0].hunks[0].diff_text
            )
            assert repository.patch_change_moves == [
                ("older", "shared.py", True, selected_hunk_data.diff_text)
            ]

            await pilot.press("ctrl+down")
            await pilot.pause()
            selected_node = tree.cursor_node
            assert selected_node is not None
            selected = selected_node.data
            assert selected is not None
            assert selected.patch_name == "older"
            assert repository.patch_change_moves[-1][2] is False

            await set_display_order(pilot)
            await pilot.pause()
            patch_stack = tree.root.children[0]
            older_patch = next(
                node
                for node in patch_stack.children
                if node.data is not None and node.data.patch_name == "older"
            )
            older_file = older_patch.children[0]
            older_file.expand()
            await pilot.pause()
            tree.move_cursor(older_file.children[0])
            await pilot.press("ctrl+down")
            await pilot.pause()

            assert repository.patch_change_moves[-1][2] is True
            selected_node = tree.cursor_node
            assert selected_node is not None
            selected = selected_node.data
            assert selected is not None
            assert selected.patch_name == "current"

    asyncio.run(run_app())


def test_ctrl_up_and_down_move_selected_patch_one_step_in_each_order() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            patch_node = tree.root.children[2].children[0]
            tree.move_cursor(patch_node)
            tree.focus()
            await pilot.press("ctrl+up")
            await pilot.pause()
            await pilot.press("ctrl+down")
            await pilot.pause()

            assert repository.patch_moves == [
                ("types [notes]", True),
                ("types [notes]", False),
            ]

            await set_display_order(pilot)
            await pilot.pause()
            patch_node = tree.root.children[0].children[0]
            tree.move_cursor(patch_node)
            await pilot.press("ctrl+up")
            await pilot.pause()
            await pilot.press("ctrl+down")
            await pilot.pause()

            assert repository.patch_moves == [
                ("types [notes]", True),
                ("types [notes]", False),
                ("types [notes]", False),
                ("types [notes]", True),
            ]

    asyncio.run(run_app())


def test_conflicting_patch_reorder_offers_undo() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        repository.conflict_on_older_move = True
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            patch_node = tree.root.children[2].children[0]
            tree.move_cursor(patch_node)
            tree.focus()
            await pilot.press("ctrl+down")
            await pilot.pause()

            assert app.screen.query_one("#undo-conflict")
            await pilot.click("#undo-conflict")
            await pilot.pause()
            assert repository.undo_count == 1
            assert not repository.conflicted
            assert app.screen is app.screen_stack[0]

    asyncio.run(run_app())


def test_stash_restore_conflict_refresh_retains_recovery_stash() -> None:
    class PatchOperationRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (Patch("queued", PatchStatus.UNAPPLIED, "", ()),)

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def patch_operation(self, operation: str, patch_name: str | None = None) -> None:
            super().patch_operation(operation, patch_name)
            if operation == "push":
                self.conflicted = False
                self.pending_stash_reference = "stash-commit"
                self.restore_stash_conflict = True
                raise RepositoryError("Stash restoration conflict")

    async def run_app() -> None:
        repository = PatchOperationRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.move_cursor(tree.root.children[2].children[0])
            tree.focus()
            await pilot.press("space", "p")
            await pilot.pause()

            dialog = app.screen
            assert isinstance(dialog, ConflictDialog)
            description = str(dialog.query_one("#conflict-description", Static).render())
            assert "stash-commit" in description
            await pilot.click("#refresh-conflict")
            await pilot.pause()

            assert app.screen is app.screen_stack[0]
            assert "stash-commit was retained" in str(app.query_one("#status", Static).render())
            assert not repository.stack_operation_pending

    asyncio.run(run_app())


def test_push_and_pop_selected_patches_from_selection_menu() -> None:
    class PatchOperationRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (
                Patch("older", PatchStatus.APPLIED, "", ()),
                Patch("current", PatchStatus.CURRENT, "", ()),
                Patch("queued", PatchStatus.UNAPPLIED, "", ()),
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

    async def run_app() -> None:
        repository = PatchOperationRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            nodes = {
                node.data.patch_name: node
                for node in tree.root.children[2].children
                if node.data is not None
            }
            tree.move_cursor(nodes["queued"])
            tree.focus()
            await pilot.press("space", "P")
            assert repository.patch_pops == []
            await pilot.press("escape")
            await pilot.press("space", "p")
            await pilot.pause()
            assert repository.patch_pushes == ["queued"]

            nodes = {
                node.data.patch_name: node
                for node in tree.root.children[2].children
                if node.data is not None
            }
            tree.move_cursor(nodes["current"])
            await pilot.press("space", "p")
            assert repository.patch_pushes == ["queued"]
            await pilot.press("escape")
            await pilot.press("space", "P")
            await pilot.pause()
            assert repository.patch_pops == ["current"]

    asyncio.run(run_app())


def test_conflicting_patch_push_offers_undo() -> None:
    class PatchOperationRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return (Patch("queued", PatchStatus.UNAPPLIED, "", ()),)

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

    async def run_app() -> None:
        repository = PatchOperationRepository()
        repository.conflict_on_push = True
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.move_cursor(tree.root.children[2].children[0])
            tree.focus()
            await pilot.press("space", "p")
            await pilot.pause()

            assert app.screen.query_one("#undo-conflict")
            await pilot.click("#undo-conflict")
            await pilot.pause()
            assert repository.undo_count == 1
            assert not repository.conflicted

    asyncio.run(run_app())


def test_repository_conflict_locks_actions_until_refresh() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        repository.conflicted = True
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            listing = app.screen.query_one("#conflicting-files").query_one(Static)
            assert str(listing.render()) == (
                "both modified: src/conflict.py\nboth added: other [conflict].txt"
            )
            assert app.screen.query_one("#refresh-conflict")
            await pilot.press("enter")
            await pilot.pause()
            assert repository.actions == []

            repository.conflicted = False
            await pilot.click("#refresh-conflict")
            await pilot.pause()
            assert app.screen is app.screen_stack[0]
            assert app._loaded_data is not None

    asyncio.run(run_app())


def test_conflict_dialog_polls_for_resolved_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ConflictDialog, "POLL_INTERVAL", 0.02)

    class ResolvingRepository(FixtureRepository):
        conflicts: tuple[FileConflict, ...] = (
            FileConflict("one.txt", "both modified"),
            FileConflict("two.txt", "both added"),
        )

        def conflicting_files(self) -> tuple[FileConflict, ...]:
            return self.conflicts

    async def run_app() -> None:
        repository = ResolvingRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            dialog = app.screen
            assert isinstance(dialog, ConflictDialog)
            listing = dialog.query_one("#conflict-listing", Static)

            async def wait_for_listing(expected: str) -> None:
                async with asyncio.timeout(3):
                    while str(listing.render()) != expected:
                        await pilot.pause(0.02)

            repository.conflicts = repository.conflicts[1:]
            await wait_for_listing("✓ both modified: one.txt\nboth added: two.txt")
            repository.conflicts = ()
            await wait_for_listing("✓ both modified: one.txt\n✓ both added: two.txt")
            assert app.screen is dialog
            await pilot.click("#refresh-conflict")
            await pilot.pause()
            assert app.screen is app.screen_stack[0]

    asyncio.run(run_app())


def test_repository_conflict_detected_before_mutating_action() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.move_cursor(tree.root.children[0].children[0])
            tree.focus()
            repository.conflicted = True
            await pilot.press("enter")
            await pilot.pause()

            assert isinstance(app.screen, ConflictDialog)
            assert app.screen.query_one("#refresh-conflict")
            assert repository.actions == []
            repository.conflicted = False
            await pilot.click("#refresh-conflict")
            await pilot.pause()
            assert app.screen is app.screen_stack[0]

    asyncio.run(run_app())


def test_view_settings_controls_section_and_patch_order() -> None:
    class MultiplePatchRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(name=name, status=PatchStatus.APPLIED, description="", files=())
                for name in ("oldest", "middle", "newest")
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

    async def run_app() -> None:
        app = StgLayersApp(MultiplePatchRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            assert [str(node.label) for node in tree.root.children] == [
                "Unstaged changes",
                "Staged changes",
                "Patch stack",
            ]
            patch_stack = tree.root.children[2]
            assert all(node.data is not None for node in patch_stack.children)
            assert [node.data.patch_name for node in patch_stack.children if node.data] == [
                "newest",
                "middle",
                "oldest",
            ]

            await pilot.press("shift+r")
            assert app.newest_first
            assert app.screen is app.screen_stack[0]

            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            await pilot.press("v")
            assert isinstance(app.screen, ViewSettingsDialog)
            assert app.screen.query_one("#newest-first", RadioButton).value
            await pilot.click("#oldest-first")
            await pilot.press("escape")
            assert app.newest_first
            assert preview.has_focus

            await set_display_order(pilot)
            assert [str(node.label) for node in tree.root.children] == [
                "Patch stack",
                "Staged changes",
                "Unstaged changes",
            ]
            patch_stack = tree.root.children[0]
            assert all(node.data is not None for node in patch_stack.children)
            assert [node.data.patch_name for node in patch_stack.children if node.data] == [
                "oldest",
                "middle",
                "newest",
            ]
            assert "oldest first" in str(app.query_one("#status", Static).render())

            await pilot.press("v")
            assert app.screen.query_one("#oldest-first", RadioButton).value
            await pilot.click("#newest-first")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert [str(node.label) for node in tree.root.children] == [
                "Unstaged changes",
                "Staged changes",
                "Patch stack",
            ]
            assert "newest first" in str(app.query_one("#status", Static).render())

    asyncio.run(run_app())


def test_view_settings_filters_patch_statuses_and_reports_omissions() -> None:
    class MultiplePatchRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(name=name, status=status, description="", files=())
                for name, status in (
                    ("hidden-one", PatchStatus.HIDDEN),
                    ("applied", PatchStatus.APPLIED),
                    ("current", PatchStatus.CURRENT),
                    ("unapplied", PatchStatus.UNAPPLIED),
                    ("hidden-two", PatchStatus.HIDDEN),
                )
            )

    async def run_app() -> None:
        app = StgLayersApp(MultiplePatchRepository())
        async with app.run_test() as pilot:
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()

            def stack_rows() -> list[str]:
                stack = next(
                    node for node in tree.root.children if str(node.label) == "Patch stack"
                )
                return [
                    node.data.patch_name if node.data and node.data.patch_name else str(node.label)
                    for node in stack.children
                ]

            assert stack_rows() == ["hidden-two", "unapplied", "current", "applied", "hidden-one"]

            await pilot.press("v")
            assert app.screen.query_one("#show-hidden", Checkbox).value
            assert app.screen.query_one("#show-unapplied", Checkbox).value
            await pilot.click("#show-hidden")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert stack_rows() == ["unapplied", "current", "applied", "2 Hidden patches not shown"]

            await pilot.press("v")
            assert not app.screen.query_one("#show-hidden", Checkbox).value
            await pilot.click("#show-unapplied")
            await pilot.click("#oldest-first")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            expected = [
                "applied",
                "current",
                "2 Hidden patches not shown",
                "1 Unapplied patches not shown",
            ]
            assert stack_rows() == expected
            await pilot.press("r")
            await pilot.pause()
            assert stack_rows() == expected

            await pilot.press("v")
            await pilot.click("#show-hidden")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert stack_rows() == ["hidden-one", "applied", "current", "hidden-two", expected[-1]]

    asyncio.run(run_app())


def test_view_settings_are_restored_after_relaunch(tmp_path: Path) -> None:
    config_path = tmp_path / "stg-layers" / "config.toml"

    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository(), config_path=config_path)
        async with app.run_test() as pilot:
            await pilot.press("v")
            await pilot.click("#oldest-first")
            await pilot.click("#diff-word-wrap")
            await pilot.click("#show-hidden")
            await pilot.click("#show-unapplied")
            assert app.screen.query_one("#show-diff-line-numbers", Checkbox).value
            await pilot.click("#show-diff-line-numbers")
            await pilot.click("#apply-view-settings")
            await pilot.pause()
            assert app.query_one("#diff-view", TextArea).gutter_width == 0

        app = StgLayersApp(FixtureRepository(), config_path=config_path)
        async with app.run_test() as pilot:
            assert not app.newest_first
            preview = app.query_one("#diff-view", TextArea)
            assert preview.soft_wrap
            assert not preview.show_line_numbers
            await pilot.press("v")
            assert not app.screen.query_one("#show-diff-line-numbers", Checkbox).value
            assert app.screen.query_one("#oldest-first", RadioButton).value
            assert app.screen.query_one("#diff-word-wrap", Checkbox).value
            assert not app.screen.query_one("#show-hidden", Checkbox).value
            assert not app.screen.query_one("#show-unapplied", Checkbox).value
            saved_contents = config_path.read_bytes()
            await pilot.click("#show-hidden")
            await pilot.press("escape")
            assert config_path.read_bytes() == saved_contents

    asyncio.run(run_app())


def test_patch_labels_use_compact_ids_titles_and_status_markers() -> None:
    class PatchStatusRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(name=name, status=status, description="Patch title", files=())
                for name, status in (
                    ("current", PatchStatus.CURRENT),
                    ("applied", PatchStatus.APPLIED),
                    ("unapplied", PatchStatus.UNAPPLIED),
                    ("hidden", PatchStatus.HIDDEN),
                )
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return ()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return ()

    async def run_app() -> None:
        app = StgLayersApp(PatchStatusRepository())
        async with app.run_test():
            tree = app.query_one("#patch-tree", Tree)
            patch_stack = tree.root.children[2]
            assert [str(node.label) for node in patch_stack.children] == [
                "[~hidden] Patch title",
                "[-unapplied] Patch title",
                "[+applied] Patch title",
                "[>current] Patch title",
            ]
            assert [
                str(node.label.spans[0].style)
                for node in patch_stack.children
                if isinstance(node.label, Text)
            ] == ["dim magenta", "yellow", "cyan", "bold green"]

    asyncio.run(run_app())


def test_loaded_patch_accessors_distinguish_unloaded_and_empty_stacks() -> None:
    app = StgLayersApp(FixtureRepository())
    assert app.patches == ()
    with pytest.raises(RepositoryError, match="has not been loaded"):
        app._require_loaded_patches()

    app._loaded_data = (), (), ()
    assert app._require_loaded_patches() == ()
    assert app.patches == ()


def test_patch_accessors_follow_the_latest_loaded_snapshot() -> None:
    app = StgLayersApp(FixtureRepository())
    earlier = Patch("earlier", PatchStatus.APPLIED, "", ())
    current = Patch("current", PatchStatus.CURRENT, "", ())
    queued = Patch("queued", PatchStatus.UNAPPLIED, "", ())
    patches = (earlier, current, queued)
    app._loaded_data = patches, (), ()
    assert app.patches is patches
    assert app._require_loaded_patches() is patches
    assert app._applied_patch_names() == {"earlier", "current"}

    app._loaded_data = (queued,), (), ()
    assert app.patches == (queued,)
    assert app._applied_patch_names() == set()

    new_current = replace(queued, status=PatchStatus.CURRENT)
    app._loaded_data = (new_current,), (), ()
    assert app.patches == (new_current,)
    assert app._applied_patch_names() == {"queued"}


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("empty", "No files to move in this group."),
        ("unstaged_edge", "Unstaged changes are at the edge."),
        ("no_current_group", "There is no current patch to refresh."),
        ("no_current_file", "There is no current patch to refresh."),
        ("patch_edge", "Patch types [notes] is already at the top of the stack."),
        ("patch_boundary", "Patches cannot be reordered across the applied/unapplied boundary."),
    ],
)
def test_move_status_aborts_without_reloading(case: str, message: str) -> None:
    class StatusRepository(FixtureRepository):
        loads = 0

        def load_stack(self) -> tuple[Patch, ...]:
            self.loads += 1
            return () if case.startswith("no_current") else super().load_stack()

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return () if case == "empty" else super().load_unstaged_changes()

        def move_patch_one_step(self, patch_name: str, *, toward_newer: bool) -> PatchMoveResult:
            if case == "patch_boundary":
                return PatchMoveResult.APPLICATION_BOUNDARY
            return PatchMoveResult.STACK_EDGE

    async def run_app() -> None:
        repository = StatusRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if case.startswith("patch"):
                selected = tree.root.children[2].children[0]
            elif case.startswith("no_current"):
                selected = tree.root.children[1]
                if case.endswith("file"):
                    selected = selected.children[0]
            else:
                selected = tree.root.children[0]
            tree.move_cursor(selected)
            loads = repository.loads
            await pilot.press("ctrl+down" if case.startswith("no_current") else "ctrl+up")
            await pilot.pause()
            assert str(app.query_one("#status", Static).render()) == message
            assert repository.loads == loads
            assert tree.cursor_node is selected
            assert repository.actions == repository.moved_files == repository.spilled_files == []

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["group", "directory", "file", "hunk"])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_discard_unstaged_selection_requires_confirmation(scope: str, reversed_order: bool) -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        paths = ("dir/one.txt", "dir/nested/two.txt", "outside.txt")
        repository = MutableFixtureRepository(
            unstaged=tuple(fixture._file_change(path, "before", "after") for path in paths),
            staged=(fixture._file_change("staged.txt", "before", "after"),),
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
            group = next(
                node
                for node in tree.root.children
                if node.data is not None and node.data.is_unstaged
            )
            directory = next(
                node for node in group.children if node.data and node.data.is_directory
            )
            file = next(
                node
                for node in walk_nodes(directory)
                if node.data and node.data.is_file and node.data.file_path == paths[0]
            )
            file.expand()
            await pilot.pause()
            selected = {
                "group": group,
                "directory": directory,
                "file": file,
                "hunk": file.children[0],
            }[scope]
            tree.move_cursor(selected)
            await pilot.press("delete")
            assert isinstance(app.screen, DiscardChangesDialog)
            assert app.focused is app.screen.query_one("#cancel-delete")
            assert repository.actions == []
            await pilot.press("escape")
            assert repository.actions == []
            await pilot.press("delete")
            await pilot.click("#cancel-delete")
            assert repository.actions == []
            await pilot.press("delete")
            await pilot.click("#confirm-delete")
            await pilot.pause()
            expected = (
                paths if scope == "group" else paths[:2] if scope == "directory" else paths[:1]
            )
            operation = "discard_hunk" if scope == "hunk" else "discard_files"
            assert sorted(repository.actions) == sorted(
                (operation, path, None) for path in expected
            )
            assert selected.data is not None
            assert repository.discarded_hunks == (
                [(paths[0], selected.data.diff_text)] if scope == "hunk" else []
            )
            assert repository.staged[0].path == "staged.txt"
            assert not isinstance(app.screen, DiscardChangesDialog)

    asyncio.run(run_app())


def test_discard_error_preserves_selection_and_reports_status() -> None:
    class FailedDiscardRepository(FixtureRepository):
        def discard_files(self, paths: tuple[str, ...]) -> None:
            raise RepositoryError("discard failed")

    async def run_app() -> None:
        repository = FailedDiscardRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            selected = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_unstaged and node.data.is_file
            )
            tree.move_cursor(selected)
            await pilot.press("delete")
            await pilot.click("#confirm-delete")
            await pilot.pause()
            assert tree.cursor_node is selected
            assert str(app.query_one("#status", Static).render()) == "Error: discard failed"
            assert repository.actions == []

    asyncio.run(run_app())


@pytest.mark.parametrize("spill", [False, True])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_hunk_moves_between_current_patch_and_staged_follow_selection(
    spill: bool, reversed_order: bool
) -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        staged_hunks = tuple(
            fixture._file_change("shared.py", "old", text).hunks[0]
            for text in ("staged one", "staged two")
        )
        patch_hunks = tuple(
            fixture._file_change("shared.py", "old", text).hunks[0]
            for text in ("patch one", "patch two")
        )
        repository = MutableFixtureRepository(
            staged=(MutableFixtureRepository._file_with_hunks("shared.py", staged_hunks),),
            unstaged=(fixture._file_change("shared.py", "old", "unstaged"),),
        )
        repository.patch_files = [
            MutableFixtureRepository._file_with_hunks("shared.py", patch_hunks)
        ]
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
            source = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.is_file
                and (node.data.patch_name is not None if spill else node.data.is_staged)
            )
            source.expand()
            await pilot.pause()
            selected = source.children[0]
            assert selected.data is not None
            key = selected.data.hunk_key
            tree.move_cursor(selected)
            newer = "ctrl+down" if reversed_order else "ctrl+up"
            older = "ctrl+up" if reversed_order else "ctrl+down"
            await pilot.press(newer if spill else older)
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            item = tree.cursor_node.data
            assert item.hunk_key == key
            assert item.is_staged if spill else item.patch_name == "types [notes]"
            assert len(repository.patch_files[0].hunks) == (1 if spill else 3)
            assert len(repository.staged[0].hunks) == (3 if spill else 1)
            assert repository.unstaged[0].hunks[0].diff_text.endswith("+unstaged\n")
            await pilot.press(older if spill else newer)
            await pilot.pause()
            assert len(repository.patch_files[0].hunks) == len(repository.staged[0].hunks) == 2
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.hunk_key == key

    asyncio.run(run_app())


@pytest.mark.parametrize("under_home", [False, True])
@pytest.mark.parametrize("branch", ["main", None])
@pytest.mark.parametrize("remote_url", [None, "git@example.com:repo.git"])
def test_repository_root_and_remote_title(
    under_home: bool, branch: str | None, remote_url: str | None
) -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        repository.root = Path.home() / "dev/stg-layers" if under_home else Path("/tmp/repo [test]")
        repository.branch = branch
        repository.remote_url = remote_url
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            directory = "~/dev/stg-layers" if under_home else "/tmp/repo [test]"
            assert str(tree.root.label) == f"Repository {directory} [{branch or 'detached HEAD'}]"
            assert app.sub_title == (remote_url or "")
            await pilot.press("r")
            await pilot.pause()
            assert str(tree.root.label) == f"Repository {directory} [{branch or 'detached HEAD'}]"

    asyncio.run(run_app())


def test_diff_preview_resets_scroll_when_changing_items() -> None:
    class LongDiffRepository(FixtureRepository):
        def load_staged_changes(self) -> tuple[FileChange, ...]:
            text = "\n".join("+" + "x" * 200 for _ in range(100))
            return tuple(
                replace(self._file_change(path, "before", "after"), diff_text=text)
                for path in ("one.txt", "two.txt")
            )

    async def run_app() -> None:
        app = StgLayersApp(LongDiffRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            preview = app.query_one("#diff-view", TextArea)
            files = tree.root.children[1].children
            tree.focus()
            tree.move_cursor(files[0])
            await pilot.pause()
            for node in (files[1], files[0]):
                preview.scroll_to(x=40, y=40, animate=False, immediate=True)
                await pilot.pause()
                assert preview.scroll_x > 0 and preview.scroll_y > 0
                tree.move_cursor(node)
                await pilot.pause()
                assert preview.scroll_x == preview.scroll_y == 0
                assert tree.cursor_node is node

    asyncio.run(run_app())


def test_diff_stat_for_collapsed_change_groups() -> None:
    async def run_app() -> None:
        repo = MutableFixtureRepository()
        repo.staged = [repo._file_change(path, "old", "new") for path in ("a.py", "src/b.py")]
        repo.unstaged = [repo._file_change("c.py", "old", "new")]
        app = StgLayersApp(repo)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            tree.focus()
            for group in tree.root.children[:2]:
                assert group.data and group.data.is_change_group
                group.collapse()
                tree.move_cursor(group)
                await pilot.press("space", "s")
                assert isinstance(app.screen, DiffStatDialog)
                expected = repo.staged if group.data.is_staged else repo.unstaged
                assert app.screen.files == tuple(expected)
                await pilot.press("escape")
                assert tree.cursor_node is group and not group.is_expanded

    asyncio.run(run_app())


def test_selection_menu_diff_stat_scopes_and_focus() -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository()
        file = repository._file_change("src/a.py", "old", "new")
        second = replace(file.hunks[0], diff_text="@@ -10 +10,2 @@\n-old\n+one\n+two\n")
        repository.patch_files = [
            repository._file_with_hunks(file.path, (*file.hunks, second)),
            repository._file_change("src/nested/b.py", "old", "new"),
            repository._file_change("other.py", "old", "new"),
        ]
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            patch = tree.root.children[2].children[0]
            directory = patch.children[1]
            selected = directory.children[0]
            for node, count, added, removed in (
                (patch, 3, 5, 4),
                (directory, 2, 4, 3),
                (selected, 1, 3, 2),
                (selected.children[1], 1, 2, 1),
            ):
                tree.focus()
                tree.reveal_selection(node)
                await pilot.pause()
                await pilot.press("space", "s")
                assert isinstance(app.screen, DiffStatDialog)
                summary = app.screen.query_one("#diff-stat Static", Static).render()
                assert f"{count} file" in str(summary)
                assert f"{added} insertion" in str(summary)
                assert f"{removed} deletion" in str(summary)
                assert "src/a.py" in str(summary)
                assert ("other.py" in str(summary)) == (node is patch)
                await pilot.press("escape")
                assert tree.has_focus and tree.cursor_node is node
            app.diff_view.focus()
            await pilot.press("space", "s")
            assert isinstance(app.screen, DiffStatDialog)
            await pilot.press("escape")
            assert app.diff_view.has_focus
            await pilot.press("f", "space", "s")
            assert isinstance(app.screen, DiffStatDialog)
            await pilot.press("enter")
            assert app.file_view.has_focus
            assert repository.actions == []

    asyncio.run(run_app())


def test_diff_stat_scrolls_and_handles_empty_patches() -> None:
    async def run_app() -> None:
        repo = MutableFixtureRepository()
        app = StgLayersApp(repo)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            files = tuple(repo._file_change("long" * 25 + str(i), "a", "b") for i in range(80))
            app.push_screen(DiffStatDialog("long", files))
            await pilot.pause()
            stat = app.screen.query_one("#diff-stat", VerticalScroll)
            assert stat.max_scroll_y > 0 and stat.max_scroll_x > 0
            await pilot.press("down")
            await pilot.pause()
            assert stat.scroll_y > 0
            await pilot.press("escape")
            app.push_screen(DiffStatDialog("empty", ()))
            await pilot.pause()
            assert "No changes." in str(app.screen.query_one("#diff-stat Static", Static).render())

    asyncio.run(run_app())


def test_selection_menu_uses_tree_and_preview_context() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            tree.focus()
            patch = tree.root.children[2].children[0]
            tree.reveal_selection(patch)
            await pilot.pause()
            await pilot.press("space")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            assert {command.key for command in menu.commands} == {
                "m",
                "p",
                "P",
                "e",
                "h",
                "H",
                "c",
                "x",
                "d",
                "s",
            }
            enabled = {command.key for command in menu.commands if command.enabled}
            assert enabled == {"m", "P", "e", "h", "c", "x", "d", "s"}
            await pilot.press("p")
            assert app.screen is menu
            await pilot.press("e")
            assert isinstance(app.screen, PatchMessageDialog)
            await pilot.press("escape")
            assert app.focused is tree

            file = tree.root.children[1].children[0]
            tree.reveal_selection(file)
            await pilot.pause()
            await pilot.press("space")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            assert [command.key for command in menu.commands] == ["m", "a", "f", "s"]
            await pilot.press("f")
            file_preview = app.query_one(FilePreview)
            assert app.focused is file_preview
            await pilot.press("space")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            assert [command.label for command in menu.commands] == ["Patch Preview", "Diff stat…"]
            await pilot.press("f")
            preview = app.query_one("#diff-view", DiffTextArea)
            assert app.focused is preview
            row = preview.text.splitlines().index("+new staged")
            preview.move_cursor((row, 0))
            await pilot.press("space", "m")
            assert isinstance(app.screen, MoveTargetDialog)
            assert app.screen.description.startswith("selected lines of ")

    asyncio.run(run_app())


def test_selection_menu_line_moves_and_discard_confirmations() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            tree.focus()
            tree.reveal_selection(tree.root.children[2].children[0])
            await pilot.pause()
            await pilot.press("space", "d")
            assert isinstance(app.screen, DeletePatchDialog)
            await pilot.press("escape")
            assert repository.patch_operations == []

            tree.reveal_selection(tree.root.children[0].children[0])
            await pilot.pause()
            await pilot.press("space", "d")
            assert isinstance(app.screen, DiscardChangesDialog)
            await pilot.press("escape")
            assert repository.actions == []

            app.action_focus_preview()
            await pilot.pause()
            preview = app.query_one("#diff-view", DiffTextArea)
            preview.move_cursor((0, 0))
            await pilot.press("space", "o", "d")
            assert isinstance(app.screen, CommandMenu)
            assert app.screen.menu_title.startswith("Selection")
            await pilot.press("escape")
            row = preview.text.splitlines().index("+new unstaged")
            preview.move_cursor((row, 0))
            selection = preview.selection
            await pilot.press("space")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            labels = {command.key: command.label for command in menu.commands}
            assert labels["o"] == "Stage lines"
            assert "n" not in labels
            assert labels["s"] == "Diff stat…"
            await pilot.press("escape")
            assert app.focused is preview and preview.selection == selection

            await pilot.press("space", "d")
            assert isinstance(app.screen, DiscardChangesDialog)
            await pilot.press("escape")
            assert repository.actions == []
            await pilot.press("space", "o")
            assert repository.actions == [("stage_lines", "unstaged.py", 2)]

    asyncio.run(run_app())


@pytest.mark.parametrize("file_view", [False, True])
def test_toggle_tree_expands_preview_and_restores_tree_focus(file_view: bool) -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            node = tree.root.children[1].children[0]
            tree.reveal_selection(node)
            tree.focus()
            await pilot.pause()
            if file_view:
                await pilot.press("f")
            preview = app.active_preview
            width = preview.size.width
            await pilot.press("t")
            await pilot.pause()
            assert not app.tree_pane.display and preview.has_focus
            assert preview.size.width > width
            assert tree.cursor_node is node
            await pilot.press("backslash")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            assert next(c.label for c in menu.commands if c.key == "t") == "Show tree"
            await pilot.press("t")
            await pilot.pause()
            assert app.tree_pane.display and tree.has_focus
            assert preview.size.width == width
            assert tree.cursor_node is node
            await pilot.press("backslash", "t")
            assert not app.tree_pane.display and preview.has_focus
            await pilot.press("f")
            assert not app.tree_pane.display and app.active_preview.has_focus
            assert app.file_view.display != file_view
            await pilot.press("shift+tab")
            assert app.tree_pane.display and tree.has_focus

    asyncio.run(run_app())


def test_hidden_tree_follows_preview_navigation_and_search() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            staged = tree.root.children[1].children[0]
            tree.reveal_selection(staged)
            tree.focus()
            await pilot.pause()
            await pilot.press("t", "n")
            await pilot.pause()
            assert tree.cursor_node is staged.children[0]
            assert not app.tree_pane.display
            await pilot.press("slash", "a", "f", "t", "e", "r")
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert app.selected_item is not None and app.selected_item.patch_name == "types [notes]"
            assert not app.tree_pane.display
            await pilot.press("escape")
            await pilot.pause()
            assert tree.cursor_node is staged.children[0]
            assert not app.tree_pane.display and app.diff_view.has_focus
            await pilot.press("n")
            await pilot.pause()
            assert app.selected_item is not None and app.selected_item.patch_name == "types [notes]"
            assert app.tree_pane.display and app.diff_view.has_focus
            await pilot.press("t", "slash", "s", "t", "a", "g", "e", "d")
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            await pilot.press("enter")
            await pilot.pause()
            assert app.selected_item is not None and app.selected_item.change_area
            assert not app.tree_pane.display and app.diff_view.has_focus

    asyncio.run(run_app())


def test_hidden_tree_stays_hidden_while_staging_from_preview() -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            unstaged=tuple(fixture._file_change(path, "old", "new") for path in ("a", "b"))
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            tree.reveal_selection(tree.root.children[0].children[0])
            tree.focus()
            await pilot.pause()
            await pilot.press("t", "enter")
            await pilot.pause()
            assert not app.tree_pane.display and app.diff_view.has_focus
            assert app.selected_item is not None and app.selected_item.file_path == "b"
            await pilot.press("tab")
            assert tree.has_focus and app.tree_pane.display
            assert app.selected_item.file_path == "b"

    asyncio.run(run_app())


def test_hidden_tree_returns_on_refresh_and_patch_creation() -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("t")
            await app._refresh_changed_repository()
            assert not app.tree_pane.display
            repository.staged.append(repository._file_change("new.txt", "old", "new"))
            await app._refresh_changed_repository()
            await pilot.pause()
            assert app.tree_pane.display
            await pilot.press("t", "r")
            await app.workers.wait_for_complete()
            assert app.tree_pane.display
            await pilot.press("t", "backslash", "n", "escape")
            assert not app.tree_pane.display
            await pilot.press("backslash", "n")
            await pilot.click("#create-patch")
            await app.workers.wait_for_complete()
            assert repository.created_messages
            assert app.tree_pane.display

    asyncio.run(run_app())


@pytest.mark.parametrize("from_tree", [True, False])
def test_workspace_menu_restores_focus_and_search_scope(
    from_tree: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    queries: list[tuple[str, bool]] = []

    def find_matches(search: Search, query: str, *, from_tree: bool):
        queries.append((query, from_tree))
        return ()

    monkeypatch.setattr(Search, "_find_matches", find_matches)

    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            start = app.query_one("#patch-tree" if from_tree else "#diff-view")
            start.focus()
            await pilot.pause()
            await pilot.press("backslash")
            assert isinstance(app.screen, CommandMenu)
            assert app.screen.query_one(OptionList).has_focus
            await pilot.press("escape")
            assert app.focused is start

            await pilot.press("backslash", "down", "enter")
            assert isinstance(app.screen, PatchMessageDialog)
            await pilot.press("escape")
            assert app.focused is start

            await pilot.press("backslash", "slash", "x")
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert queries == [("x", from_tree)]
            await pilot.press("escape", "v")
            assert isinstance(app.screen, ViewSettingsDialog)

    asyncio.run(run_app())


def test_tree_expansion_survives_restart_and_stack_changes(tmp_path: Path) -> None:
    class TreeStateRepository(FixtureRepository):
        names = ("keep-collapsed", "keep-expanded", "removed")

        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(
                    name,
                    PatchStatus.APPLIED,
                    "",
                    (self._file_change("src/example.py", "old", "new"),),
                )
                for name in self.names
            )

    async def run_app() -> None:
        config = tmp_path / "config.toml"
        repository = TreeStateRepository()
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            stack = tree.root.children[2]
            _, expanded, collapsed = stack.children
            expanded.children[0].children[0].expand()
            collapsed.collapse()
            tree.root.children[0].collapse()
            await pilot.pause()

        repository.names = ("keep-collapsed", "keep-expanded", "new")
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            new, expanded, collapsed = tree.root.children[2].children
            assert new.data is not None and new.data.patch_name == "new"
            assert new.is_expanded
            assert new.children[0].children[0].is_collapsed
            assert collapsed.is_collapsed
            assert expanded.children[0].children[0].is_expanded
            assert tree.root.children[0].is_collapsed

    asyncio.run(run_app())


def test_workspace_clean_and_rebase_options() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "c")
            assert not repository.actions
            names = app.screen.query_one("#delete-stat", VerticalScroll).query_one(Static)
            assert str(names.content) == "todo\nfuture"
            await pilot.press("enter")
            assert not repository.actions
            await pilot.press("backslash", "c", "escape")
            assert not repository.actions
            await pilot.press("backslash", "c")
            await pilot.click("#confirm-delete")
            await app.workers.wait_for_complete()
            assert repository.actions == [("clean", "", None)]
            repository.stg.empty_patches.return_value = ()
            await pilot.press("backslash", "c")
            assert not app.screen.query("#confirm-delete")
            assert repository.actions == [("clean", "", None)]

            await pilot.press("backslash", "b")
            dialog = app.screen
            assert isinstance(dialog, RebaseDialog)
            assert dialog.query_one("#rebase-fetch", Checkbox).value
            assert dialog.query_one("#rebase-detect-merges", Checkbox).value
            await pilot.press("escape")
            assert repository.actions == [("clean", "", None)]

            await pilot.press("backslash", "b")
            await pilot.click("#rebase-fetch")
            await pilot.click("#rebase-detect-merges")
            await pilot.click("#confirm-rebase")
            await app.workers.wait_for_complete()
            assert repository.actions[-1] == ("rebase", "False", 0)

    asyncio.run(run_app())


def test_command_prefixes_fit_narrow_footer_and_menu_keys_stay_modal() -> None:
    async def run_app() -> None:
        repository = FixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test(size=(48, 16)) as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            tree.focus()
            tree.reveal_selection(tree.root.children[2].children[0])
            await pilot.pause()
            footer = app.query_one("Footer")
            keys = {key.key: key for key in footer.query(FooterKey)}
            assert {"space", "backslash", "slash"} <= keys.keys()
            assert keys["space"].description == "Selection menu"
            assert keys["backslash"].description == "Workspace menu"
            assert keys["q"].description == "Quit"
            assert {"r", "v", "e", "m"}.isdisjoint(keys)
            assert all(
                keys[key].region.right <= footer.region.right
                for key in ("space", "backslash", "slash")
            )

            await pilot.press("space")
            menu = app.screen
            assert isinstance(menu, CommandMenu)
            await pilot.press("q", "delete", "backslash")
            assert app.screen is menu and not repository.patch_operations
            await pilot.press("escape")
            assert tree.has_focus

            tree.reveal_selection(tree.root.children[1].children[0])
            await pilot.pause()
            await pilot.press("f")
            assert app.query_one(FilePreview).has_focus
            keys = {key.key: key for key in footer.query(FooterKey)}
            assert [keys[key].description for key in ("f", "n", "p")] == [
                "Patch view",
                "Newer layer",
                "Older layer",
            ]
            await pilot.press("backslash", "slash")
            assert app.query_one("#search-input", Input).has_focus
            await pilot.press("escape")
            assert app.query_one(FilePreview).has_focus
            await pilot.press("f")
            await pilot.pause()
            keys = {key.key: key for key in footer.query(FooterKey)}
            prefixes = [keys[key].region.x for key in ("space", "backslash", "slash")]
            assert prefixes == sorted(set(prefixes))
            contextual = ("f", "n", "p", "s", "d")
            assert set(contextual) <= keys.keys()
            assert all(keys[key].region.x > prefixes[-1] for key in contextual)
            assert keys["slash"].region.right <= footer.region.right

    asyncio.run(run_app())


@pytest.mark.parametrize("pane", ["tree", "patch", "file"])
def test_search_prompt_navigation_and_location_restore(
    pane: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def find_matches(search: Search, query: str, *, from_tree: bool):
        assert from_tree == (pane == "tree")
        if query != "a":
            return ()
        return tuple(TreeMatch(node, ()) for node in targets[:2])

    monkeypatch.setattr(Search, "_find_matches", find_matches)

    async def run_app() -> None:
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            staged=tuple(fixture._file_change(path, "old", "new") for path in ("a", "b", "origin")),
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            search = app.query_one("#search-input", Input)
            count = app.query_one("#search-count", Static)
            targets.extend(tree.root.children[1].children)
            first, last, origin = targets
            tree.focus()
            tree.move_cursor(origin)
            await pilot.pause()
            if pane == "file":
                await pilot.press("f")
            elif pane == "patch":
                app.action_focus_preview()
                await pilot.pause()
            focused = app.focused
            preview = app.query_one("#file-view" if pane == "file" else "#diff-view", TextArea)
            preview.move_cursor((1, 0))
            start_selection = preview.selection
            await pilot.press("slash")
            assert search.has_focus
            assert str(count.render()) == "0 / 0"
            assert search.content_region.width == 20
            assert count.region.x == search.region.right
            assert not app.query_one("#status", Static).display

            await pilot.press("z", "down", "up")
            assert str(count.render()) == "0 / 0"
            assert tree.cursor_node is origin
            await pilot.press("backspace", "a")
            if pane != "tree":
                await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert str(count.render()) == "1 / 2"
            assert tree.cursor_node is first
            await pilot.press("up")
            assert str(count.render()) == "2 / 2"
            assert tree.cursor_node is last
            await pilot.press("down")
            assert str(count.render()) == "1 / 2"
            assert tree.cursor_node is first

            await pilot.press("escape")
            await pilot.pause()
            assert app.focused is focused
            assert preview.display
            assert preview.selection == start_selection
            assert tree.cursor_node is origin
            assert app.query_one("#status", Static).display

            await pilot.press("slash", "a", "down", "enter")
            assert tree.cursor_node is last
            assert app.focused is focused
            assert app.query_one("#status", Static).display
            assert not search.value

            await pilot.press("slash", "a", "down")
            assert tree.cursor_node is last
            await pilot.press("up")
            assert tree.cursor_node is first
            await pilot.click(tree, offset=(12, first.line - tree.scroll_offset.y))
            assert tree.cursor_node is last
            assert app.focused is focused
            assert app.query_one("#status", Static).display

    targets = []
    asyncio.run(run_app())


@pytest.mark.parametrize("file_view", [False, True])
@pytest.mark.parametrize("maximized", [False, True])
def test_diff_search_jumps_across_visible_patches_and_working_changes(
    file_view: bool, maximized: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Search, "RESULT_LIMIT", 4)

    class SearchRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(
                    name=name,
                    status=status,
                    description="",
                    files=(self._file_change("src/shared.py", old, new),),
                )
                for name, status, old, new in (
                    ("older", PatchStatus.APPLIED, "before", "the needle"),
                    ("current", PatchStatus.CURRENT, "the needle", "after"),
                    ("hidden", PatchStatus.HIDDEN, "after", "hidden needle"),
                    ("unapplied", PatchStatus.UNAPPLIED, "after", "unapplied needle"),
                )
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return (self._file_change("index.py", "old", "staged needle needle"),)

        def load_unstaged_changes(self) -> tuple[FileChange, ...]:
            return (self._file_change("origin.py", "old", "now"),) + parse_diff(
                "unstaged",
                "diff --git a/working.py b/working.py\n"
                "--- a/working.py\n"
                "+++ b/working.py\n"
                "@@ -1,81 +1,81 @@\n"
                + " context\n" * 40
                + "-old\n+unstaged needle\n"
                + " context\n" * 40,
            )

    config = tmp_path / "config.toml"
    ViewSettings(show_hidden=file_view, show_unapplied=file_view).save(config)

    async def run_app() -> None:
        app = StgLayersApp(SearchRepository(), config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            origin = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_file and node.data.file_path == "origin.py"
            )
            tree.focus()
            tree.move_cursor(origin)
            tree.root.children[2].collapse()
            await pilot.pause()
            await pilot.press("f" if file_view else "tab")
            if maximized:
                await pilot.press("t")
            preview = app.focused
            assert isinstance(preview, TextArea)
            preview.move_cursor((1, 0))
            selection = preview.selection
            await pilot.press("slash")
            search = app.query_one("#search-input", Input)
            count = app.query_one("#search-count", Static)
            assert search.has_focus

            search.value = "e"
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert str(count.render()) == "1 / 4+"
            await pilot.press("up")
            assert str(count.render()) == "4 / 4+"

            search.value = "need"
            await pilot.pause()
            assert str(count.render()) == "4 / 4+"
            search.value = "NEEDLE"
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            for index, (path, patch, line) in enumerate(
                (
                    ("working.py", None, "+unstaged needle"),
                    ("index.py", None, "+staged needle needle"),
                    ("src/shared.py", "current", "-the needle"),
                    ("src/shared.py", "older", "+the needle"),
                ),
                1,
            ):
                assert str(count.render()) == f"{index} / 4"
                node = tree.cursor_node
                assert node is not None and node.data is not None
                assert (node.data.file_path, node.data.patch_name) == (path, patch)
                assert node.data.is_hunk == (not file_view)
                assert app.tree_pane.display != maximized
                assert preview.display and search.has_focus
                row = preview.cursor_location[0]
                if file_view and patch is not None:
                    line = "~" + line[1:]
                    assert "Patch: older" in preview.text and "Patch: current" in preview.text
                    assert preview.text.splitlines().count(line) == 1
                assert preview.document.get_line(row) == line
                rendered = preview.get_line(row)
                assert [
                    rendered.plain[span.start : span.end]
                    for span in rendered.spans
                    if span.style == "bold black on bright_yellow"
                ] == ["needle"] * line.count("needle")
                assert rendered.get_style_at_offset(app.console, line.index("needle")).color == (
                    Style.parse("black").color
                )
                visual_y = preview.wrapped_document.location_to_offset((row, 0)).y
                if path == "working.py":
                    tree.post_message(Tree.NodeHighlighted(origin))
                    await pilot.pause()
                    assert preview.document.get_line(preview.cursor_location[0]) == line
                    visible_y = visual_y - preview.scroll_offset.y
                    assert abs(visible_y - preview.scrollable_content_region.height // 2) <= 1
                    assert isinstance(preview, DiffTextArea)
                    scroll_y = preview.scroll_offset.y
                    preview.move_to_search_row(row + 1)
                    await pilot.pause()
                    assert preview.cursor_location[0] == row + 1
                    assert preview.scroll_offset.y == scroll_y
                    preview.move_to_search_row(row)
                    await pilot.pause()
                strip = list(preview.render_line(visual_y - preview.scroll_offset.y))
                search_backgrounds = {
                    Style.parse("on yellow").bgcolor,
                    Style.parse("on bright_yellow").bgcolor,
                }
                assert "".join(
                    segment.text
                    for segment in strip
                    if segment.style and segment.style.bgcolor in search_backgrounds
                ) == "needle" * line.count("needle")
                await pilot.press("down")

            assert str(count.render()) == "1 / 4"
            search.value = "after"
            await pilot.press("escape")
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert tree.cursor_node is origin
            assert app.focused is preview
            assert preview.selection == selection

            await pilot.press("slash")
            search.value = "staged needle needle"
            await pilot.press("enter")
            assert app.focused is preview
            row = preview.cursor_location[0]
            assert preview.document.get_line(row) == "+staged needle needle"
            assert not any(
                span.style in ("black on yellow", "bold black on bright_yellow")
                for span in preview.get_line(row).spans
            )

    asyncio.run(run_app())


@pytest.mark.parametrize("pane", ["tree", "patch", "file"])
def test_search_starts_after_the_origin(pane: str) -> None:
    fixture = FixtureRepository()
    files = parse_diff(
        "search origin",
        "diff --git a/first.search b/first.search\n--- a/first.search\n+++ b/first.search\n"
        "@@ -1 +1,2 @@\n-needle old\n+needle first\n+needle second\n",
    )
    repository = MutableFixtureRepository(
        staged=(*files, fixture._file_change("second.search", "old", "new"))
    )

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            first, second = tree.root.children[1].children
            tree.focus()
            tree.move_cursor(first)
            await pilot.pause()
            if pane == "file":
                await pilot.press("f")
            elif pane == "patch":
                app.action_focus_preview()
                await pilot.pause()
            preview = app.focused
            if isinstance(preview, DiffTextArea):
                preview.move_cursor((preview.text.splitlines().index("+needle first"), 0))
            await pilot.press("slash")
            app.query_one("#search-input", Input).value = ".search" if pane == "tree" else "needle"
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            count = app.query_one("#search-count", Static)
            if isinstance(preview, DiffTextArea):
                assert str(count.render()) == "3 / 3"
                assert preview.document.get_line(preview.cursor_location[0]) == "+needle second"
            else:
                assert str(count.render()) == "2 / 2"
                assert tree.cursor_node is second
            await pilot.press("down")
            assert str(count.render()) == ("1 / 2" if pane == "tree" else "1 / 3")

    asyncio.run(run_app())


def test_commit_diff_stat_waits_for_pending_details() -> None:
    class SlowHistoryRepository(FixtureRepository):
        def __init__(self) -> None:
            super().__init__()
            self.release = threading.Event()
            self.loads = 0

        def load_history(self) -> tuple[Commit, ...]:
            return (Commit("a" * 40, "Pending commit"),)

        def commit_details(self, oid: str) -> CommitDetails:
            self.loads += 1
            assert self.release.wait(timeout=5)
            return CommitDetails(oid, (self._file_change("pending.py", "old", "new"),))

    async def run_app() -> None:
        repository = SlowHistoryRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            tree.reveal_selection(tree.root.children[-1].children[0])
            await pilot.pause()
            assert repository.loads == 1
            item = app.selected_item
            assert item is not None
            diff_stat = DiffStat(app)
            action = asyncio.create_task(diff_stat.execute(item))
            await asyncio.sleep(0)
            assert not action.done()
            repository.release.set()
            await action
            await pilot.pause()
            assert isinstance(app.screen, DiffStatDialog)
            assert [file.path for file in app.screen.files] == ["pending.py"]
            assert repository.loads == 1

    asyncio.run(run_app())


def test_history_loads_commit_details_on_demand_and_excludes_them_from_search() -> None:
    class HistoryRepository(FixtureRepository):
        def __init__(self) -> None:
            super().__init__()
            self.loaded_commits: list[str] = []

        def load_history(self) -> tuple[Commit, ...]:
            return (
                Commit("a" * 40, "Newest commit", "HEAD -> main, origin/main"),
                Commit("b" * 40, "Older commit"),
            )

        def commit_details(self, oid: str) -> CommitDetails:
            self.loaded_commits.append(oid)
            return CommitDetails(
                f"commit {oid}\nAuthor: Test <test@example.invalid>\nDate:   Today\n\n"
                "Commit subject\n\nCommit body",
                (self._file_change("src/history-only.txt", "old", "history-only content"),),
            )

    async def run_app() -> None:
        repository = HistoryRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            history = tree.root.children[-1]
            assert str(history.label) == "History"
            assert history.is_collapsed
            newest, oldest = history.children
            assert str(newest.label).endswith("Newest commit")
            assert str(oldest.label).endswith("Older commit")
            assert not newest.children and not oldest.children and not repository.loaded_commits

            tree.focus()
            tree.reveal_selection(newest)
            newest.expand()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert repository.loaded_commits == ["a" * 40]
            preview = app.query_one("#diff-view", DiffTextArea)
            assert "shift+c" not in app.screen.active_bindings
            await pilot.press("space")
            assert isinstance(app.screen, CommandMenu)
            assert [command.label for command in app.screen.commands] == [
                "Uncommit",
                "Run command on stack base…",
                "Diff stat…",
            ]
            await pilot.press("s")
            assert isinstance(app.screen, DiffStatDialog)
            assert [file.path for file in app.screen.files] == ["src/history-only.txt"]
            await pilot.press("escape")
            assert preview.text.startswith(f"commit {'a' * 40}\nAuthor: Test")
            assert "Commit subject\n\nCommit body\n\ndiff --git" in preview.text
            assert "+history-only content" in preview.text
            file = newest.children[0].children[0]
            tree.reveal_selection(file)
            await pilot.pause()
            assert {"f", "m"}.isdisjoint(app.screen.active_bindings)
            await pilot.press("f", "slash")
            assert preview.display
            search = app.query_one("#search-input", Input)
            count = app.query_one("#search-count", Static)
            search.value = "history-only"
            await pilot.pause()
            assert str(count.render()) == "0 / 0"
            await pilot.press("escape", "tab", "slash")
            search.value = "history-only"
            await pilot.pause(Search.DIFF_DEBOUNCE_SECONDS * 2)
            assert str(count.render()) == "0 / 0"
            await pilot.press("escape")

            await set_display_order(pilot)
            await pilot.pause()
            history = tree.root.children[0]
            assert [str(node.label) for node in history.children] == [
                f"{'b' * 12} Older commit",
                f"{'a' * 12} (HEAD -> main, origin/main) Newest commit",
            ]
            assert tree.cursor_node is not None and tree.cursor_node.data == file.data
            assert repository.loaded_commits == ["a" * 40]
            tree.focus()
            await pilot.pause()
            assert "shift+c" not in app.screen.active_bindings
            tree.reveal_selection(history.children[0])
            await pilot.pause()
            assert "shift+c" not in app.screen.active_bindings
            await pilot.press("shift+c")
            assert repository.patch_operations == []
            await pilot.press("space", "s")
            assert isinstance(app.screen, DiffStatDialog)
            assert [file.path for file in app.screen.files] == ["src/history-only.txt"]
            await pilot.press("escape")
            assert history.children[0].is_collapsed
            assert repository.loaded_commits == ["a" * 40, "b" * 40]
            tree.reveal_selection(history.children[1])
            await pilot.pause()
            assert "shift+c" not in app.screen.active_bindings
            await pilot.press("space", "u")
            await pilot.pause()
            assert repository.patch_operations == [("uncommit", None)]

    asyncio.run(run_app())


def test_tree_search_reveals_collapsed_matches_and_respects_view_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Search, "RESULT_LIMIT", 2)

    class SearchRepository(FixtureRepository):
        def load_stack(self) -> tuple[Patch, ...]:
            return tuple(
                Patch(
                    name=f"patch-{status.value}",
                    status=status,
                    description="description-only",
                    files=(self._file_change("nested/Example.py", "old", "new"),),
                )
                for status in (PatchStatus.CURRENT, PatchStatus.UNAPPLIED, PatchStatus.HIDDEN)
            )

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            return (self._file_change("tests/Example.py", "old", "new"),)

    config = tmp_path / "config.toml"
    ViewSettings(show_hidden=False, show_unapplied=False).save(config)

    async def run_app() -> None:
        app = StgLayersApp(SearchRepository(), config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            search = app.query_one("#search-input", Input)
            count = app.query_one("#search-count", Static)
            nodes = walk_nodes(tree.root)
            staged, nested = [
                node
                for node in nodes
                if node.data
                and node.data.is_file
                and node.data.require_file_path().endswith("Example.py")
            ]
            directory = nested.parent
            assert directory is not None
            directory.collapse()
            origin = tree.root.children[0]
            tree.focus()
            tree.move_cursor(origin)
            await pilot.pause()
            await pilot.press("slash")

            search.value = "example.PY"
            await pilot.pause()
            assert str(count.render()) == "1 / 2"
            assert tree.cursor_node is staged
            assert directory.is_collapsed
            label = tree.render_label(staged, Style(), Style())
            assert any(
                label.plain[s.start : s.end] == "Example.py"
                and s.style == "bold black on bright_yellow"
                for s in label.spans
            )

            await pilot.press("down")
            assert str(count.render()) == "2 / 2"
            assert directory.is_expanded
            assert tree.cursor_node is nested
            label = tree.render_label(staged, Style(), Style())
            assert any(s.style == "black on yellow" for s in label.spans)
            await pilot.press("down")
            assert tree.cursor_node is staged

            for query, expected in (("nested/exam", nested), ("tests/exam", staged)):
                search.value = query
                await pilot.pause()
                assert str(count.render()) == "1 / 1"
                assert tree.cursor_node is expected
                label = tree.render_label(expected, Style(), Style())
                assert any(
                    label.plain[span.start : span.end] == "Exam"
                    and span.style == "bold black on bright_yellow"
                    for span in label.spans
                )

            for query, kind in (("nested", "is_directory"), ("patch-current", "is_patch")):
                search.value = query
                await pilot.pause()
                assert str(count.render()) == "1 / 1"
                assert tree.cursor_node is not None and getattr(tree.cursor_node.data, kind)

            search.value = "."
            await pilot.pause()
            assert str(count.render()) == "1 / 2+"
            await pilot.press("up")
            assert str(count.render()) == "2 / 2+"

            for query in ("description-only", "patch-hidden", "patch-unapplied", "@@"):
                search.value = query
                await pilot.pause()
                assert str(count.render()) == "0 / 0"

            search.value = "Example.py"
            await pilot.pause()
            await pilot.press("escape")
            assert tree.cursor_node is origin
            assert not any(
                span.style == "bold black on bright_yellow"
                for span in tree.render_label(staged, Style(), Style()).spans
            )
            await pilot.press("slash")
            search.value = "Example.py"
            await pilot.pause()
            await pilot.press("down", "enter")
            assert tree.cursor_node is nested
            assert tree.has_focus

    asyncio.run(run_app())


async def _select_first_staged_file(app: StgLayersApp, pilot) -> tuple[Tree, TextArea]:
    tree = app.query_one("#patch-tree", Tree)
    tree.focus()
    file = next(
        node
        for node in walk_nodes(tree.root)
        if node.data and node.data.is_staged and node.data.is_file
    )
    file.expand()
    await pilot.pause()
    tree.move_cursor(file)
    await pilot.pause()
    return tree, app.query_one("#diff-view", TextArea)


def test_periodic_refresh_detects_changes_without_disturbing_unchanged_selection() -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        long_file = replace(
            fixture._file_change("selected.txt", "old", "new"),
            diff_text="\n".join("+" + "x" * 200 for _ in range(100)),
        )
        repository = MutableFixtureRepository(staged=(long_file,))
        app = StgLayersApp(repository)
        app.AUTO_REFRESH_INTERVAL = 0.1
        async with app.run_test() as pilot:
            await pilot.pause()
            tree, preview = await _select_first_staged_file(app, pilot)
            preview.move_cursor((35, 0))
            line_selection = preview.selection
            preview.scroll_to(x=30, y=30, animate=False, immediate=True)
            await pilot.pause()
            offset = preview.scroll_offset
            repository.staged.append(fixture._file_change("new.txt", "old", "new"))
            await pilot.pause(0.4)
            assert any(
                node.data and node.data.file_path == "new.txt" for node in walk_nodes(tree.root)
            )
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.file_path == "selected.txt"
            assert tree.cursor_node.is_expanded
            assert preview.scroll_offset == offset
            selected = tree.cursor_node
            app._show_status("Keep this status")
            await pilot.pause(0.3)
            assert tree.cursor_node is selected
            assert str(app.query_one("#status", Static).render()) == "Keep this status"
            repository.staged[0] = replace(long_file, diff_text=long_file.diff_text + "\n+new line")
            await pilot.pause(0.4)
            assert preview.text.endswith("+new line")
            assert preview.selection == line_selection
            assert preview.scroll_offset == offset

    asyncio.run(run_app())


@pytest.mark.parametrize("reason", ["dialog", "operation", "pending", "worker"])
def test_automatic_refresh_waits_until_idle(reason: str) -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app._loaded_data
            repository.staged.append(repository._file_change("new.txt", "old", "new"))
            release = asyncio.Event()
            if reason == "dialog":
                app.push_screen(DeletePatchDialog("example"))
                await pilot.pause()
            elif reason == "pending":
                repository.pending_stash_reference = "saved"
            elif reason == "worker":
                app.run_worker(release.wait())
            else:
                app._repository_busy += 1
            await app._refresh_changed_repository()
            assert app._loaded_data == original
            if reason == "dialog":
                await pilot.press("escape")
            elif reason == "pending":
                repository.pending_stash_reference = None
            elif reason == "worker":
                release.set()
                await app.workers.wait_for_complete()
            else:
                app._repository_busy -= 1
            await app._refresh_changed_repository()
            assert app._loaded_data != original

    asyncio.run(run_app())


@pytest.mark.parametrize("exit_key", ["enter", "escape"])
def test_search_refreshes_tree_and_restores_rebuilt_origin(exit_key: str) -> None:
    async def run_app() -> None:
        fixture = FixtureRepository()
        repository = MutableFixtureRepository(
            staged=tuple(
                fixture._file_change(path, "old", "new")
                for path in ("before.py", "match-old.py", "match-other.py")
            )
        )
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            staged = tree.root.children[1]
            origin, old, other = staged.children
            tree.focus()
            tree.move_cursor(origin)
            await pilot.press("slash", "m", "a", "t", "c", "h")
            assert tree.cursor_node is old

            repository.staged[1] = fixture._file_change("match-new.py", "old", "new")
            await app._refresh_changed_repository()
            await pilot.pause()
            origin, new, other = tree.root.children[1].children
            assert tree.cursor_node is other
            assert "r" not in app.screen.active_bindings
            assert "v" not in app.screen.active_bindings
            await pilot.press("down")
            assert tree.cursor_node is new
            await pilot.press("up", exit_key)
            assert tree.cursor_node is (other if exit_key == "enter" else origin)

            await app._refresh_changed_repository()
            await pilot.pause()
            await pilot.press("slash", "m", "a", "t", "c", "h")
            result = tree.cursor_node
            assert result is not None and result.data is not None
            assert result.data.file_path == "match-new.py"
            assert result is not old

    asyncio.run(run_app())


def test_auto_refresh_error_keeps_tree_and_retries() -> None:
    class FailingRefreshRepository(MutableFixtureRepository):
        fail = False

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            if self.fail:
                raise RepositoryError("temporary read failure")
            return super().load_staged_changes()

    async def run_app() -> None:
        repository = FailingRefreshRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            nodes = list(tree.root.children)
            repository.fail = True
            await app._refresh_changed_repository()
            assert list(tree.root.children) == nodes
            assert "temporary read failure" in str(app.query_one("#status", Static).render())
            assert app._repository_busy == 0 and app._auto_refresh_done.is_set()
            repository.fail = False
            repository.staged.append(repository._file_change("new.txt", "old", "new"))
            await app._refresh_changed_repository()
            assert any(
                node.data and node.data.file_path == "new.txt" for node in walk_nodes(tree.root)
            )

    asyncio.run(run_app())


def test_refresh_detects_external_git_and_worktree_changes(tmp_path: Path) -> None:
    commands = CommandRunner(tmp_path)
    git = Git(commands)
    git.git.run("git", "init", "-q")
    git.git.run("git", "config", "user.name", "Test")
    git.git.run("git", "config", "user.email", "test@example.invalid")
    path = tmp_path / "file.txt"
    path.write_text("before\n")
    git.stage_files((path.name,))
    git.git.run("git", "commit", "-qm", "base")
    commands.run("stg", "init")
    path.write_text("dirty one\n")

    async def run_app() -> None:
        app = StgLayersApp(StGitRepository.discover(tmp_path))
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            node = next(node for node in walk_nodes(tree.root) if node.data and node.data.is_file)
            tree.move_cursor(node)
            await pilot.pause()
            path.write_text("dirty two\n")
            await app._refresh_changed_repository()
            await pilot.pause()
            assert "+dirty two" in app.query_one("#diff-view", TextArea).text
            git.stage_files((path.name,))
            await app._refresh_changed_repository()
            assert app._loaded_data is not None
            assert len(app._loaded_data[1]) == 1 and not app._loaded_data[2]
            git.git.run("git", "checkout", "-b", "switched")
            commands.run("stg", "init")
            git.git.run("git", "remote", "add", "origin", "git@example.com:repo.git")
            await app._refresh_changed_repository()
            assert "[switched]" in str(tree.root.label)
            assert app.sub_title == "git@example.com:repo.git"
            stg = StgCommands(commands)
            commands.run("stg", "new", "-m", "External patch", "external")
            stg.refresh(index=True)
            await app._refresh_changed_repository()
            assert app._loaded_data is not None
            assert app._loaded_data[0][0].name == "external"
            assert app._loaded_data[1] == ()
            stg.pop("external")
            await app._refresh_changed_repository()
            assert app._loaded_data is not None
            assert app._loaded_data[0][0].status == PatchStatus.UNAPPLIED

    asyncio.run(run_app())


def test_repository_operation_waits_for_background_refresh() -> None:
    class SlowRepository(MutableFixtureRepository):
        pause_load = False
        started = threading.Event()
        release = threading.Event()

        def load_staged_changes(self) -> tuple[FileChange, ...]:
            if self.pause_load:
                self.started.set()
                assert self.release.wait(timeout=5)
            return super().load_staged_changes()

    async def run_app() -> None:
        repository = SlowRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            repository.pause_load = True
            refresh = asyncio.create_task(app._refresh_changed_repository())
            assert await asyncio.to_thread(repository.started.wait, 5)
            ready = asyncio.create_task(app._ensure_repository_ready())
            await asyncio.sleep(0)
            assert not ready.done()
            repository.release.set()
            await refresh
            assert await ready
            assert app._repository_busy == 0

    asyncio.run(run_app())


def test_diff_preview_arrows_move_cursor_and_shift_arrows_select() -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            selected = tree.cursor_node
            preview = app.query_one("#diff-view", TextArea)
            text = "zero\none\ntwo\nthree\nfour\nfive"
            preview.load_text(text)
            preview.focus()
            await pilot.pause()
            assert preview.show_cursor and preview.highlight_cursor_line and preview.read_only
            await pilot.press("down", "down")
            assert preview.selected_text == "two"
            await pilot.press("shift+down", "shift+down")
            assert preview.selection.start == (2, 0)
            assert preview.selection.end == (4, 4)
            assert preview.selected_text == "two\nthree\nfour"
            await pilot.press("shift+up")
            assert preview.selected_text == "two\nthree"
            await pilot.press("up")
            assert preview.selected_text == "two"
            await pilot.press("home", "right", "shift+right")
            assert preview.selected_text == "two\nthree"
            await pilot.press("shift+left")
            assert preview.selected_text == "two"
            await pilot.press("a", "backspace", "delete")
            assert preview.text == text
            assert preview.has_focus
            assert tree.cursor_node is selected

    asyncio.run(run_app())


@pytest.mark.parametrize("soft_wrap", [False, True])
def test_diff_preview_selects_whole_lines_at_boundaries_and_in_reverse(soft_wrap: bool) -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            lines = ["first", "long " * 50, "", "last"]
            preview.load_text("\n".join(lines))
            preview.soft_wrap = soft_wrap
            preview.focus()
            await pilot.pause()
            preview.move_cursor((1, 5))
            await pilot.press("shift+down")
            assert preview.selected_text == lines[1] + "\n"
            await pilot.press("shift+down")
            assert preview.selected_text == lines[1] + "\n\nlast"
            await pilot.press("shift+up", "shift+up")
            assert preview.selected_text == lines[1]
            await pilot.press("shift+up")
            assert preview.selected_text == "first\n" + lines[1]
            await pilot.press("shift+down")
            assert preview.selected_text == lines[1]
            preview.move_cursor((3, 2))
            await pilot.press("shift+down", "shift+down")
            assert preview.selected_text == "last"
            await pilot.press("shift+up")
            assert preview.selected_text == "\nlast"
            # Mouse drags, word selection and other inherited selection actions also snap.
            preview.selection = Selection((0, 2), (1, 3))
            assert preview.selected_text == "first\n" + lines[1]
            preview.selection = Selection((1, 3), (0, 2))
            assert preview.selected_text == "first\n" + lines[1]
            assert preview.selection.start == (1, len(lines[1]))
            assert preview.selection.end == (0, 0)
            await pilot.press("backspace", "delete", "a")
            assert preview.text == "\n".join(lines)

    asyncio.run(run_app())


@pytest.mark.parametrize("soft_wrap", [False, True])
def test_diff_preview_always_selects_current_line(soft_wrap: bool) -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            lines = ["first", "long " * 50, "last"]
            preview.load_text("\n".join(lines))
            preview.soft_wrap = soft_wrap
            preview.focus()
            await pilot.pause()
            assert preview.selected_text == "first"
            await pilot.press("up")
            assert preview.selected_text == "first"
            await pilot.press("down")
            assert preview.selected_text == lines[1]
            await pilot.press("shift+down")
            assert preview.selected_text == lines[1] + "\nlast"
            await pilot.press("shift+up")
            assert preview.selected_text == lines[1]
            await pilot.press("shift+up")
            assert preview.selected_text == "first\n" + lines[1]
            await pilot.press("shift+down")
            assert preview.selected_text == lines[1]
            await pilot.press("down", "down")
            assert preview.selected_text == "last"
            preview.move_cursor((0, 2))
            assert preview.selected_text == "first"
            preview.load_text("replacement\nsecond")
            assert preview.selected_text == "replacement"
            preview.load_text("")
            await pilot.press("up", "down", "shift+up", "shift+down")
            assert preview.text == ""

    asyncio.run(run_app())


@pytest.fixture
def line_repository(tmp_path: Path) -> StGitRepository:
    commands = CommandRunner(tmp_path)
    git = Git(commands)
    git.git.run("git", "init", "-q")
    git.git.run("git", "config", "user.name", "Test")
    git.git.run("git", "config", "user.email", "test@example.invalid")
    (tmp_path / "src").mkdir()
    path = tmp_path / "src/tracked.txt"
    base = "".join(f"line {i}\n" for i in range(100))
    path.write_text(base)
    (tmp_path / "other.txt").write_text("other\n")
    git.stage_files(("src/tracked.txt", "other.txt"))
    git.git.run("git", "commit", "-qm", "base")
    commands.run("stg", "init")
    path.write_text(
        base.replace("line 10\nline 11\n", "new 10\nnew 11\n").replace("line 70\n", "new 70\n")
    )
    (tmp_path / "other.txt").write_text("other changed\n")
    return StGitRepository.discover(tmp_path)


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("unstaged", [False, True])
def test_create_patch_includes_selected_changes(
    line_repository: StGitRepository, staged: bool, unstaged: bool
) -> None:
    repository = line_repository
    repository.git.stage_files(("other.txt",))

    (repository.root / "new.txt").write_text("new file\n")

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("n")
            await pilot.press(*"Example")
            if not staged:
                await pilot.click("#include-staged")
            if unstaged:
                await pilot.click("#include-unstaged")
            await pilot.click("#create-patch")
            await app.workers.wait_for_complete()
            patch = repository.current_patch
            assert patch is not None and patch.description == "Example"
            assert {file.path for file in patch.files} == ({"other.txt"} if staged else set()) | (
                {"src/tracked.txt", "new.txt"} if unstaged else set()
            )
            assert bool(repository.git.load_staged_changes()) == (not staged)
            assert bool(repository.git.load_unstaged_changes()) == (not unstaged)

    asyncio.run(run_app())


def test_repository_history_starts_at_the_stack_base(line_repository: StGitRepository) -> None:
    repository = line_repository
    base = repository.git.head_commit()
    branch = repository.git.current_branch()
    assert repository.load_history() == (Commit(base, "base", f"HEAD -> {branch}"),)
    repository.git.git.run("git", "update-ref", "refs/remotes/origin/main", base)
    repository.commands.run("stg", "new", "-m", "Applied patch\n\nFull message", "applied")
    assert repository.git.head_commit() != base
    (patch,) = repository.stg.load_stack()
    assert patch.commit_header.startswith(f"commit {repository.git.head_commit()}\nAuthor: Test")
    assert "\nDate:   " in patch.commit_header
    assert patch.commit_header.endswith("Applied patch\n\nFull message")
    assert repository.load_history() == (Commit(base, "base", "origin/main"),)
    assert any(
        file.path == "src/tracked.txt" and "+line 99" in file.diff_text
        for file in repository.git.commit_details(base).files
    )


@pytest.mark.parametrize("stage", [False, True])
@pytest.mark.parametrize("scope", ["group", "directory", "file", "hunk"])
def test_preview_keys_move_selected_lines_only(
    line_repository: StGitRepository, stage: bool, scope: str
) -> None:
    repository = line_repository
    git = repository.git
    path = repository.root / "src/tracked.txt"
    worktree = path.read_text()
    base = git.git.run("git", "show", "HEAD:src/tracked.txt")
    if not stage:
        git.stage_files(("src/tracked.txt", "other.txt"))
    other_index = git.git.run("git", "show", ":other.txt")

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            area = "unstaged" if stage else "staged"
            candidates = [
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.change_area == area
            ]
            selected = next(
                node
                for node in candidates
                if node.data
                and {
                    "group": node.data.is_change_group,
                    "directory": node.data.is_directory,
                    "file": node.data.is_file and node.data.file_path == "src/tracked.txt",
                    "hunk": node.data.is_hunk and node.data.file_path == "src/tracked.txt",
                }[scope]
            )
            if selected.parent is not None:
                selected.parent.expand()
            tree.focus()
            await pilot.pause()
            tree.move_cursor(selected)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            if scope in {"group", "directory"}:
                preview.focus()
                index = git.index_tree()
                await pilot.press("s", "d")
                assert git.index_tree() == index
                return
            row = preview.text.splitlines().index("+new 10")
            preview.focus()
            preview.move_cursor((row, 0))
            index = git.index_tree()
            await pilot.pause()
            bindings = app.screen.active_bindings
            if stage:
                assert bindings["s"].binding.show
                assert "d" not in bindings
                await pilot.press("d")
                assert preview.has_focus
                await pilot.press("space", "n")
                assert isinstance(app.screen, CommandMenu)
                assert git.index_tree() == index
                assert path.read_text() == worktree
                await pilot.press("escape")
            else:
                assert bindings["d"].binding.show
                assert "s" not in bindings
            await pilot.press("s" if stage else "d")
            await pilot.pause()
            expected = (
                base.replace("line 11\n", "line 11\nnew 10\n")
                if stage
                else worktree.replace("new 10\n", "")
            )
            assert git.git.run("git", "show", ":src/tracked.txt") == expected
            assert git.git.run("git", "show", ":other.txt") == other_index
            assert path.read_text() == worktree
            assert preview.has_focus

    asyncio.run(run_app())


def test_preview_line_selection_rejects_multiple_hunks_and_supports_reverse_selection(
    line_repository: StGitRepository,
) -> None:
    repository = line_repository
    git = repository.git

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            selected = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_file and node.data.file_path == "src/tracked.txt"
            )
            tree.focus()
            tree.move_cursor(selected)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            lines = preview.text.splitlines()
            first = lines.index("+new 10")
            second = lines.index("+new 70")
            preview.selection = Selection((first, 0), (second, 0))
            index = git.index_tree()
            await pilot.press("s")
            assert "single diff hunk" in str(app.query_one("#status", Static).render())
            assert git.index_tree() == index
            await pilot.press("delete")
            assert not isinstance(app.screen, DiscardChangesDialog)
            assert git.index_tree() == index
            preview.move_cursor(
                (next(i for i, line in enumerate(lines) if line.startswith("@@")), 0)
            )
            await pilot.press("delete")
            assert not isinstance(app.screen, DiscardChangesDialog)
            assert "Select added or removed" in str(app.query_one("#status", Static).render())
            assert git.index_tree() == index
            preview.selection = Selection((first + 1, 0), (first, 0))
            await pilot.press("space", "o")
            staged = git.git.run("git", "show", ":src/tracked.txt")
            assert "line 10\nline 11\nnew 10\nnew 11\n" in staged
            assert "new 70" not in staged

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["file", "hunk"])
@pytest.mark.parametrize("keys", [("space", "d"), ("delete",)])
def test_preview_discard_selected_lines_confirms_and_preserves_staged_changes(
    line_repository: StGitRepository, scope: str, keys: tuple[str, ...]
) -> None:
    repository = line_repository
    git = repository.git
    path = repository.root / "src/tracked.txt"
    worktree = path.read_text().replace("line 30\n", "staged 30\n")
    base = git.git.run("git", "show", "HEAD:src/tracked.txt")
    path.write_text(base.replace("line 30\n", "staged 30\n"))
    git.stage_files(("src/tracked.txt",))
    path.write_text(worktree)
    index = git.index_tree()

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.is_unstaged
                and node.data.file_path == "src/tracked.txt"
                and (node.data.is_file if scope == "file" else node.data.is_hunk)
            )
            if node.parent is not None:
                node.parent.expand()
            tree.focus()
            await pilot.pause()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            row = preview.text.splitlines().index("+new 10")
            preview.focus()
            preview.move_cursor((row, 0))
            for cancel in ("escape", "button"):
                await pilot.press(*keys)
                assert isinstance(app.screen, DiscardChangesDialog)
                assert app.focused is app.screen.query_one("#cancel-delete")
                assert path.read_text() == worktree
                if cancel == "escape":
                    await pilot.press("escape")
                else:
                    await pilot.click("#cancel-delete")
                assert path.read_text() == worktree
                assert git.index_tree() == index
            await pilot.press(*keys)
            summary = app.screen.query_one("#delete-stat", VerticalScroll).query_one(Static)
            assert "1 insertion(+)" in str(summary.render())
            assert "deletion" not in str(summary.render())
            # The confirmation refers to the original selection, even if the cursor changes.
            preview.move_cursor((row + 1, 0))
            await pilot.click("#confirm-delete")
            await pilot.pause()
            assert path.read_text() == worktree.replace("new 10\n", "")
            assert git.index_tree() == index
            assert preview.has_focus

    asyncio.run(run_app())


def test_preview_discard_selected_lines_rechecks_after_confirmation(
    line_repository: StGitRepository,
) -> None:
    repository = line_repository
    git = repository.git
    path = repository.root / "src/tracked.txt"

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_file and node.data.file_path == "src/tracked.txt"
            )
            tree.focus()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("space", "d")
            assert isinstance(app.screen, DiscardChangesDialog)
            newer = path.read_text().replace("new 10\n", "newer 10\n")
            path.write_text(newer)
            index = git.index_tree()
            await pilot.click("#confirm-delete")
            await pilot.pause()
            assert path.read_text() == newer
            assert git.index_tree() == index
            assert "no longer present" in str(app.query_one("#status", Static).render())

    asyncio.run(run_app())


@pytest.mark.parametrize("discard", [False, True])
def test_delete_confirmation_scrolls_long_diffstat(discard: bool) -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            summary = "\n".join(f" dir/{'long' * 25}{i}.txt | 1 +" for i in range(100))
            dialog = DiscardChangesDialog if discard else DeletePatchDialog
            app.push_screen(dialog("example", diffstat=summary))
            await pilot.pause()
            stat = app.screen.query_one("#delete-stat", VerticalScroll)
            assert stat.max_scroll_y > 0
            assert stat.max_scroll_x > 0
            container = app.screen.query_one("#delete-dialog")
            button = app.screen.query_one("#confirm-delete", Button)
            assert button.region.bottom <= container.region.bottom
            assert app.focused is app.screen.query_one("#cancel-delete")
            assert await pilot.click("#cancel-delete")
            assert not isinstance(app.screen, DeletePatchDialog)

    asyncio.run(run_app())


def test_delete_summary_error_does_not_open_confirmation_or_delete_patch() -> None:
    class FailedStatRepository(FixtureRepository):
        def patch_diffstat(self, patch_name: str) -> str:
            raise RepositoryError("summary unavailable")

    async def run_app() -> None:
        repository = FailedStatRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            tree.move_cursor(tree.root.children[2].children[0])
            await pilot.press("delete")
            assert not isinstance(app.screen, DeletePatchDialog)
            assert repository.patch_operations == []
            assert "summary unavailable" in str(app.query_one("#status", Static).render())

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["file", "hunk"])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_s_moves_selected_staged_lines_into_current_patch(
    line_repository: StGitRepository, scope: str, reversed_order: bool
) -> None:
    repository = line_repository
    git = repository.git
    repository.commands.run("stg", "new", "-m", "Current patch", "current")
    base = git.git.run("git", "show", "HEAD:src/tracked.txt")
    git.stage_files(("src/tracked.txt", "other.txt"))
    index = git.index_tree()
    path = repository.root / "src/tracked.txt"
    worktree = path.read_text().replace("line 50\n", "unstaged 50\n")
    path.write_text(worktree)

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.is_staged
                and node.data.file_path == "src/tracked.txt"
                and (node.data.is_file if scope == "file" else node.data.is_hunk)
            )
            if node.parent is not None:
                node.parent.expand()
            await pilot.pause()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("space", "o")
            await pilot.pause()
            expected = base.replace("line 11\n", "line 11\nnew 10\n")
            assert git.git.run("git", "show", "HEAD:src/tracked.txt") == expected
            assert git.git.run("git", "show", "HEAD:other.txt") == "other\n"
            assert git.index_tree() == index
            assert path.read_text() == worktree
            assert preview.has_focus
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.is_staged

    asyncio.run(run_app())


def test_s_on_staged_lines_requires_current_patch(line_repository: StGitRepository) -> None:
    repository = line_repository
    git = repository.git
    git.stage_files(("src/tracked.txt",))
    index = git.index_tree()

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_staged and node.data.is_file
            )
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.pause()
            assert "s" not in app.screen.active_bindings
            assert "d" in app.screen.active_bindings
            # Exercise the controller's guard even though the shortcut is disabled.
            await move_change(app, app._shown_item, toward_newer=False, lines_only=True)
            assert git.index_tree() == index
            assert "no current patch" in str(app.query_one("#status", Static).render())

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["patch", "file", "hunk"])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_d_moves_selected_current_patch_lines_into_staged(
    line_repository: StGitRepository, scope: str, reversed_order: bool
) -> None:
    repository = line_repository
    git = repository.git
    repository.commands.run("stg", "new", "-m", "Current patch", "current")
    git.stage_files(("src/tracked.txt", "other.txt"))
    repository.stg.refresh()
    patched = git.git.run("git", "show", "HEAD:src/tracked.txt")
    path = repository.root / "src/tracked.txt"
    path.write_text(patched.replace("line 30\n", "staged 30\n"))
    (repository.root / "other.txt").write_text("other staged again\n")
    git.stage_files(("src/tracked.txt", "other.txt"))
    index = git.index_tree()
    worktree = path.read_text().replace("line 50\n", "unstaged 50\n")
    path.write_text(worktree)

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.patch_name == "current"
                and {
                    "patch": node.data.is_patch,
                    "file": node.data.is_file and node.data.file_path == "src/tracked.txt",
                    "hunk": node.data.is_hunk and node.data.file_path == "src/tracked.txt",
                }[scope]
            )
            if node.parent is not None:
                node.parent.expand()
            await pilot.pause()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("space", "n")
            await pilot.pause()
            assert not isinstance(app.screen, DiscardChangesDialog)
            assert git.git.run("git", "show", "HEAD:src/tracked.txt") == patched.replace(
                "new 10\n", ""
            )
            assert git.index_tree() == index
            assert path.read_text() == worktree
            assert git.git.run("git", "show", "HEAD:other.txt") == "other changed\n"
            assert (repository.root / "other.txt").read_text() == "other staged again\n"
            file = next(
                file
                for file in repository.git.load_staged_changes()
                if file.path == "src/tracked.txt"
            )
            assert "+new 10" in file.diff_text and "+staged 30" in file.diff_text
            (unstaged,) = repository.git.load_unstaged_changes()
            assert "+unstaged 50" in unstaged.diff_text and "+new 10" not in unstaged.diff_text
            assert preview.has_focus
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.patch_name == "current"

    asyncio.run(run_app())


def test_rejected_patch_line_move_does_not_fall_through_to_whole_hunk() -> None:
    async def run_app() -> None:
        repository = PatchChangeFixtureRepository()
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.patch_name == "older" and node.data.is_file
            )
            node.expand()
            await pilot.pause()
            tree.move_cursor(node.children[0])
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor(
                (
                    next(
                        i
                        for i, line in enumerate(preview.text.splitlines())
                        if line.startswith("+") and not line.startswith("+++")
                    ),
                    0,
                )
            )
            await pilot.press("d")
            assert repository.actions[0][0] == "move_patch_lines"
            assert repository.patch_change_moves == []
            assert "edge of the stack" in str(app.query_one("#status", Static).render())
            assert not isinstance(app.screen, DiscardChangesDialog)

    asyncio.run(run_app())


@pytest.mark.parametrize("toward_newer", [False, True])
@pytest.mark.parametrize("reversed_order", [False, True])
@pytest.mark.parametrize("scope", ["patch", "file", "hunk"])
def test_preview_keys_move_selected_lines_between_patches(
    line_repository: StGitRepository, toward_newer: bool, reversed_order: bool, scope: str
) -> None:
    repository = line_repository
    git = repository.git
    repository.commands.run("stg", "new", "-m", "First", "first")
    git.stage_files(("src/tracked.txt" if toward_newer else "other.txt",))
    repository.stg.refresh()
    repository.commands.run("stg", "new", "-m", "Second", "second")
    git.stage_files(("other.txt" if toward_newer else "src/tracked.txt",))
    repository.stg.refresh()
    source, target = ("first", "second") if toward_newer else ("second", "first")
    path = repository.root / "src/tracked.txt"
    path.write_text(path.read_text().replace("line 30\n", "staged 30\n"))
    git.stage_files(("src/tracked.txt",))
    index = git.index_tree()
    tree_before = git.git.rev_parse("HEAD^{tree}")
    worktree = path.read_text().replace("line 50\n", "unstaged 50\n")
    path.write_text(worktree)
    (repository.root / "untracked.txt").write_text("untracked\n")

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            tree.focus()
            if reversed_order:
                await set_display_order(pilot)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.patch_name == source
                and {
                    "patch": node.data.is_patch,
                    "file": node.data.is_file and node.data.file_path == "src/tracked.txt",
                    "hunk": node.data.is_hunk and node.data.file_path == "src/tracked.txt",
                }[scope]
            )
            if node.parent is not None:
                node.parent.expand()
            await pilot.pause()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            assert preview.text.startswith("commit ") == (scope == "patch")
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("space", "n" if toward_newer else "o")
            await pilot.pause()
            # Tree expansion and cursor restoration run on successive refreshes.
            async with asyncio.timeout(3):
                while (
                    tree.cursor_node is node
                    or tree.cursor_node is None
                    or tree.cursor_node.data is None
                    or tree.cursor_node.data.patch_name != source
                ):
                    await pilot.pause()
            assert git.git.rev_parse("HEAD^{tree}") == tree_before
            assert git.index_tree() == index
            assert path.read_text() == worktree
            patches = repository.stg.load_stack()
            assert (
                "+new 10"
                not in next(
                    patch for patch in patches if patch.name == source
                ).diff_text.splitlines()
            )
            assert (
                "+new 10"
                in next(patch for patch in patches if patch.name == target).diff_text.splitlines()
            )
            assert (repository.root / "untracked.txt").read_text() == "untracked\n"
            assert preview.has_focus
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.patch_name == source
            assert not isinstance(app.screen, DiscardChangesDialog)

    asyncio.run(run_app())


@pytest.mark.parametrize("source", ["staged", "patch"])
def test_preview_delete_discards_lines_from_staged_or_patch(
    line_repository: StGitRepository, source: str
) -> None:
    repository = line_repository
    stg_commands = StgCommands(repository.commands)
    repository.git.stage_files(("src/tracked.txt",))
    if source == "patch":
        repository.commands.run("stg", "new", "-m", "Current", "current")
        stg_commands.refresh(index=True)
    path = repository.root / "src/tracked.txt"
    before = path.read_text()

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.is_file
                and node.data.file_path == "src/tracked.txt"
                and (
                    node.data.is_staged if source == "staged" else node.data.patch_name == "current"
                )
            )
            assert node.parent is not None
            node.parent.expand()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("delete")
            assert isinstance(app.screen, DiscardChangesDialog)
            assert path.read_text() == before
            await pilot.press("escape")
            assert path.read_text() == before
            await pilot.press("delete")
            summary = app.screen.query_one("#delete-stat", VerticalScroll).query_one(Static)
            assert "1 insertion(+)" in str(summary.render())
            await pilot.click("#confirm-delete")
            await pilot.pause()
            expected = before.replace("new 10\n", "")
            assert path.read_text() == expected
            assert repository.commands.run("git", "show", ":src/tracked.txt") == expected
            if source == "patch":
                assert repository.commands.run("git", "show", "HEAD:src/tracked.txt") == expected
            assert preview.has_focus

    asyncio.run(run_app())


def test_file_view_and_move_bindings_follow_tree_selection() -> None:
    fixture = FixtureRepository()
    changes = (fixture._file_change("src/file.py", "old", "new"),)

    async def run_app() -> None:
        app = StgLayersApp(MutableFixtureRepository(staged=changes, unstaged=changes))
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one(LayerTree)
            unstaged, staged, stack = tree.root.children
            directory = staged.children[0]
            file = directory.children[0]
            tree.focus()
            for node, expected in (
                (stack, set()),
                (stack.children[0], {"m"}),
                (staged, {"m"}),
                (unstaged, {"m"}),
                (directory, set()),
                (file, {"f", "m"}),
                (file.children[0], {"f", "m"}),
            ):
                tree.reveal_selection(node)
                await pilot.pause()
                assert {"f", "m"} & app.screen.active_bindings.keys() == expected

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["group", "file", "hunk", "lines"])
@pytest.mark.parametrize("source", ["unstaged", "staged"])
def test_move_target_picker_moves_captured_selection(
    line_repository: StGitRepository, scope: str, source: ChangeArea
) -> None:
    repository = line_repository
    repository.commands.run("stg", "new", "-m", "Target", "target")
    if source == "staged":
        repository.git.stage_files(("src/tracked.txt", "other.txt"))
    before = (repository.root / "src/tracked.txt").read_bytes()

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.change_area == source
                and (
                    node.data.is_change_group
                    if scope == "group"
                    else node.data.is_hunk
                    if scope == "hunk"
                    else node.data.is_file
                )
                and (scope == "group" or node.data.file_path == "src/tracked.txt")
            )
            parent = node.parent
            while parent is not None:
                parent.expand()
                parent = parent.parent
            await pilot.pause()
            tree.focus()
            tree.move_cursor(node)
            await pilot.pause()
            if scope == "lines":
                preview = app.query_one("#diff-view", TextArea)
                preview.focus()
                preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("space", "m")
            assert isinstance(app.screen, MoveTargetDialog)
            options = app.screen.query_one("#move-targets", OptionList)
            assert app.screen.targets == (
                MoveTarget(change_area="unstaged"),
                MoveTarget(change_area="staged"),
                MoveTarget(patch_name="target"),
            )
            for index, target in enumerate(app.screen.targets):
                assert options.get_option_at_index(index).disabled == (target.change_area == source)
            assert options.highlighted == 2
            await pilot.press("escape")
            assert repository.stg.load_stack()[0].files == ()
            await pilot.press("m")
            dialog = app.screen
            assert isinstance(dialog, MoveTargetDialog)
            options = dialog.query_one("#move-targets", OptionList)
            options.highlighted = dialog.targets.index(MoveTarget(patch_name="target"))
            await pilot.click("#confirm-move")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            patch = repository.stg.load_stack()[0]
            assert "+new 10" in patch.diff_text
            assert ("+new 70" in patch.diff_text) == (scope in ("group", "file"))
            assert ("+other changed" in patch.diff_text) == (scope == "group")
            assert (repository.root / "src/tracked.txt").read_bytes() == before
            assert ("-line 10" in patch.diff_text) == (scope != "lines")

    asyncio.run(run_app())


def test_move_whole_patch_opens_combined_message_before_squashing(
    line_repository: StGitRepository,
) -> None:
    repository = line_repository
    stg_commands = StgCommands(repository.commands)
    repository.commands.run("stg", "new", "-m", "First message", "first")
    repository.git.stage_files(("src/tracked.txt",))
    stg_commands.refresh(index=True)
    repository.commands.run("stg", "new", "-m", "Second message", "second")
    repository.git.stage_files(("other.txt",))
    stg_commands.refresh(index=True)

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_patch and node.data.patch_name == "first"
            )
            tree.focus()
            tree.move_cursor(node)
            await pilot.pause()
            for cancel in (True, False):
                await pilot.press("m")
                dialog = app.screen
                assert isinstance(dialog, MoveTargetDialog)
                dialog.query_one("#move-targets", OptionList).highlighted = dialog.targets.index(
                    MoveTarget(patch_name="second")
                )
                await pilot.click("#confirm-move")
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert isinstance(app.screen, PatchMessageDialog)
                message = app.screen.query_one("#patch-message", TextArea)
                assert "First message" in message.text
                assert "Second message" in message.text
                assert len(repository.stg.load_stack()) == 2
                if cancel:
                    await pilot.press("escape")
                    assert len(repository.stg.load_stack()) == 2
                else:
                    message.load_text("Combined message\n\nBoth patches.\n")
                    await pilot.click("#create-patch")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
            (patch,) = repository.stg.load_stack()
            assert patch.name == "second"
            assert patch.description == "Combined message"
            assert {file.path for file in patch.files} == {"src/tracked.txt", "other.txt"}

    asyncio.run(run_app())


@pytest.mark.parametrize("scope", ["patch", "file", "hunk"])
@pytest.mark.parametrize("target_patch", [True, False])
def test_preview_move_target_always_moves_selected_lines(
    line_repository: StGitRepository, scope: str, target_patch: bool
) -> None:
    repository = line_repository
    stg_commands = StgCommands(repository.commands)
    commands = repository.commands
    commands.run("stg", "new", "-m", "Source message", "source")
    repository.git.stage_files(("src/tracked.txt",))
    stg_commands.refresh(index=True)
    commands.run("stg", "new", "-m", "Middle", "middle")
    commands.run("stg", "new", "-m", "Target message", "target")
    before = (repository.root / "src/tracked.txt").read_bytes()
    target = MoveTarget(patch_name="target") if target_patch else MoveTarget(change_area="staged")

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data
                and node.data.patch_name == "source"
                and (
                    node.data.is_patch
                    if scope == "patch"
                    else node.data.is_file
                    if scope == "file"
                    else node.data.is_hunk
                )
            )
            parent = node.parent
            while parent is not None:
                parent.expand()
                parent = parent.parent
            await pilot.pause()
            tree.move_cursor(node)
            await pilot.pause()
            preview = app.query_one("#diff-view", TextArea)
            preview.focus()
            preview.move_cursor((preview.text.splitlines().index("+new 10"), 0))
            await pilot.press("m")
            dialog = app.screen
            assert isinstance(dialog, MoveTargetDialog)
            dialog.query_one("#move-targets", OptionList).highlighted = dialog.targets.index(target)
            # Enter on a target focuses Move, allowing a keyboard-only confirmation.
            await pilot.press("enter")
            assert app.focused is dialog.query_one("#confirm-move")
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            patches = {patch.name: patch for patch in repository.stg.load_stack()}
            assert set(patches) == {"source", "middle", "target"}
            assert patches["source"].description == "Source message"
            assert "+new 10" not in patches["source"].diff_text
            assert "+new 11" in patches["source"].diff_text
            moved_diff = (
                patches["target"].diff_text
                if target_patch
                else "".join(file.diff_text for file in repository.git.load_staged_changes())
            )
            assert "+new 10" in moved_diff
            assert "+new 11" not in moved_diff
            assert "-line 10" not in moved_diff
            assert (repository.root / "src/tracked.txt").read_bytes() == before

    asyncio.run(run_app())


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("source_name", ["first", "second", "third", "fourth"])
def test_move_target_patch_order_matches_tree(
    line_repository: StGitRepository, reverse_order: bool, source_name: str
) -> None:
    repository = line_repository
    stg_commands = StgCommands(repository.commands)
    repository.git.stash()
    for name in ("first", "second", "third", "fourth", "fifth"):
        repository.commands.run("stg", "new", "-m", name, name)
    stg_commands.pop("fifth")
    stg_commands.hide("fifth")
    stg_commands.pop("fourth")

    async def run_app() -> None:
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            if reverse_order:
                await set_display_order(pilot)
                await pilot.pause()
            tree = app.query_one("#patch-tree", Tree)
            patch_nodes = [
                node for node in walk_nodes(tree.root) if node.data and node.data.is_patch
            ]
            source = next(
                node for node in patch_nodes if node.data and node.data.patch_name == source_name
            )
            tree.focus()
            tree.move_cursor(source)
            await pilot.pause()
            await pilot.press("m")
            dialog = app.screen
            assert isinstance(dialog, MoveTargetDialog)
            assert any(node.data and node.data.patch_name == "fifth" for node in patch_nodes)
            assert [target.patch_name for target in dialog.targets if target.patch_name] == [
                node.data.patch_name
                for node in patch_nodes
                if node.data and node.data.patch_name != "fifth"
            ]
            options = dialog.query_one("#move-targets", OptionList)
            expected = {"first": "second", "second": "first", "third": "second", "fourth": "third"}
            assert options.highlighted == dialog.targets.index(
                MoveTarget(patch_name=expected[source_name])
            )
            for index, target in enumerate(dialog.targets):
                if target.patch_name is None:
                    continue
                node = next(
                    node
                    for node in patch_nodes
                    if node.data and node.data.patch_name == target.patch_name
                )
                option = options.get_option_at_index(index)
                assert option.disabled == (target.patch_name == source_name)
                label = option.prompt
                assert isinstance(label, Text)
                assert label.plain == node.label.plain
                assert label.spans == node.label.spans
            assert app.newest_first is not reverse_order
            await pilot.press("escape")

    asyncio.run(run_app())


@pytest.mark.parametrize("file_view", [False, True])
def test_auto_refresh_follows_hunk_and_file_across_layers(file_view: bool) -> None:
    def change(body: str) -> FileChange:
        return parse_diff("staged", "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n" + body)[0]

    async def run_app() -> None:
        repository = MutableFixtureRepository(staged=(change("@@ -20 +20 @@\n-old\n+keep\n"),))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree, diff = await _select_first_staged_file(app, pilot)
            assert tree.cursor_node is not None
            tree.move_cursor(tree.cursor_node.children[0])
            await pilot.pause()
            diff.focus()
            diff.move_cursor((2, 0))
            if file_view:
                await pilot.press("f")
            preview = app.query_one(FilePreview) if file_view else diff
            await pilot.pause()
            assert "keep" in preview.document[preview.cursor_location[0]]
            repository.staged.clear()
            repository.unstaged.append(
                change(
                    "@@ -1 +1 @@\n-first\n+other\n"
                    "@@ -19,2 +19,3 @@\n context\n-old\n+extra\n+keep\n"
                )
            )
            await app._refresh_changed_repository()
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.hunk_index == 1
            assert tree.cursor_node.data.change_area == "unstaged"
            assert preview.display and preview.has_focus
            assert "keep" in preview.document[preview.cursor_location[0]]
            repository.unstaged.clear()
            await app._refresh_changed_repository()
            await pilot.pause()
            assert diff.display and diff.has_focus

    asyncio.run(run_app())


@pytest.mark.parametrize("file_view", [False, True])
def test_auto_refresh_diff_search_keeps_match_then_advances_and_wraps(file_view: bool) -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository()
        repository.staged = [
            repository._file_change(path, "old", "needle " + path)
            for path in ("a.py", "b.py", "c.py")
        ]
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree, diff = await _select_first_staged_file(app, pilot)
            diff.focus()
            if file_view:
                await pilot.press("f")
            preview = app.query_one(FilePreview) if file_view else diff
            await pilot.press("slash", *"needle")
            await pilot.pause(0.3)
            await pilot.press("down")
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.file_path == "b.py"
            repository.staged.insert(0, repository._file_change("0.py", "old", "needle 0.py"))
            for path in ("b.py", "c.py", "0.py"):
                await app._refresh_changed_repository()
                await pilot.pause()
                assert tree.cursor_node is not None and tree.cursor_node.data is not None
                assert tree.cursor_node.data.file_path == path
                assert preview.display
                assert path in preview.document[preview.cursor_location[0]]
                repository.staged = [f for f in repository.staged if f.path != path]
            await pilot.press("escape")
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.file_path == "a.py"
            assert preview.has_focus

    asyncio.run(run_app())


def test_refresh_search_follows_shifted_line_then_wraps_after_line_removal() -> None:
    def change(*lines: str) -> FileChange:
        return parse_diff(
            "staged",
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
            f"@@ -1 +1,{len(lines)} @@\n-old\n" + "".join(f"+needle {line}\n" for line in lines),
        )[0]

    async def run_app() -> None:
        repository = MutableFixtureRepository(staged=(change("first", "last"),))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            _, diff = await _select_first_staged_file(app, pilot)
            diff.focus()
            await pilot.press("slash", *"needle")
            await pilot.pause(0.3)
            await pilot.press("down")
            for lines, expected in (
                (("first", "middle", "last"), "last"),
                (("first", "middle"), "first"),
            ):
                repository.staged[0] = change(*lines)
                await app._refresh_changed_repository()
                await pilot.pause()
                assert diff.document[diff.cursor_location[0]] == f"+needle {expected}"

    asyncio.run(run_app())


def test_file_view_refreshes_other_layers_when_selected_file_is_unchanged() -> None:
    async def run_app() -> None:
        repository = MutableFixtureRepository()
        repository.staged.append(repository._file_change("shared.py", "before", "staged"))
        app = StgLayersApp(repository)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree, diff = await _select_first_staged_file(app, pilot)
            await pilot.press("f")
            assert app.active_preview is app.file_view
            repository.unstaged.append(repository._file_change("shared.py", "staged", "working"))
            await app._refresh_changed_repository()
            await pilot.pause()
            assert tree.cursor_node is not None and tree.cursor_node.data is not None
            assert tree.cursor_node.data.is_staged
            assert app.active_preview is app.file_view
            assert "working" in app.file_view.text
            assert "working" not in diff.text
            assert "+staged" in diff.text

    asyncio.run(run_app())


@pytest.mark.parametrize("source_index", [0, 1])
def test_move_target_without_patches_selects_other_working_area(source_index: int) -> None:
    async def run_app() -> None:
        app = StgLayersApp(FixtureRepository())
        async with app.run_test() as pilot:
            await pilot.pause()
            targets = (MoveTarget(change_area="unstaged"), MoveTarget(change_area="staged"))
            source = targets[source_index]
            dialog = MoveTargetDialog(source.label, targets, source=source, patches=())
            await app.push_screen(dialog)
            await pilot.pause()
            options = dialog.query_one("#move-targets", OptionList)
            assert options.get_option_at_index(source_index).disabled
            assert options.highlighted == 1 - source_index

    asyncio.run(run_app())


@pytest.mark.parametrize("pop", [False, True])
def test_stash_changes_and_restore(line_repository: StGitRepository, pop: bool) -> None:
    repo = line_repository
    repo.git.stage_files(("other.txt",))
    new = repo.root / "new.txt"
    new.write_text("untracked work\n")

    async def run_app() -> None:
        app = StgLayersApp(repo)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "s")
            app.screen.query_one("#stash-message", Input).value = "TODO [work]"
            await pilot.click("#confirm-stash")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not repo.git.has_local_changes()
            tree = app.patch_tree
            group = tree.root.children[-1]
            assert str(group.label) == "Stashed changes"
            stash = group.children[0]
            assert "stash@{0}" in str(stash.label)
            assert "TODO [work]" in str(stash.label)
            assert not stash.children
            tree.reveal_selection(stash)
            stash.expand()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert stash.data and "untracked work" in stash.data.diff_text
            assert {n.data.file_path for n in walk_nodes(stash) if n.data and n.data.is_hunk} == {
                "new.txt",
                "src/tracked.txt",
                "other.txt",
            }
            await pilot.press("space")
            assert isinstance(app.screen, CommandMenu)
            assert [c.key for c in app.screen.commands] == ["a", "p", "d", "s"]
            await pilot.press("p" if pop else "a")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert new.read_text() == "untracked work\n"
            assert [f.path for f in repo.git.load_staged_changes()] == ["other.txt"]
            assert "new 10" in (repo.root / "src/tracked.txt").read_text()
            assert len(repo.git.list_stashes()) == (0 if pop else 1)
            if not pop:
                await pilot.press("space", "d", "escape")
                assert len(repo.git.list_stashes()) == 1
                await pilot.press("space", "d")
                await pilot.click("#confirm-delete")
                await app.workers.wait_for_complete()
                assert not repo.git.list_stashes()
                assert new.exists()

    asyncio.run(run_app())


def test_stash_staged_only_and_guard_against_renumbering(line_repository: StGitRepository) -> None:
    repo = line_repository
    repo.git.stage_files(("other.txt",))
    new = repo.root / "new.txt"
    new.write_text("untracked\n")

    async def run_app() -> None:
        app = StgLayersApp(repo)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "s")
            await pilot.click("#stash-staged")
            assert app.screen.query_one("#stash-untracked", Checkbox).disabled
            assert app.screen.query_one("#stash-keep-index", Checkbox).disabled
            await pilot.click("#confirm-stash")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not repo.git.load_staged_changes()
            assert new.exists()
            assert "new 10" in (repo.root / "src/tracked.txt").read_text()
            tree = app.patch_tree
            tree.reveal_selection(tree.root.children[-1].children[0])
            await pilot.pause()
            await pilot.press("space", "d")
            repo.commands.run("git", "stash", "push", "-u", "-m", "added externally")
            await pilot.click("#confirm-delete")
            await app.workers.wait_for_complete()
            assert len(repo.git.list_stashes()) == 2
            assert len(tree.root.children[-1].children) == 2

    asyncio.run(run_app())


def test_stash_keep_index_and_external_refresh(line_repository: StGitRepository) -> None:
    repo = line_repository
    repo.git.stage_files(("other.txt",))
    new = repo.root / "new.txt"
    new.write_text("untracked\n")

    async def run_app() -> None:
        app = StgLayersApp(repo)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "s", "escape")
            assert not repo.git.list_stashes()
            await pilot.press("backslash", "s")
            await pilot.click("#stash-keep-index")
            await pilot.click("#stash-untracked")
            await pilot.click("#confirm-stash")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [f.path for f in repo.git.load_staged_changes()] == ["other.txt"]
            assert [f.path for f in repo.git.load_unstaged_changes()] == ["new.txt"]
            assert len(repo.git.list_stashes()) == 1
            repo.commands.run("git", "stash", "drop")
            await app._refresh_changed_repository()
            assert str(app.patch_tree.root.children[-1].label) == "History"

    asyncio.run(run_app())


def test_failed_pop_retains_stash(line_repository: StGitRepository) -> None:
    repo = line_repository
    repo.commands.run("git", "stash", "push")
    saved = repo.git.list_stashes()
    path = repo.root / "other.txt"
    path.write_text("local changes\n")

    async def run_app() -> None:
        app = StgLayersApp(repo)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            tree.reveal_selection(tree.root.children[-1].children[0])
            await pilot.pause()
            await pilot.press("space", "p")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Error:" in str(app.query_one("#status", Static).content)
            assert repo.git.list_stashes() == saved
            assert path.read_text() == "local changes\n"

    asyncio.run(run_app())
