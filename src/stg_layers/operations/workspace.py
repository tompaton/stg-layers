"""Workspace operations that do not require a tree selection."""

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from stg_layers.change_moves import ChangeSelection, MoveTarget
from stg_layers.command_matrix import MatrixScreen
from stg_layers.dialogs import (
    DeleteConfirmationDialog,
    NewPatchDialog,
    RebaseDialog,
    ViewSettingsDialog,
)
from stg_layers.errors import RepositoryError
from stg_layers.settings import ViewSettings

from .base import WorkspaceOperation

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


async def _run_stack_operation(
    app: StgLayersApp, status: str, operation: Callable[[], None]
) -> None:
    if not await app._ensure_repository_ready():
        return
    app._show_status(status)
    async with app._handle_repository_conflict_error():
        await asyncio.to_thread(operation)
        await app._load_stack()


class OutsideSearch(WorkspaceOperation):
    def is_enabled(self, item: None) -> bool:
        return not self.app._search.active


class Refresh(OutsideSearch):
    key, label = "r", "Refresh repository"

    async def execute(self, item: None) -> None:
        self.app.run_worker(self.app._load_stack(), exclusive=True)


class ResultsMatrix(OutsideSearch):
    key, label = "x", "Run commands…"

    def is_enabled(self, item: None) -> bool:
        return super().is_enabled(item) and not self.app._repository_busy and not self.app.workers

    async def execute(self, item: None) -> None:
        app = self.app
        if not await app._ensure_repository_ready():
            return
        async with app._handle_repository_conflict_error():
            screen = MatrixScreen(
                app.repository, app._config_path, app.newest_first, app.selected_item
            )
            await screen.load_matrix()
            await app.push_screen(screen, app._on_command_close)


class CreatePatch(WorkspaceOperation):
    key, label = "n", "New patch…"

    async def execute(self, item: None) -> None:
        if not await self.app._ensure_repository_ready():
            return
        self.app._show_status("Preparing a new patch...")
        async with self.app._handle_repository_conflict_error():
            template = await asyncio.to_thread(self.app.repository.stg.new_patch_template)

            _, staged, unstaged = self.app._loaded_data or ((), (), ())
            dialog = NewPatchDialog(template, staged=bool(staged), unstaged=bool(unstaged))

            def on_message(message: str | None) -> None:
                if message is None:
                    self.app._show_status("Patch creation cancelled.")
                    return
                staged_paths = tuple(file.path for file in staged) if dialog.staged.value else ()
                unstaged_paths = (
                    tuple(file.path for file in unstaged) if dialog.unstaged.value else ()
                )
                self.app.run_worker(
                    self._create(message, staged_paths, unstaged_paths), exclusive=True
                )

            await self.app.push_screen(dialog, on_message)

    async def _create(
        self, message: str, staged: tuple[str, ...], unstaged: tuple[str, ...]
    ) -> None:
        if not await self.app._ensure_repository_ready():
            return
        self.app._show_status("Creating patch...")
        repository = self.app.repository
        async with self.app._handle_repository_conflict_error():
            await asyncio.to_thread(repository.stg.create_patch, message)
            try:
                await asyncio.to_thread(self._include_changes, staged, unstaged)
            except RepositoryError as error:
                raise RepositoryError(
                    f"Patch created, but could not move all changes: {error}"
                ) from error
            finally:
                await self.app._load_stack()

    def _include_changes(self, staged: tuple[str, ...], unstaged: tuple[str, ...]) -> None:
        repository = self.app.repository
        if staged:
            repository.refresh_staged_files_to_current_patch(staged)
        if unstaged:
            current = repository.current_patch
            if current is None:
                raise RepositoryError("No current patch.")
            repository.move_to_target(
                ChangeSelection(MoveTarget(change_area="unstaged"), unstaged),
                MoveTarget(patch_name=current.name),
            )


