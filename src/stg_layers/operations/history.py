"""Operations on commits beneath the patch stack."""

from stg_layers.models import TreeItem

from .base import SelectionOperation
from .patches import run_patch_operation


class Uncommit(SelectionOperation):
    key, label = "u", "Uncommit"

    def is_applicable(self, item: TreeItem) -> bool:
        return item.is_commit and item.stash_ref is None

    def is_enabled(self, item: TreeItem) -> bool:
        history = self.app._history
        return bool(history and item.commit_id == history[0].oid)

    async def execute(self, item: TreeItem) -> None:
        if await self.app._ensure_repository_ready() and self.is_enabled(item):
            await run_patch_operation(self.app, "uncommit")
