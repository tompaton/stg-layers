"""Workspace and selection commands shared by the menus and keyboard bindings."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from stg_layers.command_menu import MenuCommand
from stg_layers.models import TreeItem

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


@dataclass
class MenuEntry[T](ABC):
    app: StgLayersApp
    key: ClassVar[str]
    label: ClassVar[str]

    def is_applicable(self, item: T) -> bool:
        return True

    def is_enabled(self, item: T) -> bool:
        return True

    def label_for(self, item: T) -> str:
        return self.label

    @abstractmethod
    def command(self, item: T) -> MenuCommand: ...


class Operation[T](MenuEntry[T]):
    """An executable entry. Menu callbacks retain the item used to build the menu."""

    @abstractmethod
    async def execute(self, item: T) -> None: ...

    @abstractmethod
    def binding_item(self) -> T | None: ...

    def command(self, item: T) -> MenuCommand:
        return MenuCommand(
            self.key, self.label_for(item), partial(self._invoke, item), self.is_enabled(item)
        )

    async def _invoke(self, item: T) -> None:
        # Focus and selection can change while a menu is open.
        if self.binding_item() == item and self.is_applicable(item) and self.is_enabled(item):
            await self.execute(item)


class WorkspaceOperation(Operation[None]):
    def binding_item(self) -> None:
        return None

    async def execute_binding(self) -> None:
        await self.execute(None)

    def check_binding(self) -> bool:
        return self.is_applicable(None) and self.is_enabled(None)


class SelectionOperation(Operation[TreeItem]):
    def binding_item(self) -> TreeItem | None:
        return self.app.selected_item

    async def execute_binding(self) -> None:
        item = self.binding_item()
        if item is not None:
            await self.execute(item)

    def check_binding(self) -> bool:
        item = self.binding_item()
        return item is not None and self.is_applicable(item) and self.is_enabled(item)


def supports_lines(item: TreeItem) -> bool:
    return item.commit_id is None and (item.is_patch or item.is_file_or_hunk)


class PreviewOperation(SelectionOperation):
    def binding_item(self) -> TreeItem | None:
        return self.app._shown_item

    def is_applicable(self, item: TreeItem) -> bool:
        return supports_lines(item)


def commands[T](
    operations: tuple[type[MenuEntry[T]], ...], app: StgLayersApp, item: T
) -> tuple[MenuCommand, ...]:
    return tuple(
        operation.command(item) for cls in operations if (operation := cls(app)).is_applicable(item)
    )