class CleanStack(WorkspaceOperation):
    key, label = "c", "Clean empty patches…"

    async def execute(self, item: None) -> None:
        app = self.app
        if not await app._ensure_repository_ready():
            return
        async with app._report_repository_errors():
            patches = await asyncio.to_thread(app.repository.stg.empty_patches)
            if not patches:
                app._show_status("No empty patches to clean.")
                return

            def confirmed(delete: bool | None) -> None:
                if delete:
                    app.run_worker(
                        _run_stack_operation(
                            app, "Cleaning empty patches…", partial(app.repository.clean, patches)
                        ),
                        exclusive=True,
                    )

            prompt = (
                "Delete this empty patch?"
                if len(patches) == 1
                else f"Delete these {len(patches)} empty patches?"
            )
            app.push_screen(
                DeleteConfirmationDialog(prompt, "\n".join(patches), "Delete"), confirmed
            )


class Rebase(WorkspaceOperation):
    key, label = "b", "Rebase…"

    async def execute(self, item: None) -> None:
        self.app.push_screen(RebaseDialog(), self._on_rebase_options)

    def _on_rebase_options(self, options: tuple[bool, bool] | None) -> None:
        if options is not None:
            fetch, detect_merges = options
            self.app.run_worker(
                _run_stack_operation(
                    self.app,
                    "Rebasing patch stack…",
                    partial(self.app.repository.rebase, fetch=fetch, detect_merges=detect_merges),
                ),
                exclusive=True,
            )


class StartSearch(OutsideSearch):
    key, label = "/", "Search…"

    def is_enabled(self, item: None) -> bool:
        from stg_layers.diff_preview import DiffTextArea
        from stg_layers.tree_view import LayerTree

        app = self.app
        return (
            super().is_enabled(item)
            and isinstance(app.focused, (LayerTree, DiffTextArea))
            and app._auto_refresh_done.is_set()
            and not app._repository_busy
            and not app.workers
        )

    async def execute(self, item: None) -> None:
        self.app._search.start()


class ToggleTree(OutsideSearch):
    key = "t"

    def label_for(self, item: None) -> str:
        return "Hide tree" if self.app.tree_pane.display else "Show tree"

    async def execute(self, item: None) -> None:
        pane = self.app.tree_pane
        if pane.display:
            self.app.active_preview.focus()
            pane.display = False
        else:
            self.app.action_focus_tree()


class OpenViewSettings(OutsideSearch):
    key, label = "v", "View Settings…"

    async def execute(self, item: None) -> None:
        self.app.push_screen(ViewSettingsDialog(self.app._view_settings), self._apply_view_settings)

    def _apply_view_settings(self, settings: ViewSettings | None) -> None:
        from stg_layers.diff_preview import DiffTextArea

        if settings is None:
            return
        previous = self.app._view_settings
        self.app._view_settings = settings
        for preview in self.app.query(DiffTextArea):
            preview.soft_wrap = settings.word_wrap
            preview.show_line_numbers = settings.show_diff_line_numbers
        if self.app._loaded_data is not None and (
            settings.newest_first != previous.newest_first
            or settings.omitted_patch_statuses != previous.omitted_patch_statuses
        ):
            self.app.patch_tree.populate(
                *self.app._loaded_data,
                newest_first=self.app.newest_first,
                omitted_patch_statuses=settings.omitted_patch_statuses,
                history=self.app._commit_entries(self.app._history),
                stashes=self.app._commit_entries(self.app._stashes),
            )
            order = "newest first" if self.app.newest_first else "oldest first"
            self.app._show_status(f"Showing {order}.")
        if self.app._config_path is not None:
            try:
                settings.save(self.app._config_path)
            except OSError as error:
                self.app._show_status(f"Could not save View Settings: {error}")


class Quit(WorkspaceOperation):
    key, label = "q", "Quit"

    async def execute(self, item: None) -> None:
        await self.app.action_quit()
