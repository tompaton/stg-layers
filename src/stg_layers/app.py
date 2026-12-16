import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from rich.text import Text
from textual import on
from textual.actions import parse
from textual.app import App, ComposeResult
from textual.binding import ActiveBinding, Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Static, Tree
from textual.widgets._tree import TreeNode
from textual.widgets.text_area import Selection

from stg_layers.change_moves import ChangeSelection, MoveTarget
from stg_layers.command_menu import CommandMenu, MenuCommand
from stg_layers.dialogs import (
    ConflictDialog,
    DeletePatchDialog,
    DiscardChangesDialog,
    MoveTargetDialog,
    PatchMessageDialog,
    RebaseDialog,
    ViewSettingsDialog,
)
from stg_layers.diff_preview import DiffPreview, DiffTextArea
from stg_layers.errors import RepositoryError
from stg_layers.file_preview import FilePreview
from stg_layers.models import (
    Commit,
    CommitDetails,
    FileChange,
    FileConflict,
    Patch,
    PatchStatus,
    TreeItem,
)
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.refresh import locate, remap_selection
from stg_layers.repository import PatchChangeMoveResult, PatchMoveResult
from stg_layers.search import Search
from stg_layers.settings import (
    TreeExpansion,
    ViewSettings,
    load_tree_expansion,
    save_tree_expansion,
    tree_state_path,
)
from stg_layers.tree_builder import TreeBuilder
from stg_layers.tree_view import LayerTree
from stg_layers.tree_walker import next_change_selection, walk_nodes


class MoveNotPerformed(Exception):
    """Stop a move and display its status without reloading the tree."""


class PatchChangeMoveError(Exception):
    def __init__(self, result: PatchChangeMoveResult, patch_name: str) -> None:
        self.result = result
        self.patch_name = patch_name
        super().__init__(result)


