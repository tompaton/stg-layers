import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import ActiveBinding, Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Static, Tree
from textual.worker import Worker

from stg_layers.command_menu import CommandMenu, MenuCommand
from stg_layers.dialogs import ConflictDialog
from stg_layers.diff_preview import DiffPreview
from stg_layers.errors import RepositoryError
from stg_layers.file_preview import FilePreview
from stg_layers.models import Commit, CommitDetails, FileChange, FileConflict, Patch, TreeItem
from stg_layers.mover import MoveNotPerformed, MoveRepository, MoveResult
from stg_layers.operations import Shortcut, changes, history, patches, preview, stashes, workspace
from stg_layers.operations.base import commands
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.refresh import locate
from stg_layers.search import Search
from stg_layers.settings import (
    TreeExpansion,
    ViewSettings,
    load_tree_expansion,
    save_tree_expansion,
    tree_state_path,
)
from stg_layers.stg import StGit
from stg_layers.tree_builder import TreeBuilder
from stg_layers.tree_view import LayerTree
from stg_layers.tree_walker import walk_nodes


class StackReader(MoveRepository, Protocol):
    root: Path
    branch: str | None
    remote_url: str | None

    @property
    def stg(self) -> StGit: ...

    @property
    def current_patch(self) -> Patch | None: ...

    def refresh_identity(self) -> None: ...

    def load_history(self) -> tuple[Commit, ...]: ...

    def patch_diffstat(self, patch_name: str) -> str: ...

    def discarded_lines_diffstat(
        self, selection: HunkLineSelection, *, staged: bool = False, patch_name: str | None = None
    ) -> str: ...

    def patch_operation(self, operation: str, patch_name: str | None = None) -> None: ...

    def goto_clean_patch(self, name: str | None) -> None: ...

    def clean(self, patches: tuple[str, ...]) -> None: ...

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
        Shortcut.REFRESH.binding("r", "Refresh"),
        Shortcut.TOGGLE_TREE.binding("t", "Toggle tree"),
        Shortcut.VIEW_SETTINGS.binding("v", "View Settings"),
        Binding("q", "quit", "Quit", show=True),
        Shortcut.START_SEARCH.binding("slash", "Search", priority=True, show=True),
        Binding("up", "move_search(-1)", show=False, priority=True),
        Binding("down", "move_search(1)", show=False, priority=True),
        Binding("escape", "cancel_search", show=False, priority=True),
        Binding("tab,shift+tab", "focus_search", show=False, priority=True),
        Binding("tab,shift+tab", "focus_tree", show=False, priority=True),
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
        self._stashes: tuple[Commit, ...] = ()
        self._commit_details: dict[str, CommitDetails] = {}
        self._loading_commits: dict[str, Worker[None]] = {}
        self._loaded_identity: tuple[str | None, str | None] | None = None
        self._loaded_data: (
            tuple[
                tuple[Patch, ...],
                tuple[FileChange, ...],
                tuple[FileChange, ...],
            ]
            | None
        ) = None

    # UI composition and accessors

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

    @property
    def tree_pane(self) -> Vertical:
        return self.query_one("#tree-pane", Vertical)

    @property
    def patch_tree(self) -> LayerTree:
        return self.query_one("#patch-tree", LayerTree)

    @property
    def file_view(self) -> FilePreview:
        return self.query_one("#file-view", FilePreview)

    @property
    def diff_view(self) -> DiffPreview:
        return self.query_one("#diff-view", DiffPreview)

    @property
    def active_preview(self) -> DiffPreview | FilePreview:
        file_view = self.file_view
        return file_view if file_view.display else self.diff_view

    @property
    def selected_item(self) -> TreeItem | None:
        node = self.patch_tree.cursor_node
        return node.data if node is not None else None

    def _show_selection_title(self, title: str) -> None:
        self.query_one("#selection-title", Static).update(title)

    def _show_status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    # Bindings and actions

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

    def _show_tree_item(
        self, item: TreeItem | None, *, refreshing: bool = False, from_search: bool = False
    ) -> None:
        if item == self._shown_item:
            # Other layers of the same file may have changed.
            if refreshing:
                self.file_view.refresh_item()
            return
        if item is None:
            self.file_view.close()
            return
        if (
            self._shown_item is not None
            and item.patch_name != self._shown_item.patch_name
            and not self._search.active
            and not from_search
        ):
            self.tree_pane.display = True
        same_selection = self._shown_item is not None and item.matches_selection(self._shown_item)
        self._shown_item = item
        self.active_preview.show_item(item, same_selection=same_selection, refreshing=refreshing)

    def action_focus_tree(self) -> None:
        self.tree_pane.display = True
        self.patch_tree.focus()

    def action_focus_preview(self) -> None:
        self.active_preview.focus()

    def action_workspace_menu(self) -> None:
        entries = commands(
            (
                workspace.Refresh,
                workspace.CreatePatch,
                stashes.CreateStash,
                workspace.CleanStack,
                workspace.Rebase,
                workspace.ResultsMatrix,
                workspace.StartSearch,
                workspace.ToggleTree,
                workspace.OpenViewSettings,
                workspace.Quit,
            ),
            self,
            None,
        )
        self._open_command_menu("Workspace commands", entries)

    async def _on_command_close(self, refresh: bool | None) -> None:
        if self.repository.stack_operation_pending:
            files = await asyncio.to_thread(self.repository.git.conflicting_files)
            await self._show_conflict_dialog(files, operation_failed=True)
        elif refresh:
            self.run_worker(self._load_stack(only_if_changed=True))

    def action_selection_menu(self) -> None:
        item = self.selected_item
        if item is None:
            return
        patch_actions = (
            patches.Push,
            patches.Pop,
            patches.EditPatch,
            patches.Hide,
            patches.Unhide,
            patches.CommitPatch,
            history.Uncommit,
            stashes.ApplyStash,
            stashes.PopStash,
            stashes.DropStash,
            patches.RunPatchCommand,
        )
        if self.file_view.display:
            operations = (preview.ToggleFileView, preview.DiffStat)
        elif isinstance(self.focused, DiffPreview):
            operations = (
                changes.MoveLinesTo,
                *patch_actions,
                changes.StagePreview,
                preview.ToggleFileView,
                preview.MoveOlder,
                preview.MoveNewer,
                preview.DiscardLines,
                preview.DiffStat,
            )
        else:
            operations = (
                changes.MoveTo,
                *patch_actions,
                changes.Stage,
                preview.ToggleFileView,
                patches.DeletePatch,
                changes.DiscardChanges,
                preview.DiffStat,
            )
        entries = commands(operations, self, item)
        if entries:
            self._open_command_menu(f"Selection · {item.title}", entries)

    def _open_command_menu(self, title: str, commands: tuple[MenuCommand, ...]) -> None:
        focus = self.focused

        async def run_command(command: MenuCommand | None) -> None:
            self.screen.set_focus(focus)
            if command is not None and command.enabled:
                await command.execute()

        self.push_screen(CommandMenu(title, commands), run_command)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "operation":
            match parameters:
                case (str(name),) if name in Shortcut.__members__:
                    return Shortcut[name].operation(self).check_binding()
                case _:
                    return False
        if action == "focus_tree":
            return (
                len(self.screen_stack) == 1
                and not self._search.active
                and not self.tree_pane.display
            )
        if action in {"move_search", "cancel_search", "focus_search"}:
            return self._search.active
        if action in {"workspace_menu", "selection_menu"}:
            return not self._search.active and len(self.screen_stack) == 1
        return super().check_action(action, parameters)

    async def action_operation(self, name: str) -> None:
        await Shortcut[name].operation(self).execute_binding()

    async def action_move_change(self, up: bool) -> None:
        await changes.move_change(self, self.selected_item, toward_newer=up == self.newest_first)

    # Search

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

    # Stack and view state

    @property
    def newest_first(self) -> bool:
        return self._view_settings.newest_first

    @property
    def patches(self) -> tuple[Patch, ...]:
        """The current patch snapshot, or an empty tuple before the stack loads."""
        return self._loaded_data[0] if self._loaded_data is not None else ()

    def _applied_patch_names(self) -> set[str]:
        return {patch.name for patch in self.patches if patch.is_applied}

    def _require_loaded_patches(self) -> tuple[Patch, ...]:
        """Return the loaded stack, including an empty one, or report missing data."""
        if self._loaded_data is None:
            raise RepositoryError("The patch stack has not been loaded.")
        return self._loaded_data[0]

    # Load and refresh

    async def on_mount(self) -> None:
        await self._load_stack()
        self.set_interval(self.AUTO_REFRESH_INTERVAL, self._refresh_changed_repository)

    def on_unmount(self) -> None:
        self._save_tree_state()

    async def _load_stack(
        self,
        preferred_selection: TreeItem | None = None,
        expansion_fallback_path: str | None = None,
        *,
        only_if_changed: bool = False,
        preserve_layout: bool = False,
        success_status: str | None = None,
    ) -> None:
        if not only_if_changed and not preserve_layout:
            self.tree_pane.display = True

        async def on_error(_error: RepositoryError) -> None:
            if not only_if_changed:
                self._loaded_data = None
                self.file_view.refresh_item()
                root = self.patch_tree.root
                root.remove_children()
                root.add("Unable to load StGit stack", allow_expand=False)

        async with self._report_repository_errors(on_error=on_error):
            conflicting_files = await asyncio.to_thread(self.repository.git.conflicting_files)
            if conflicting_files:
                self._show_status("Merge conflicts detected; repository operations are locked.")
                await self._show_conflict_dialog(conflicting_files)
                return
            self._conflict_locked = False
            if not only_if_changed and success_status is None:
                self._show_status("Loading patch stack and working changes...")
            patches, staged, unstaged, history, saved_stashes, _ = await asyncio.gather(
                asyncio.to_thread(self.repository.stg.load_stack),
                asyncio.to_thread(self.repository.git.load_staged_changes),
                asyncio.to_thread(self.repository.git.load_unstaged_changes),
                asyncio.to_thread(self.repository.load_history),
                asyncio.to_thread(self.repository.git.list_stashes),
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
                and saved_stashes == self._stashes
            ):
                return
            if only_if_changed:
                self.tree_pane.display = True
            self._loaded_data = data
            self._history = history
            self._stashes = saved_stashes
            self._commit_details = {
                commit.oid: self._commit_details[commit.oid]
                for commit in (*history, *saved_stashes)
                if commit.oid in self._commit_details
            }
            self._loaded_identity = identity
            self.sub_title = self.repository.remote_url or ""
            tree = self.patch_tree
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
                history=self._commit_entries(self._history),
                stashes=self._commit_entries(self._stashes),
                saved_expansion=self._load_tree_state(),
                restore_cursor=not only_if_changed,
            )
            if only_if_changed:
                self._restore_after_refresh(tree, previous)
            else:
                self.file_view.refresh_item()
            count = len(patches)
            order = "newest first" if self.newest_first else "oldest first"
            self._show_status(
                success_status or f"Loaded {count} patch{'es' if count != 1 else ''} ({order})."
            )

    async def _reload_after_move(self, result: MoveResult) -> None:
        await self._load_stack(
            preferred_selection=result.selection,
            expansion_fallback_path=result.expansion_fallback_path,
            success_status=result.summary,
            preserve_layout=True,
        )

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

    def _restore_after_refresh(self, tree: LayerTree, previous: TreeItem | None) -> None:
        nodes = walk_nodes(tree.root)
        preview = self.active_preview
        selection, scroll, text = preview.selection, preview.scroll_offset, preview.text
        node, row = locate(nodes, previous, preview.source_row(previous))
        if node is None and previous is not None and nodes:
            node = nodes[0]
        if node is not None:
            item = node.data
            self._show_tree_item(item, refreshing=True)
            if (
                item
                and previous
                and (
                    item.matches_selection(previous)
                    or (item.file_path and item.file_path == previous.file_path)
                )
            ):
                preview.restore_selection(selection, scroll, text, item, row)
        if not self._search.refresh(nodes) and node is not None:
            tree.call_after_refresh(tree.reveal_selection, node)

    # Tree state persistence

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

    # Commit history and stashes

    def _commit_entries(
        self, commits: tuple[Commit, ...]
    ) -> tuple[tuple[Commit, CommitDetails | None], ...]:
        return tuple((commit, self._commit_details.get(commit.oid)) for commit in commits)

    def _request_commit_details(self, item: TreeItem | None) -> Worker[None] | None:
        if item is None or not item.is_commit:
            return None
        oid = item.commit_id
        assert oid is not None
        if oid in self._commit_details:
            return None
        if oid not in self._loading_commits:
            self._loading_commits[oid] = self.run_worker(
                self._load_commit_details(oid, stash=item.stash_ref is not None),
                group="commit-details",
            )
        return self._loading_commits[oid]

    async def _load_commit_details(self, oid: str, *, stash: bool) -> None:
        try:
            git = self.repository.git
            loader = git.stash_details if stash else git.commit_details
            details = await asyncio.to_thread(loader, oid)
        except RepositoryError as error:
            self._show_status(f"Could not load commit {oid[:12]}: {error}")
            return
        finally:
            self._loading_commits.pop(oid, None)

        tree = self.patch_tree
        for node in walk_nodes(tree.root):
            if node.data is None or not node.data.is_commit or node.data.commit_id != oid:
                continue
            self._commit_details[oid] = details
            TreeBuilder.set_commit_details(node, details)
            tree.restore_descendant_expansion(node)
            if node is tree.cursor_node:
                self._show_tree_item(node.data)

    # Conflict resolution and error handling

    async def _ensure_repository_ready(self) -> bool:
        await self._auto_refresh_done.wait()
        if self._conflict_locked:
            return False
        async with self._report_repository_errors():
            conflicting_files = await asyncio.to_thread(self.repository.git.conflicting_files)
            if conflicting_files:
                await self._show_conflict_dialog(conflicting_files)
                return False
            self._conflict_locked = False
            return True
        return False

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
        except MoveNotPerformed as error:
            self._show_status(str(error) or "No changes moved.")
        except RepositoryError as error:
            self._show_status(f"Error: {error}")
            if on_error is not None:
                await on_error(error)
        finally:
            self._repository_busy -= 1

    def _handle_repository_conflict_error(self) -> AbstractAsyncContextManager[None]:
        async def handle_error(error: RepositoryError) -> None:
            try:
                conflicting_files = await asyncio.to_thread(self.repository.git.conflicting_files)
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
                load_conflicting_files=self.repository.git.conflicting_files,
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

    def _on_repository_conflict_resolution(self, resolution: str | None) -> None:
        if resolution != "refresh":
            self.exit()
            return
        self._conflict_locked = False
        self.run_worker(self._load_stack(), exclusive=True)
