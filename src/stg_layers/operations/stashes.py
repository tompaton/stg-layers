"""Save local changes and restore or remove a selected Git stash."""

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from stg_layers.dialogs import DeleteConfirmationDialog, StashDialog, StashOptions
from stg_layers.errors import RepositoryError
from stg_layers.models import TreeItem

from .base import SelectionOperation, WorkspaceOperation

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


async def _run(app: StgLayersApp, operation: Callable[[], str]) -> None:
    if not await app._ensure_repository_ready():
        return
    async with app._report_repository_errors():
        try:
            message = await asyncio.to_thread(operation)
        except RepositoryError as error:
            # A failed apply can leave conflicts or partially restored files.
            message = f"Error: {error}"
        await app._load_stack(success_status=message)


class CreateStash(WorkspaceOperation):
    key, label = "s", "Stash changes…"

    async def execute(self, item: None) -> None:
        self.app.push_screen(StashDialog(), self._create)

    def _create(self, options: StashOptions | None) -> None:
        if options is None:
            return
        push = partial(
            self.app.repository.git.push_stash,
            staged=options.staged,
            include_untracked=options.include_untracked,
            keep_index=options.keep_index,
            message=options.message,
        )
        self.app.run_worker(_run(self.app, push), exclusive=True)


class StashOperation(SelectionOperation):
    def is_applicable(self, item: TreeItem) -> bool:
        return item.stash_ref is not None


class ApplyStash(StashOperation):
    key, label = "a", "Apply stash"
    pop = False

    async def execute(self, item: TreeItem) -> None:
        assert item.stash_ref and item.commit_id
        await _run(self.app, partial(self._apply, item.stash_ref, item.commit_id))

    def _apply(self, ref: str, oid: str) -> str:
        git = self.app.repository.git
        git.check_stash(ref, oid)
        git.apply_stash(oid)
        if self.pop:
            try:
                git.drop_selected_stash(ref, oid)
            except RepositoryError as error:
                raise RepositoryError(
                    f"Applied {oid[:12]}, but could not drop it. {error}"
                ) from error
            return f"Popped {ref}."
        return f"Applied {ref}."


class PopStash(ApplyStash):
    key, label = "p", "Pop stash"
    pop = True


class DropStash(StashOperation):
    key, label = "d", "Drop stash…"

    async def execute(self, item: TreeItem) -> None:
        ref, oid = item.stash_ref, item.commit_id
        assert ref and oid

        def drop() -> str:
            self.app.repository.git.drop_selected_stash(ref, oid)
            return f"Dropped {ref}."

        def confirmed(yes: bool | None) -> None:
            if yes:
                self.app.run_worker(_run(self.app, drop), exclusive=True)

        self.app.push_screen(
            DeleteConfirmationDialog(
                "Drop this stash without applying its changes?", item.title, "Drop"
            ),
            confirmed,
        )
