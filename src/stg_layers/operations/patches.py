"""Operations on named patches."""

import asyncio
from typing import TYPE_CHECKING, ClassVar, Literal

from stg_layers.command_screen import CommandScreen
from stg_layers.command_stack import CommandStack
from stg_layers.dialogs import DeletePatchDialog, PatchMessageDialog
from stg_layers.models import Patch, PatchStatus, TreeItem
from stg_layers.mover import MoveController

from .base import SelectionOperation

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp

type StackAction = Literal["push", "pop", "hide", "unhide", "commit"]


async def run_patch_operation(
    app: StgLayersApp,
    operation: StackAction | Literal["delete", "uncommit"],
    patch_name: str | None = None,
) -> None:
    target = f" on patch {patch_name}" if patch_name is not None else ""
    app._show_status(f"Running {operation}{target}...")
    async with app._handle_repository_conflict_error():
        await asyncio.to_thread(app.repository.patch_operation, operation, patch_name)
        await app._load_stack(
            preferred_selection=(
                TreeItem.for_patch_selection(patch_name) if patch_name is not None else None
            )
        )


class PatchOperation(SelectionOperation):
    allowed_statuses = tuple(PatchStatus)

    def is_applicable(self, item: TreeItem) -> bool:
        return item.is_patch

    def _eligible_patch(self, item: TreeItem) -> Patch | None:
        mover = MoveController(self.app.repository, self.app.patches)
        patch = mover.get_patch(item.patch_name)
        return patch if patch is not None and patch.status in self.allowed_statuses else None

    def is_enabled(self, item: TreeItem) -> bool:
        return self._eligible_patch(item) is not None

    async def _ready_patch(self, item: TreeItem) -> Patch | None:
        if not item.is_patch or not await self.app._ensure_repository_ready():
            return None
        # Waiting for a refresh can change the stack or remove the selected patch.
        return self._eligible_patch(item)


class RunPatchCommand(PatchOperation):
    key, label = "x", "Run command on patch…"
    allowed_statuses = (PatchStatus.APPLIED, PatchStatus.CURRENT)

    def is_applicable(self, item: TreeItem) -> bool:
        if item.stash_ref is not None:
            return False
        if item.is_commit:
            history = self.app._history
            return bool(history and item.commit_id == history[0].oid)
        return super().is_applicable(item)

    def is_enabled(self, item: TreeItem) -> bool:
        return item.is_commit or super().is_enabled(item)

    def label_for(self, item: TreeItem) -> str:
        return "Run command on stack base…" if item.is_commit else self.label

    async def execute(self, item: TreeItem) -> None:
        app = self.app
        if app._repository_busy or app.workers or not await app._ensure_repository_ready():
            return

        async with app._handle_repository_conflict_error():
            stack = await asyncio.to_thread(
                CommandStack,
                app.repository,
                app._config_path,
                item.patch_name,
                base_commit=item.commit_id,
            )
            await app.push_screen(CommandScreen(stack), app._on_command_close)


class StackOperation(PatchOperation):
    operation: ClassVar[StackAction]

    async def execute(self, item: TreeItem) -> None:
        patch = await self._ready_patch(item)
        if patch is not None:
            await run_patch_operation(self.app, self.operation, patch.name)


class Push(StackOperation):
    key, label = "p", "Push patch"
    allowed_statuses = (PatchStatus.UNAPPLIED,)
    operation = "push"


class Pop(StackOperation):
    key, label = "P", "Pop patch"
    allowed_statuses = (PatchStatus.APPLIED, PatchStatus.CURRENT)
    operation = "pop"


class EditPatch(PatchOperation):
    key, label = "e", "Edit patch message…"

    async def execute(self, item: TreeItem) -> None:
        patch = await self._ready_patch(item)
        if patch is None:
            return
        patch_name = patch.name
        self.app._show_status(f"Preparing to edit patch {patch_name}...")
        async with self.app._handle_repository_conflict_error():
            template = await asyncio.to_thread(
                self.app.repository.stg.edit_patch_template, patch_name
            )

            await self.app.push_screen(
                PatchMessageDialog(template, submit_label="Update"),
                lambda message: self._on_edited_patch_message(patch_name, message),
            )

    def _on_edited_patch_message(self, patch_name: str, message: str | None) -> None:
        if message is None:
            self.app._show_status(f"Editing patch {patch_name} cancelled.")
            return
        self.app.run_worker(self._edit_patch(patch_name, message), exclusive=True)

    async def _edit_patch(self, patch_name: str, message: str) -> None:
        if not await self.app._ensure_repository_ready():
            return
        self.app._show_status(f"Updating patch {patch_name}...")
        async with self.app._handle_repository_conflict_error():
            await asyncio.to_thread(self.app.repository.stg.edit_patch, patch_name, message)
            await self.app._load_stack()


class DeletePatch(PatchOperation):
    key, label = "d", "Delete patch…"

    async def execute(self, item: TreeItem) -> None:
        patch = await self._ready_patch(item)
        if patch is None:
            return
        patch_name = patch.name

        def confirmed(result: bool | None) -> None:
            if result:
                self.app.run_worker(
                    run_patch_operation(self.app, "delete", patch_name), exclusive=True
                )

        async with self.app._handle_repository_conflict_error():
            diffstat = await asyncio.to_thread(self.app.repository.patch_diffstat, patch_name)
            self.app.push_screen(DeletePatchDialog(patch_name, diffstat=diffstat), confirmed)


class VisiblePatchOperation(StackOperation):
    allowed_statuses = tuple(status for status in PatchStatus if status != PatchStatus.HIDDEN)


class Hide(VisiblePatchOperation):
    key, label = "h", "Hide patch"
    operation = "hide"


class Unhide(StackOperation):
    key, label = "H", "Unhide patch"
    allowed_statuses = (PatchStatus.HIDDEN,)
    operation = "unhide"


class CommitPatch(VisiblePatchOperation):
    key, label = "c", "Commit patch"
    operation = "commit"