class StackReader(Protocol):
    root: Path
    branch: str | None
    remote_url: str | None

    def refresh_identity(self) -> None: ...

    def conflicting_files(self) -> tuple[FileConflict, ...]: ...

    def load_stack(self) -> tuple[Patch, ...]: ...

    def load_history(self) -> tuple[Commit, ...]: ...

    def load_commit_details(self, oid: str) -> CommitDetails: ...

    def load_staged_changes(self) -> tuple[FileChange, ...]: ...

    def load_unstaged_changes(self) -> tuple[FileChange, ...]: ...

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

    def patch_diffstat(self, patch_name: str) -> str: ...

    def unstaged_diffstat(self, paths: tuple[str, ...], *, hunk_diff: str | None = None) -> str: ...

    def discarded_lines_diffstat(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> str: ...

    def discard_files(self, paths: tuple[str, ...]) -> None: ...

    def discard_hunk(self, path: str, hunk_diff: str) -> None: ...

    def move_selected_lines(self, selection: HunkLineSelection, *, stage: bool) -> None: ...

    def discard_selected_lines(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> None: ...

    def stage_hunk(self, path: str, hunk_index: int) -> None: ...

    def unstage_hunk(self, path: str, hunk_index: int) -> None: ...

    def new_patch_template(self) -> str: ...

    def create_patch(self, message: str) -> None: ...

    def edit_patch_template(self, patch_name: str) -> str: ...

    def edit_patch(self, patch_name: str, message: str) -> None: ...

    def move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> None: ...

    def squash_message_template(self, source: str, target: str) -> str: ...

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

    def patch_operation(self, operation: str, patch_name: str | None = None) -> None: ...

    def clean(self) -> None: ...

    def rebase(self, *, fetch: bool, detect_merges: bool) -> None: ...

    def undo_stack_operation(self) -> None: ...

    def refresh_stack_operation(self) -> str | None: ...

    @property
    def stack_operation_pending(self) -> bool: ...

    @property
    def stack_operation_stash_reference(self) -> str | None: ...

    @property
    def stash_restore_conflict(self) -> bool: ...


class MainScreen(Screen):
    @property
    def active_bindings(self) -> dict[str, ActiveBinding]:
        bindings = super().active_bindings
        prefixes = ("space", "backslash", "slash")
        return {key: bindings[key] for key in prefixes if key in bindings} | bindings


class StgLayersApp(App[None]):
    TITLE = "StGit Layers"
    AUTO_REFRESH_INTERVAL = 2.0
    EMPTY_PREVIEW_TITLE = "Select a patch, file, or hunk."
    CSS = """
    #main {
        height: 1fr;
    }

    #tree-pane {
        width: 42%;
        border: round $primary;
    }

    #patch-tree {
        overflow-x: hidden;
    }

    #preview-pane {
        width: 1fr;
        border: round $primary;
        padding: 0 1;
    }

    #selection-title {
        height: auto;
        text-style: bold;
        padding-bottom: 1;
    }

    #diff-view, #file-view {
        height: 1fr;
    }

    #file-sticky-header {
        height: auto;
        max-height: 40%;
        padding: 0 1;
        overflow: hidden;
        background: $surface;
    }

    #status {
        height: 1;
        padding: 0 1;
    }

    #search-bar {
        height: 1;
        padding: 0 1;
    }

    #search-input {
        width: 22;
        max-width: 75%;
        height: 1;
        border: none;
        padding: 0 1;
    }

    #search-label, #search-count {
        width: auto;
    }
    """
    BINDINGS = [
        Binding("space", "selection_menu", "Selection menu", priority=True),
        Binding("backslash", "workspace_menu", "Workspace menu", key_display="\\"),
        Binding("r", "refresh_stack", "Refresh", show=False),
        Binding("v", "view_settings", "View Settings", show=False),
        Binding("q", "quit", "Quit", show=True),
        Binding("slash", "start_search", "Search", priority=True),
        Binding("up", "move_search(-1)", show=False, priority=True),
        Binding("down", "move_search(1)", show=False, priority=True),
        Binding("escape", "cancel_search", show=False, priority=True),
        Binding("tab,shift+tab", "focus_search", show=False, priority=True),
    ]

    def __init__(self, repository: StackReader, *, config_path: Path | None = None) -> None:
        super().__init__()
        self.repository = repository
        self.sub_title = repository.remote_url or ""
        self._config_path = config_path
        self._tree_state_path: Path | None = None
        self._layer_tree: LayerTree | None = None
        self._view_settings = ViewSettings.load(config_path) if config_path else ViewSettings()
        self._conflict_locked = False
        self._repository_busy = 0
        self._auto_refresh_done = asyncio.Event()
        self._auto_refresh_done.set()
        self._shown_item: TreeItem | None = None
        self._search = Search(self)
        self._history: tuple[Commit, ...] = ()
        self._commit_details: dict[str, CommitDetails] = {}
        self._loading_commits: set[str] = set()
        self._loaded_identity: tuple[str | None, str | None] | None = None
        self._loaded_data: (
            tuple[
                tuple[Patch, ...],
                tuple[FileChange, ...],
                tuple[FileChange, ...],
            ]
            | None
        ) = None

    @property
    def newest_first(self) -> bool:
        return self._view_settings.newest_first

    def _require_loaded_patches(self) -> tuple[Patch, ...]:
        """Return the loaded stack, including an empty one, or report missing data."""
        if self._loaded_data is None:
            raise RepositoryError("The patch stack has not been loaded.")
        return self._loaded_data[0]

    def _get_patch(self, name: str | None) -> Patch | None:
        """Find a patch in the current snapshot, or return None if unavailable."""
        if name is None or self._loaded_data is None:
            return None
        return next((patch for patch in self._require_loaded_patches() if patch.name == name), None)

    @property
    def _current_patch(self) -> Patch | None:
        if self._loaded_data is None:
            return None
        return next(
            (
                patch
                for patch in self._require_loaded_patches()
                if patch.status == PatchStatus.CURRENT
            ),
            None,
        )

    def _is_current(self, item: TreeItem) -> bool:
        """Return True if the given item is part of the current patch."""
        current = self._current_patch
        return current is not None and item.patch_name == current.name

    @staticmethod
    def _selected_paths(node: TreeNode[TreeItem]) -> tuple[str, ...]:
        return tuple(
            child.data.require_file_path()
            for child in walk_nodes(node)
            if child.data is not None and child.data.is_file
        )

    def _get_selected_patch(self) -> Patch | None:
        tree = self.query_one("#patch-tree", LayerTree)
        node = tree.cursor_node
        item = node.data if node is not None else None
        return self._get_patch(item.patch_name) if item is not None and item.is_patch else None

    def get_default_screen(self) -> Screen:
        return MainScreen(id="_default")

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="main"):
            with Vertical(id="tree-pane"):
                tree = LayerTree(self._repository_label(), id="patch-tree")
                self._layer_tree = tree
                tree.root.expand()
                yield tree
            with Vertical(id="preview-pane"):
                yield Static(self.EMPTY_PREVIEW_TITLE, id="selection-title", markup=False)
                yield DiffPreview(
                    id="diff-view",
                    soft_wrap=self._view_settings.word_wrap,
                    show_line_numbers=self._view_settings.show_diff_line_numbers,
                )
                sticky_header = Static(id="file-sticky-header")
                sticky_header.display = False
                yield sticky_header
                file_preview = FilePreview(
                    id="file-view",
                    soft_wrap=self._view_settings.word_wrap,
                    show_line_numbers=self._view_settings.show_diff_line_numbers,
                    sticky_header=sticky_header,
                )
                file_preview.display = False
                yield file_preview
        yield Static("Loading StGit stack...", id="status", markup=False)
        yield self._search.build_prompt()
        yield Footer(compact=True)

    def _repository_label(self) -> Text:
        root = self.repository.root
        home = Path.home()
        directory = f"~/{root.relative_to(home)}" if root.is_relative_to(home) else str(root)
        if root == home:
            directory = "~"
        branch = self.repository.branch or "detached HEAD"
        return Text(f"Repository {directory} [{branch}]", style="bold")

    async def on_mount(self) -> None:
        await self._load_stack()
        self.set_interval(self.AUTO_REFRESH_INTERVAL, self._refresh_changed_repository)

    def on_unmount(self) -> None:
        self._save_tree_state()

    def _save_tree_state(self) -> None:
        if self._tree_state_path is None or self._layer_tree is None:
            return
        try:
            save_tree_expansion(self._tree_state_path, self._layer_tree.expansion_state())
        except OSError as error:
            self.log.warning(f"Could not save tree state: {error}")

    def _load_tree_state(self) -> TreeExpansion | None:
        if self._config_path is None:
            return None
        path = tree_state_path(self._config_path, self.repository.root, self.repository.branch)
        if path == self._tree_state_path:
            return None
        self._save_tree_state()
        self._tree_state_path = path
        return load_tree_expansion(path)

    async def _refresh_changed_repository(self) -> None:
        if (
            self._repository_busy
            or self.workers
            or len(self.screen_stack) > 1
            or self._conflict_locked
            or self.repository.stack_operation_pending
        ):
            return
        self._auto_refresh_done.clear()
        try:
            await self._load_stack(only_if_changed=True)
        finally:
            self._auto_refresh_done.set()

    @on(Tree.NodeSelected)
    def on_tree_node_selected(self, event: Tree.NodeSelected[TreeItem]) -> None:
        self._show_tree_item(event.node.data)
        self._request_commit_details(event.node.data)

    @on(Tree.NodeHighlighted)
    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[TreeItem]) -> None:
        if isinstance(event.control, LayerTree) and event.control.restoring_cursor:
            return
        if event.node is event.control.cursor_node:
            self._show_tree_item(event.node.data)
            self._request_commit_details(event.node.data)
            event.control.refresh_bindings()

    @on(Tree.NodeExpanded)
    def on_tree_node_expanded(self, event: Tree.NodeExpanded[TreeItem]) -> None:
        self._request_commit_details(event.node.data)

    def _history_entries(self) -> tuple[tuple[Commit, CommitDetails | None], ...]:
        return tuple((commit, self._commit_details.get(commit.oid)) for commit in self._history)

    def _request_commit_details(self, item: TreeItem | None) -> None:
        if item is None or not item.is_commit:
            return
        oid = item.commit_id
        assert oid is not None
        if oid not in self._commit_details and oid not in self._loading_commits:
            self._loading_commits.add(oid)
            self.run_worker(self._load_commit_details(oid), group="commit-details")

    async def _load_commit_details(self, oid: str) -> None:
        try:
            details = await asyncio.to_thread(self.repository.load_commit_details, oid)
        except RepositoryError as error:
            self._show_status(f"Could not load commit {oid[:12]}: {error}")
            return
        finally:
            self._loading_commits.discard(oid)

        tree = self.query_one("#patch-tree", LayerTree)
        node = next(
            (
                node
                for node in walk_nodes(tree.root)
                if node.data is not None and node.data.is_commit and node.data.commit_id == oid
            ),
            None,
        )
        if node is not None:
            self._commit_details[oid] = details
            TreeBuilder.set_commit_details(node, details)
            tree.restore_descendant_expansion(node)
            if node is tree.cursor_node:
                self._show_tree_item(node.data)

    def _show_tree_item(self, item: TreeItem | None, *, refreshing: bool = False) -> None:
        if item == self._shown_item and not refreshing:
            return
        preview = self.query_one("#diff-view", DiffPreview)
        if item is None:
            if not preview.display:
                self._close_file_preview()
            return
        same_selection = (
            self._shown_item is not None and item.selection_key == self._shown_item.selection_key
        )
        self._shown_item = item
        if preview.display:
            self.query_one("#selection-title", Static).update(item.title)
        elif item.is_file or same_selection or (refreshing and item.file_path):
            self._refresh_file_preview()
        else:
            self._close_file_preview()
        scroll = preview.scroll_offset
        selection = preview.selection
        preview.load_diff(item.diff_text or "No text diff available.", header=item.commit_header)
        if same_selection:
            preview.selection = selection
            preview.scroll_to(scroll.x, scroll.y, animate=False, immediate=True)
        else:
            preview.scroll_home(animate=False, immediate=True)

    def action_focus_preview(self) -> None:
        file_preview = self.query_one("#file-view", FilePreview)
        if file_preview.display:
            file_preview.focus()
        else:
            self.query_one("#diff-view", DiffPreview).focus()

    def action_toggle_file_view(self) -> None:
        file_preview = self.query_one("#file-view", FilePreview)
        if file_preview.display:
            self._jump_to_patch_hunk(file_preview)
            return
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = node.data if node is not None else None
        if (
            item is None
            or item.commit_id is not None
            or item.file_path is None
            or self._loaded_data is None
        ):
            return
        self._show_tree_item(item)
        preview = self.query_one("#diff-view", DiffPreview)
        source_row = preview.cursor_location[0] if preview.has_focus else 1
        preview.display = False
        file_preview.display = True
        self._refresh_file_preview()
        file_preview.focus()
        if item.is_hunk:
            file_preview.call_after_refresh(file_preview.jump_to_hunk, item, source_row)

    def _jump_to_patch_hunk(self, file_preview: FilePreview) -> None:
        item = self._shown_item
        location = file_preview.hunk_at_cursor(item) if file_preview.has_focus and item else None
        self._close_file_preview()
        if location is None or item is None:
            return
        tree = self.query_one("#patch-tree", LayerTree)
        target = next(
            (
                node
                for node in walk_nodes(tree.root)
                if node.data is not None
                and node.data.file_path == item.file_path
                and location.matches(node.data)
            ),
            None,
        )
        if target is None or target.data is None:
            return
        self._show_tree_item(target.data)
        tree.reveal_selection(target)
        preview = self.query_one("#diff-view", DiffPreview)
        preview.call_after_refresh(preview.move_cursor, (location.row, 0))

    def action_move_file_layer(self, newer: bool) -> None:
        if not self.query_one("#file-view", FilePreview).display:
            return
        tree = self.query_one("#patch-tree", LayerTree)
        current = tree.cursor_node
        item = current.data if current is not None else None
        if item is None or item.file_path is None:
            return
        file_nodes = [
            node
            for node in walk_nodes(tree.root)
            if node.data is not None and node.data.is_file and node.data.file_path == item.file_path
        ]
        index = next(
            (
                index
                for index, node in enumerate(file_nodes)
                if node.data is not None and node.data.same_context_as(item)
            ),
            None,
        )
        if index is None:
            return
        candidates = (
            reversed(file_nodes[:index])
            if newer == self.newest_first
            else iter(file_nodes[index + 1 :])
        )
        applied = self._applied_patch_names()
        target = next(
            (
                node
                for node in candidates
                if node.data is not None
                and (node.data.change_area or node.data.patch_name in applied)
            ),
            None,
        )
        if target is not None:
            tree.reveal_selection(target)

    def _applied_patch_names(self) -> set[str]:
        patches = self._loaded_data[0] if self._loaded_data is not None else ()
        return {patch.name for patch in patches if patch.is_applied}

    def _refresh_file_preview(self) -> None:
        file_preview = self.query_one("#file-view", FilePreview)
        if not file_preview.display:
            return
        item = self._shown_item
        if (
            item is None
            or item.commit_id is not None
            or item.file_path is None
            or self._loaded_data is None
        ):
            self._close_file_preview()
            return
        file_preview.show_file(
            item.file_path,
            *self._loaded_data,
            selected_patch=item.patch_name,
            selected_area=item.change_area,
        )
        self.query_one("#selection-title", Static).update(f"File: {item.file_path}")

    def _close_file_preview(self) -> None:
        file_preview = self.query_one("#file-view", FilePreview)
        restore_focus = file_preview.has_focus
        file_preview.display = False
        file_preview.update_sticky_header()
        preview = self.query_one("#diff-view", DiffPreview)
        preview.display = True
        if self._shown_item is not None:
            self.query_one("#selection-title", Static).update(self._shown_item.title)
        if restore_focus:
            preview.focus()

    def _show_status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    def action_workspace_menu(self) -> None:
        self._open_command_menu(
            "Workspace commands",
            (
                ("r", "Refresh repository", "refresh_stack"),
                ("n", "New patch…", "create_patch"),
                ("c", "Clean empty patches", "clean_stack"),
                ("b", "Rebase…", "rebase_stack"),
                ("/", "Search…", "start_search"),
                ("v", "View Settings…", "view_settings"),
                ("q", "Quit", "quit"),
            ),
        )

    def action_selection_menu(self) -> None:
        tree = self.query_one("#patch-tree", LayerTree)
        node = tree.cursor_node
        item = node.data if node is not None else None
        choices = self._selection_menu_choices(item)
        if choices and item is not None:
            self._open_command_menu(f"Selection · {item.title}", choices)

    def _selection_menu_choices(self, item: TreeItem | None) -> tuple[tuple[str, str, str], ...]:
        if item is None:
            return ()
        from_preview = isinstance(self.focused, DiffPreview)
        if self.query_one("#file-view", FilePreview).display:
            return (("f", "Patch Preview", "toggle_file_view"),)
        if item.commit_id is not None:
            return (("u", "Uncommit", "patch_operation('uncommit')"),) if item.is_commit else ()
        move = ("m", "Move to…", f"choose_move_target({from_preview})")
        line_actions = (
            ("l", "Move lines…", "line_menu"),
            ("d", "Discard selected lines…", "discard_preview_lines"),
        )
        if item.is_patch:
            return (
                move,
                ("p", "Push patch", "patch_operation('push')"),
                ("P", "Pop patch", "patch_operation('pop')"),
                ("e", "Edit patch message…", "edit_selected_patch"),
                ("h", "Hide patch", "patch_operation('hide')"),
                ("H", "Unhide patch", "patch_operation('unhide')"),
                ("c", "Commit patch", "patch_operation('commit')"),
                *(line_actions if from_preview else (("d", "Delete patch…", "delete_selected"),)),
            )
        stage = (
            "a",
            "Unstage" if item.is_staged else "Stage",
            "apply_preview_change" if from_preview else "apply_selected_change",
        )
        if item.is_file_or_hunk:
            file_view = ("f", "File View", "toggle_file_view")
            commands = (move, stage, file_view) if item.change_area else (move, file_view)
            return (
                (*commands, *line_actions)
                if from_preview
                else (*commands, *self._discard_tree_choice(item))
            )
        if item.change_area and not from_preview:
            commands = (move, stage) if item.is_change_group else (stage,)
            return (*commands, *self._discard_tree_choice(item))
        return ()

    @staticmethod
    def _discard_tree_choice(item: TreeItem) -> tuple[tuple[str, str, str], ...]:
        return (("d", "Discard unstaged changes…", "delete_selected"),) if item.is_unstaged else ()

    def _open_command_menu(self, title: str, choices: tuple[tuple[str, str, str], ...]) -> None:
        focus = self.focused
        commands = tuple(self._menu_command(key, label, action) for key, label, action in choices)

        async def run_command(action: str | None) -> None:
            self.screen.set_focus(focus)
            if action is not None:
                await self.run_action(action)

        self.push_screen(CommandMenu(title, commands), run_command)

    def _menu_command(self, key: str, label: str, action: str) -> MenuCommand:
        if action == "line_menu":
            children = self._line_menu_commands()
            return MenuCommand(
                key, label, action, any(command.enabled for command in children), children
            )
        if action == "discard_preview_lines":
            return MenuCommand(key, label, action, self._has_selected_diff_lines())
        _, name, parameters = parse(action)
        return MenuCommand(key, label, action, bool(self.check_action(name, parameters)))

    def _has_selected_diff_lines(self) -> bool:
        item = self._shown_item
        if item is None:
            return False
        try:
            self.query_one("#diff-view", DiffPreview).selected_lines(item)
        except RepositoryError:
            return False
        return True

    def _line_menu_commands(self) -> tuple[MenuCommand, ...]:
        item = self._shown_item
        if item is None or not self._has_selected_diff_lines():
            return ()
        if item.is_unstaged:
            older, newer = "Stage lines", "Discard unstaged lines…"
        elif item.is_staged:
            older, newer = "Move lines into current patch", "Unstage lines"
        else:
            older, newer = "Move lines to older patch", "Move lines to newer patch"
            if self._is_current(item):
                newer = "Move lines into staged changes"
        can_move_older, can_move_newer = self._line_transfer_directions(item)
        return (
            MenuCommand("s", older, "stage_selected_lines", can_move_older),
            MenuCommand("d", newer, "remove_selected_lines", can_move_newer),
        )

    def _line_transfer_directions(self, item: TreeItem) -> tuple[bool, bool]:
        if not (item.is_patch or item.is_file_or_hunk):
            return False, False
        if item.is_unstaged:
            return True, True
        if item.is_staged:
            return self._current_patch is not None, True
        patches = self._loaded_data[0] if self._loaded_data is not None else ()
        for index, patch in enumerate(patches):
            if patch.name == item.patch_name and patch.is_applied:
                return (
                    index > 0 and patches[index - 1].is_applied,
                    patch.status == PatchStatus.CURRENT
                    or (index + 1 < len(patches) and patches[index + 1].is_applied),
                )
        return False, False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"patch_operation", "edit_selected_patch", "delete_selected"}:
            return self._check_tree_patch_action(action, parameters)
        if action in {"toggle_file_view", "choose_move_target"}:
            return self._check_view_or_move_action(action, parameters)
        if action in {"apply_selected_change", "apply_preview_change"}:
            return self._can_stage_tree_selection(from_preview=action == "apply_preview_change")
        if action == "preview_line_shortcut":
            item = self._shown_item
            return item is not None and self._line_transfer_directions(item)[bool(parameters[0])]
        if action == "start_search":
            return (
                isinstance(self.focused, (LayerTree, DiffTextArea))
                and not self._search.active
                and self._auto_refresh_done.is_set()
                and not self._repository_busy
                and not self.workers
            )
        if action in {"move_search", "cancel_search", "focus_search"}:
            return self._search.active
        if self._search.active and action in {"refresh_stack", "view_settings"}:
            return False
        if action in {"workspace_menu", "selection_menu"}:
            return not self._search.active and len(self.screen_stack) == 1
        return super().check_action(action, parameters)

    def _can_stage_tree_selection(self, *, from_preview: bool) -> bool:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = node.data if node is not None else None
        return bool(item and item.change_area and (not from_preview or item.is_file_or_hunk))

    def _check_view_or_move_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = node.data if node is not None else None
        if action == "toggle_file_view":
            return self.query_one("#file-view", FilePreview).display or bool(
                item and item.commit_id is None and item.is_file_or_hunk
            )
        from_preview = bool(parameters and parameters[0])
        if from_preview:
            item = self._shown_item
        return bool(
            item
            and (item.patch_name or item.change_area)
            and (
                item.is_patch or item.is_file_or_hunk or (item.is_change_group and not from_preview)
            )
        )

    def _check_tree_patch_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        operation = parameters[0] if action == "patch_operation" else action
        tree = self.query_one("#patch-tree", LayerTree)
        node = tree.cursor_node
        item = node.data if node is not None else None
        if operation == "uncommit":
            return bool(
                item and item.is_commit and self._history and item.commit_id == self._history[0].oid
            )
        if action == "delete_selected" and item is not None and item.is_unstaged:
            return True
        patch = self._get_selected_patch()
        if patch is None:
            return False
        if operation in {"commit", "hide"}:
            return patch.status != PatchStatus.HIDDEN
        allowed_statuses = {
            "unhide": (PatchStatus.HIDDEN,),
            "push": (PatchStatus.UNAPPLIED,),
            "pop": (PatchStatus.APPLIED, PatchStatus.CURRENT),
        }
        return patch.status in allowed_statuses.get(operation, tuple(PatchStatus))

    def action_start_search(self) -> None:
        self._search.start()

    def action_focus_search(self) -> None:
        self._search.focus()

    def action_move_search(self, step: int) -> None:
        self._search.move(step)

    def action_cancel_search(self) -> None:
        self._search.finish(cancel=True)

    @on(Input.Changed, "#search-input")
    def _update_search_results(self, event: Input.Changed) -> None:
        self._search.update(event.value)

    @on(Input.Submitted, "#search-input")
    def _accept_search(self) -> None:
        self._search.finish()

    async def _load_stack(
        self,
        preferred_selection: TreeItem | None = None,
        expansion_fallback_path: str | None = None,
        *,
        only_if_changed: bool = False,
    ) -> None:
        async def on_error(error: RepositoryError) -> None:
            if not only_if_changed:
                self._loaded_data = None
                self._refresh_file_preview()
                await self._show_error(error)

        async with self._report_repository_errors(on_error=on_error):
            conflicting_files = await asyncio.to_thread(self.repository.conflicting_files)
            if conflicting_files:
                self._show_status("Merge conflicts detected; repository operations are locked.")
                await self._show_conflict_dialog(conflicting_files)
                return
            self._conflict_locked = False
            if not only_if_changed:
                self._show_status("Loading patch stack and working changes...")
            patches, staged, unstaged, history, _ = await asyncio.gather(
                asyncio.to_thread(self.repository.load_stack),
                asyncio.to_thread(self.repository.load_staged_changes),
                asyncio.to_thread(self.repository.load_unstaged_changes),
                asyncio.to_thread(self.repository.load_history),
                asyncio.to_thread(self.repository.refresh_identity),
            )
            data = patches, staged, unstaged
            identity = self.repository.branch, self.repository.remote_url
            if (
                only_if_changed
                and data == self._loaded_data
                and self._loaded_data is not None
                and all(
                    patch.commit_header == previous.commit_header
                    for patch, previous in zip(patches, self._loaded_data[0], strict=True)
                )
                and identity == self._loaded_identity
                and history == self._history
            ):
                return
            self._loaded_data = data
            self._history = history
            self._commit_details = {
                commit.oid: self._commit_details[commit.oid]
                for commit in history
                if commit.oid in self._commit_details
            }
            self._loaded_identity = identity
            self.sub_title = self.repository.remote_url or ""
            tree = self.query_one("#patch-tree", LayerTree)
            tree.root.set_label(self._repository_label())
            previous = tree.cursor_node.data if tree.cursor_node else None
            tree.populate(
                patches,
                staged,
                unstaged,
                newest_first=self.newest_first,
                omitted_patch_statuses=self._view_settings.omitted_patch_statuses,
                preferred_selection=preferred_selection,
                expansion_fallback_path=expansion_fallback_path,
                history=self._history_entries(),
                saved_expansion=self._load_tree_state(),
                restore_cursor=not only_if_changed,
            )
            if only_if_changed:
                self._restore_after_refresh(tree, previous)
            else:
                self._refresh_file_preview()
            count = len(patches)
            order = "newest first" if self.newest_first else "oldest first"
            self._show_status(f"Loaded {count} patch{'es' if count != 1 else ''} ({order}).")

    def _restore_after_refresh(self, tree: LayerTree, previous: TreeItem | None) -> None:
        nodes = walk_nodes(tree.root)
        file_view = self.query_one(FilePreview)
        diff = self.query_one(DiffPreview)
        preview = file_view if file_view.display else diff
        selection, scroll, text = preview.selection, preview.scroll_offset, preview.text
        source_row = diff.cursor_location[0]
        if file_view.display and previous and previous.is_hunk:
            location = file_view.hunk_at_cursor(previous)
            if location and location.matches(previous):
                source_row = location.row
        node, row = locate(nodes, previous, source_row)
        if node is None and previous is not None and nodes:
            node = nodes[0]
        if node is not None:
            item = node.data
            self._show_tree_item(item, refreshing=file_view.display)
            if (
                item
                and previous
                and (
                    item.matches_selection(previous)
                    or (item.file_path and item.file_path == previous.file_path)
                )
            ):
                restored = remap_selection(selection, text, preview.text)
                if (
                    preview is diff
                    and item.is_hunk
                    and row >= 0
                    and selection.start[0] == selection.end[0]
                ):
                    restored = Selection.cursor((row, 0))
                preview.selection = restored
                preview.scroll_to(
                    scroll.x,
                    scroll.y + restored.end[0] - selection.end[0],
                    animate=False,
                    immediate=True,
                )
        if not self._search.refresh(nodes) and node is not None:
            tree.call_after_refresh(tree.reveal_selection, node)

    async def _show_error(self, _error: RepositoryError) -> None:
        tree = self.query_one("#patch-tree", Tree)
        tree.root.remove_children()
        tree.root.add("Unable to load StGit stack", allow_expand=False)

    async def _ensure_repository_ready(self) -> bool:
        await self._auto_refresh_done.wait()
        if self._conflict_locked:
            return False
        async with self._report_repository_errors():
            conflicting_files = await asyncio.to_thread(self.repository.conflicting_files)
            if conflicting_files:
                await self._show_conflict_dialog(conflicting_files)
                return False
            self._conflict_locked = False
            return True
        return False

    def _on_repository_conflict_resolution(self, resolution: str | None) -> None:
        if resolution != "refresh":
            self.exit()
            return
        self._conflict_locked = False
        self.run_worker(self._load_stack(), exclusive=True)

    @asynccontextmanager
    async def _report_repository_errors(
        self,
        *,
        on_error: Callable[[RepositoryError], Awaitable[None]] | None = None,
    ) -> AsyncGenerator[None]:
        """Report repository failures and optionally run recovery or cleanup."""
        self._repository_busy += 1
        try:
            yield
        except RepositoryError as error:
            self._show_status(f"Error: {error}")
            if on_error is not None:
                await on_error(error)
        finally:
            self._repository_busy -= 1

    def _handle_repository_conflict_error(self) -> AbstractAsyncContextManager[None]:
        async def handle_error(error: RepositoryError) -> None:
            try:
                conflicting_files = await asyncio.to_thread(self.repository.conflicting_files)
            except RepositoryError as conflict_check_error:
                self._show_status(
                    f"Error: {error}; could not check for conflicts: {conflict_check_error}"
                )
                conflicting_files = ()
            operation_failed = self.repository.stack_operation_pending
            if operation_failed or conflicting_files:
                await self._show_conflict_dialog(
                    conflicting_files, operation_failed=operation_failed
                )

        return self._report_repository_errors(on_error=handle_error)

    async def _show_conflict_dialog(
        self, conflicting_files: tuple[FileConflict, ...], *, operation_failed: bool = False
    ) -> None:
        self._conflict_locked = True
        await self.push_screen(
            ConflictDialog(
                operation_failed=operation_failed,
                load_conflicting_files=self.repository.conflicting_files,
                conflicting_files=conflicting_files,
                stash_reference=self.repository.stack_operation_stash_reference
                if operation_failed
                else None,
                stash_restore_conflict=operation_failed and self.repository.stash_restore_conflict,
            ),
            self._on_stack_operation_conflict_resolution
            if operation_failed
            else self._on_repository_conflict_resolution,
        )

    def _on_stack_operation_conflict_resolution(self, resolution: str | None) -> None:
        self.run_worker(
            self._finish_stack_operation_conflict_resolution(resolution),
            exclusive=True,
        )

    async def _finish_stack_operation_conflict_resolution(
        self,
        resolution: str | None,
    ) -> None:
        if resolution != "undo" and resolution != "refresh":
            self.exit()
            return
        async with self._handle_repository_conflict_error():
            retained_stash: str | None = None
            if resolution == "undo":
                await asyncio.to_thread(self.repository.undo_stack_operation)
            else:
                retained_stash = await asyncio.to_thread(self.repository.refresh_stack_operation)
            self._conflict_locked = False
            await self._load_stack()
            if retained_stash is not None:
                self._show_status(
                    "Repository refreshed. Local changes were manually resolved; recovery "
                    f"stash {retained_stash} was retained."
                )

    def action_view_settings(self) -> None:
        self.push_screen(ViewSettingsDialog(self._view_settings), self._apply_view_settings)

    async def action_clean_stack(self) -> None:
        await self._run_workspace_stack_operation("Cleaning empty patches…", self.repository.clean)

    def action_rebase_stack(self) -> None:
        self.push_screen(RebaseDialog(), self._on_rebase_options)

    def _on_rebase_options(self, options: tuple[bool, bool] | None) -> None:
        if options is not None:
            fetch, detect_merges = options
            self.run_worker(
                self._run_workspace_stack_operation(
                    "Rebasing patch stack…",
                    lambda: self.repository.rebase(fetch=fetch, detect_merges=detect_merges),
                ),
                exclusive=True,
            )

    async def _run_workspace_stack_operation(
        self, status: str, operation: Callable[[], None]
    ) -> None:
        if not await self._ensure_repository_ready():
            return
        self._show_status(status)
        async with self._handle_repository_conflict_error():
            await asyncio.to_thread(operation)
            await self._load_stack()

    def _apply_view_settings(self, settings: ViewSettings | None) -> None:
        if settings is None:
            return
        previous = self._view_settings
        self._view_settings = settings
        for preview in self.query(DiffTextArea):
            preview.soft_wrap = settings.word_wrap
            preview.show_line_numbers = settings.show_diff_line_numbers
        if self._loaded_data is not None and (
            settings.newest_first != previous.newest_first
            or settings.omitted_patch_statuses != previous.omitted_patch_statuses
        ):
            self.query_one("#patch-tree", LayerTree).populate(
                *self._loaded_data,
                newest_first=self.newest_first,
                omitted_patch_statuses=settings.omitted_patch_statuses,
                history=self._history_entries(),
            )
            order = "newest first" if self.newest_first else "oldest first"
            self._show_status(f"Showing {order}.")
        if self._config_path is not None:
            try:
                settings.save(self._config_path)
            except OSError as error:
                self._show_status(f"Could not save View Settings: {error}")

    async def action_create_patch(self) -> None:
        if not await self._ensure_repository_ready():
            return
        self._show_status("Preparing a new patch...")
        async with self._handle_repository_conflict_error():
            template = await asyncio.to_thread(self.repository.new_patch_template)

            await self.push_screen(PatchMessageDialog(template), self._on_patch_message)

    async def action_edit_selected_patch(self) -> None:
        if not await self._ensure_repository_ready():
            return

        patch = self._get_selected_patch()
        if patch is None:
            return

        patch_name = patch.name
        self._show_status(f"Preparing to edit patch {patch_name}...")
        async with self._handle_repository_conflict_error():
            template = await asyncio.to_thread(self.repository.edit_patch_template, patch_name)

            await self.push_screen(
                PatchMessageDialog(template, submit_label="Update"),
                lambda message: self._on_edited_patch_message(patch_name, message),
            )

    def _on_edited_patch_message(self, patch_name: str, message: str | None) -> None:
        if message is None:
            self._show_status(f"Editing patch {patch_name} cancelled.")
            return
        self.run_worker(self._edit_patch(patch_name, message), exclusive=True)

    async def _edit_patch(self, patch_name: str, message: str) -> None:
        if not await self._ensure_repository_ready():
            return
        self._show_status(f"Updating patch {patch_name}...")
        async with self._handle_repository_conflict_error():
            await asyncio.to_thread(self.repository.edit_patch, patch_name, message)
            await self._load_stack()

    def _on_patch_message(self, message: str | None) -> None:
        if message is None:
            self._show_status("Patch creation cancelled.")
            return
        self.run_worker(self._create_patch(message), exclusive=True)

    async def _create_patch(self, message: str) -> None:
        if not await self._ensure_repository_ready():
            return
        self._show_status("Creating patch...")
        async with self._handle_repository_conflict_error():
            await asyncio.to_thread(self.repository.create_patch, message)
            await self._load_stack()

    def action_refresh_stack(self) -> None:
        self.run_worker(self._load_stack(), exclusive=True)

    async def action_delete_selected(self) -> None:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = node.data if node is not None else None
        if node is None or item is None or not item.is_unstaged:
            await self.action_patch_operation("delete")
            return
        if not await self._ensure_repository_ready():
            return
        async with self._handle_repository_conflict_error(), self._handle_move_status():
            paths = self._move_paths(item, node)
            selection = item.as_group_selection()
            if item.is_file_or_hunk:
                selection = next_change_selection(node, item) or selection

            def confirmed(result: bool | None) -> None:
                if result:
                    self.run_worker(self._discard_changes(item, paths, selection), exclusive=True)

            diffstat = await asyncio.to_thread(
                self.repository.unstaged_diffstat,
                paths,
                hunk_diff=item.diff_text if item.is_hunk else None,
            )
            self.push_screen(DiscardChangesDialog(item.title, diffstat=diffstat), confirmed)

    async def _discard_changes(
        self, item: TreeItem, paths: tuple[str, ...], selection: TreeItem
    ) -> None:
        if not await self._ensure_repository_ready():
            return
        async with self._handle_repository_conflict_error():
            self._show_status(f"Discarding unstaged changes in {item.title}...")
            if item.is_hunk:
                await asyncio.to_thread(
                    self.repository.discard_hunk, item.require_file_path(), item.diff_text
                )
            else:
                await asyncio.to_thread(self.repository.discard_files, paths)
            await self._load_stack(preferred_selection=selection)

    async def action_patch_operation(self, operation: str) -> None:
        if not await self._ensure_repository_ready():
            return

        if operation == "uncommit":
            await self._run_patch_operation(operation, None)
            return

        patch = self._get_selected_patch()
        if patch is None:
            self._show_status(f"Select a patch to {operation}.")
            return

        if operation == "push" and patch.status != PatchStatus.UNAPPLIED:
            self._show_status("Select an unapplied patch to push.")
            return

        if operation == "pop" and patch.status not in {PatchStatus.APPLIED, PatchStatus.CURRENT}:
            self._show_status("Select an applied patch to pop.")
            return

        patch_name = patch.name

        def delete_callback(result: bool | None) -> None:
            if result:
                self.run_worker(self._run_patch_operation(operation, patch_name), exclusive=True)

        if operation == "delete":
            async with self._handle_repository_conflict_error():
                diffstat = await asyncio.to_thread(self.repository.patch_diffstat, patch_name)
                self.push_screen(DeletePatchDialog(patch_name, diffstat=diffstat), delete_callback)
        else:
            await self._run_patch_operation(operation, patch_name)

    async def _run_patch_operation(self, operation: str, patch_name: str | None = None) -> None:
        target = f" on patch {patch_name}" if patch_name is not None else ""
        self._show_status(f"Running {operation}{target}...")
        async with self._handle_repository_conflict_error():
            await asyncio.to_thread(self.repository.patch_operation, operation, patch_name)
            await self._load_stack(
                preferred_selection=(
                    TreeItem.for_patch_selection(patch_name) if patch_name is not None else None
                )
            )

    async def action_move_change_down(self) -> None:
        await self._move_change(toward_newer=not self.newest_first)

    async def action_move_change_up(self) -> None:
        await self._move_change(toward_newer=self.newest_first)

    async def action_stage_selected_lines(self) -> None:
        await self._move_change(toward_newer=False, lines_only=True)

    async def action_preview_line_shortcut(self, toward_newer: bool) -> None:
        await self._move_change(toward_newer=toward_newer, lines_only=True)

    async def action_remove_selected_lines(self) -> None:
        await self._move_change(toward_newer=True, lines_only=True)

    async def action_apply_preview_change(self) -> None:
        await self.action_apply_selected_change(allow_groups=False)

    async def action_apply_selected_change(self, *, allow_groups: bool = True) -> None:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = node.data if node is not None else None
        if node is None or item is None:
            return
        if not allow_groups and not item.is_file_or_hunk:
            return
        if item.is_staged or item.is_unstaged:
            await self._move_change(toward_newer=item.is_staged, advance_selection=True)

    async def _move_change(
        self,
        *,
        toward_newer: bool,
        advance_selection: bool = False,
        lines_only: bool = False,
    ) -> None:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        if node is None:
            return
        item = self._shown_item if lines_only else node.data
        if item is None:
            return
        if lines_only and not (item.is_working_change or item.is_patch or item.is_patch_change):
            return
        async with self._handle_repository_conflict_error(), self._handle_move_status():
            line_selection = (
                self.query_one("#diff-view", DiffPreview).selected_lines(item)
                if lines_only
                else None
            )
            if not await self._ensure_repository_ready():
                return
            selection = await self._dispatch_move(
                item, node, toward_newer=toward_newer, line_selection=line_selection
            )
            if advance_selection:
                if item.is_file_group:
                    selection = item.as_group_selection()
                else:
                    selection = next_change_selection(node, item) or selection
            path = item.file_path
            await self._load_stack(
                preferred_selection=selection,
                expansion_fallback_path=path if selection.file_path == path else None,
            )

    @asynccontextmanager
    async def _handle_move_status(self) -> AsyncGenerator[None]:
        try:
            yield
        except MoveNotPerformed as error:
            if str(error):
                self._show_status(str(error))
        except PatchChangeMoveError as error:
            if error.result == PatchChangeMoveResult.STACK_EDGE:
                message = f"Patch {error.patch_name} is at the edge of the stack."
            elif error.result == PatchChangeMoveResult.APPLICATION_BOUNDARY:
                message = "Changes can only be moved between adjacent applied patches."
            else:
                message = "Changes can only be moved from applied patches."
            self._show_status(message)

    async def _dispatch_move(
        self,
        item: TreeItem,
        node: TreeNode[TreeItem],
        *,
        toward_newer: bool,
        line_selection: HunkLineSelection | None = None,
    ) -> TreeItem:
        if item.is_patch and line_selection is None:
            return await self._reorder_selected_patch(item, toward_newer=toward_newer)
        elif item.is_unstaged:
            if toward_newer:
                if line_selection is not None:
                    await self._confirm_discard_selected_lines(item, line_selection)
                    raise MoveNotPerformed()
                self._move_paths(item, node)
                raise MoveNotPerformed(
                    "Unstaged changes are at the edge." if item.is_file_group else ""
                )
            return await self._move_changes_between_areas(item, node, line_selection)
        elif item.is_staged:
            if toward_newer:
                return await self._move_changes_between_areas(item, node, line_selection)
            else:
                return await self._move_staged_changes_to_current_patch(item, node, line_selection)
        elif item.patch_name is not None:
            if self._is_current(item) and toward_newer:
                return await self._spill_current_patch_changes(item, node, line_selection)
            else:
                return await self._move_patch_changes(
                    item, node, line_selection, toward_newer=toward_newer
                )

        raise MoveNotPerformed()

    def _move_paths(self, item: TreeItem, node: TreeNode[TreeItem]) -> tuple[str, ...]:
        paths = self._selected_paths(node) if item.is_file_group else (item.require_file_path(),)
        if not paths:
            raise MoveNotPerformed("No files to move in this group.")
        return paths

    async def _reorder_selected_patch(self, item: TreeItem, *, toward_newer: bool) -> TreeItem:
        patch_name = item.require_patch_name()

        direction = "toward newer patches" if toward_newer else "toward older patches"
        self._show_status(f"Moving patch {patch_name} one position {direction}...")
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
        return item.as_selection()

    async def _move_patch_changes(
        self,
        item: TreeItem,
        node: TreeNode[TreeItem],
        line_selection: HunkLineSelection | None,
        *,
        toward_newer: bool,
    ) -> TreeItem:
        source_patch = self._get_patch(item.patch_name)
        if source_patch is None:
            raise MoveNotPerformed()
        patch_name = source_patch.name
        direction = "newer" if toward_newer else "older"
        self._show_status(f"Moving {item.title} {direction} from patch {patch_name}...")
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
                self._move_paths(item, node),
                toward_newer=toward_newer,
            )
        if result != PatchChangeMoveResult.MOVED:
            raise PatchChangeMoveError(result, patch_name)
        if moved_to is None:
            raise MoveNotPerformed(f"Could not determine the destination patch for {item.title}.")
        return (
            item.as_selection()
            if line_selection is not None
            else item.as_selection(patch_name=moved_to)
        )

    async def _move_changes_between_areas(
        self,
        item: TreeItem,
        node: TreeNode[TreeItem],
        line_selection: HunkLineSelection | None,
    ) -> TreeItem:
        stage = item.is_unstaged
        if line_selection is not None:
            await asyncio.to_thread(
                self.repository.move_selected_lines, line_selection, stage=stage
            )
            return item.as_selection()
        target_area = "staged" if stage else "unstaged"
        paths = self._move_paths(item, node)

        verb = "Staging" if stage else "Unstaging"
        target = "hunk" if item.is_hunk else "files"
        self._show_status(f"{verb} {target} in {item.title}...")
        if item.hunk_index is None:
            operation = self.repository.stage_files if stage else self.repository.unstage_files
            await asyncio.to_thread(operation, paths)
        else:
            operation = self.repository.stage_hunk if stage else self.repository.unstage_hunk
            await asyncio.to_thread(operation, item.require_file_path(), item.hunk_index)

        preferred_selection = item.as_selection(change_area=target_area)
        return preferred_selection

    async def _move_staged_changes_to_current_patch(
        self,
        item: TreeItem,
        node: TreeNode[TreeItem],
        line_selection: HunkLineSelection | None,
    ) -> TreeItem:
        paths = self._move_paths(item, node)
        current_patch = self._current_patch
        if current_patch is None:
            raise MoveNotPerformed("There is no current patch to refresh.")
        self._show_status(f"Moving {item.title} into the current patch...")
        if line_selection is not None:
            await asyncio.to_thread(
                self.repository.refresh_staged_lines_to_current_patch, line_selection
            )
            return item.as_selection()
        if item.is_hunk:
            await asyncio.to_thread(
                self.repository.refresh_staged_hunk_to_current_patch,
                item.require_file_path(),
                item.diff_text,
            )
        else:
            await asyncio.to_thread(self.repository.refresh_staged_files_to_current_patch, paths)
        return item.as_selection(patch_name=current_patch.name)

    async def _spill_current_patch_changes(
        self,
        item: TreeItem,
        node: TreeNode[TreeItem],
        line_selection: HunkLineSelection | None,
    ) -> TreeItem:
        if line_selection is not None:
            self._show_status(f"Moving selected lines in {item.title} into staged changes...")
            await asyncio.to_thread(
                self.repository.move_current_patch_lines_to_staged, line_selection
            )
            return item.as_selection()
        paths = self._move_paths(item, node)
        self._show_status(f"Moving {item.title} out of the current patch...")
        if item.is_hunk:
            await asyncio.to_thread(
                self.repository.spill_current_patch_hunk, item.require_file_path(), item.diff_text
            )
        else:
            await asyncio.to_thread(self.repository.spill_current_patch_files, paths)
        return item.as_selection(change_area="staged")

    async def action_choose_move_target(self, preview: bool = False) -> None:
        node = self.query_one("#patch-tree", LayerTree).cursor_node
        item = self._shown_item if preview else node.data if node else None
        if item is None or node is None:
            return
        if not (item.change_area or item.patch_name):
            return
        async with self._handle_repository_conflict_error(), self._handle_move_status():
            lines = (
                self.query_one("#diff-view", DiffPreview).selected_lines(item) if preview else None
            )
            paths = (lines.path,) if lines else self._target_move_paths(item, node)
            selection = ChangeSelection(
                MoveTarget(change_area=item.change_area, patch_name=item.patch_name),
                paths,
                hunk_diff=item.diff_text if item.is_hunk and not preview else None,
                lines=lines,
                whole_patch=item.is_patch and not preview,
            )
            if not await self._ensure_repository_ready():
                return
            patches = tuple(
                patch
                for patch in self._require_loaded_patches()
                if patch.status != PatchStatus.HIDDEN
            )
            if self.newest_first:
                patches = tuple(reversed(patches))
            targets = (
                MoveTarget(change_area="unstaged"),
                MoveTarget(change_area="staged"),
            ) + tuple(MoveTarget(patch_name=patch.name) for patch in patches)
            self.push_screen(
                MoveTargetDialog(
                    f"selected lines of {lines.path}" if lines else item.title,
                    tuple(target for target in targets if target != selection.source),
                    patches=patches,
                ),
                lambda target: self._on_move_target(selection, target),
            )

    def _target_move_paths(self, item: TreeItem, node: TreeNode[TreeItem]) -> tuple[str, ...]:
        if item.is_patch:
            patch = self._get_patch(item.patch_name)
            return tuple(file.path for file in patch.files) if patch else ()
        return self._move_paths(item, node)

    def _on_move_target(self, selection: ChangeSelection, target: MoveTarget | None) -> None:
        if target is not None:
            self.run_worker(self._prepare_target_move(selection, target), exclusive=True)

    async def _prepare_target_move(self, selection: ChangeSelection, target: MoveTarget) -> None:
        if not selection.whole_patch or target.patch_name is None:
            await self._move_to_target(selection, target)
            return
        if not await self._ensure_repository_ready():
            return
        async with self._handle_repository_conflict_error():
            template = await asyncio.to_thread(
                self.repository.squash_message_template,
                selection.source.patch_name or "",
                target.patch_name,
            )
            self.push_screen(
                PatchMessageDialog(template, submit_label="Update"),
                lambda message: self._on_squash_message(selection, target, message),
            )

    def _on_squash_message(
        self, selection: ChangeSelection, target: MoveTarget, message: str | None
    ) -> None:
        if message is not None:
            self.run_worker(
                self._move_to_target(selection, target, message=message), exclusive=True
            )

    async def _move_to_target(
        self, selection: ChangeSelection, target: MoveTarget, *, message: str | None = None
    ) -> None:
        if not await self._ensure_repository_ready():
            return
        async with self._handle_repository_conflict_error():
            self._show_status(f"Moving changes to {target.label}...")
            await asyncio.to_thread(
                self.repository.move_to_target, selection, target, message=message
            )
            preferred = (
                TreeItem.for_patch_selection(target.patch_name)
                if target.patch_name is not None
                else TreeItem.for_change_group(target.change_area or "unstaged")[0].as_selection()
            )
            await self._load_stack(preferred_selection=preferred)

    async def action_discard_preview_lines(self) -> None:
        item = self._shown_item
        if item is None or not (item.is_working_change or item.is_patch or item.is_patch_change):
            return
        async with self._handle_repository_conflict_error():
            selection = self.query_one("#diff-view", DiffPreview).selected_lines(item)
            if await self._ensure_repository_ready():
                await self._confirm_discard_selected_lines(item, selection)

    async def _confirm_discard_selected_lines(
        self, item: TreeItem, selection: HunkLineSelection
    ) -> None:
        def confirmed(result: bool | None) -> None:
            if result:
                self.run_worker(self._discard_selected_lines(item, selection), exclusive=True)

        diffstat = await asyncio.to_thread(
            self.repository.discarded_lines_diffstat,
            selection,
            staged=item.is_staged,
            patch_name=item.patch_name,
        )
        self.push_screen(
            DiscardChangesDialog(
                f"selected lines of {selection.path}",
                diffstat=diffstat,
                source=f"patch {item.patch_name}" if item.patch_name else item.change_area,
            ),
            confirmed,
        )

    async def _discard_selected_lines(self, item: TreeItem, selection: HunkLineSelection) -> None:
        if not await self._ensure_repository_ready():
            return
        async with self._handle_repository_conflict_error():
            self._show_status(f"Discarding selected lines in {selection.path}...")
            await asyncio.to_thread(
                self.repository.discard_selected_lines,
                selection,
                staged=item.is_staged,
                patch_name=item.patch_name,
            )
            await self._load_stack(
                preferred_selection=item.as_selection(), expansion_fallback_path=selection.path
            )
