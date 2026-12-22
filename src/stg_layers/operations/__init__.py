"""Textual shortcuts for operations available outside the menus."""

from enum import Enum, unique
from typing import TYPE_CHECKING

from textual.binding import Binding

from .base import SelectionOperation, WorkspaceOperation
from .changes import DiscardChanges, MoveLinesTo, MoveTo, Stage, StagePreview
from .patches import DeletePatch, EditPatch
from .preview import DiscardLines, MoveNewer, MoveOlder, ToggleFileView
from .workspace import CreatePatch, OpenViewSettings, Refresh, StartSearch, ToggleTree

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


@unique
class Shortcut(Enum):
    """Each bound command points directly to its menu operation."""

    REFRESH = Refresh
    CREATE_PATCH = CreatePatch
    START_SEARCH = StartSearch
    TOGGLE_TREE = ToggleTree
    VIEW_SETTINGS = OpenViewSettings
    EDIT_PATCH = EditPatch
    DELETE_PATCH = DeletePatch
    DISCARD_CHANGES = DiscardChanges
    TOGGLE_FILE_VIEW = ToggleFileView
    MOVE_TO = MoveTo
    MOVE_LINES_TO = MoveLinesTo
    STAGE = Stage
    STAGE_PREVIEW = StagePreview
    MOVE_OLDER = MoveOlder
    MOVE_NEWER = MoveNewer
    DISCARD_LINES = DiscardLines

    def binding(
        self, key: str, description: str, *, priority: bool = False, show: bool = False
    ) -> Binding:
        return Binding(
            key, f"app.operation({self.name!r})", description, priority=priority, show=show
        )

    def operation(self, app: StgLayersApp) -> WorkspaceOperation | SelectionOperation:
        return self.value(app)
