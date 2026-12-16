from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.widgets import Tree
from textual.widgets._tree import TreeNode

from stg_layers.models import Commit, CommitDetails, FileChange, Patch, PatchStatus, TreeItem
from stg_layers.settings import TreeExpansion
from stg_layers.tree_builder import TreeBuilder
from stg_layers.tree_walker import walk_nodes

SEARCH_MATCH_STYLE = "black on yellow"
ACTIVE_SEARCH_MATCH_STYLE = "bold black on bright_yellow"


class LayerTree(Tree[TreeItem]):
    restoring_cursor = False
    _search_spans: dict[TreeNode[TreeItem], tuple[tuple[int, int], ...]]
    _active_search_node: TreeNode[TreeItem] | None = None

    BINDINGS = [
        Binding("f", "app.toggle_file_view", "File view", show=False),
        Binding("m", "app.choose_move_target(False)", "Move to…", priority=True, show=False),
        Binding(
            "enter",
            "apply_selected_change",
            "Stage/unstage",
            show=False,
            priority=True,
        ),
        Binding("n", "create_patch", "New patch", show=False),
        Binding("delete", "app.delete_selected", "Delete/discard", show=False),
        Binding("e", "app.edit_selected_patch", "Edit patch", show=False),
        Binding(
            "ctrl+down",
            "move_change_down",
            "Move change down",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+up",
            "move_change_up",
            "Move change up",
            show=False,
            priority=True,
        ),
        Binding("left", "collapse_or_parent", show=False),
        Binding("right", "expand_or_child", show=False),
    ]

    def __init__(self, *args, **kwargs) -> None:
        self._search_spans = {}
        self._remembered_expansion: TreeExpansion = {}
        super().__init__(*args, **kwargs)

    def show_search_matches(
        self,
        spans: dict[TreeNode[TreeItem], tuple[tuple[int, int], ...]],
        active: TreeNode[TreeItem] | None,
    ) -> None:
        previous = self._search_spans
        previous_active = self._active_search_node
        self._search_spans = spans
        self._active_search_node = active
        for node in previous.keys() | spans.keys():
            if node.line >= 0 and (
                previous.get(node) != spans.get(node)
                or (node is previous_active) != (node is active)
            ):
                node.refresh()

    def render_label(self, node: TreeNode[TreeItem], base_style: Style, style: Style) -> Text:
        label = super().render_label(node, base_style, style)
        if spans := self._search_spans.get(node):
            offset = len(label) - len(node.label)
            highlight = (
                ACTIVE_SEARCH_MATCH_STYLE
                if node is self._active_search_node
                else SEARCH_MATCH_STYLE
            )
            for start, end in spans:
                label.stylize(highlight, offset + start, offset + end)
        return label

    async def on_click(self, event: events.Click) -> None:
        if await self.app.run_action("cancel_search"):
            event.prevent_default()
            event.stop()

    async def action_move_change_down(self) -> None:
        await self.app.run_action("move_change_down")

    async def action_move_change_up(self) -> None:
        await self.app.run_action("move_change_up")

    async def action_create_patch(self) -> None:
        await self.app.run_action("create_patch")

    async def action_apply_selected_change(self) -> None:
        await self.app.run_action("apply_selected_change")

    def action_collapse_or_parent(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        if node.allow_expand and node.is_expanded:
            node.collapse()
        elif node.parent is not None and node.parent != self.root:
            self.move_cursor(node.parent, animate=False)

    async def action_expand_or_child(self) -> None:
        node = self.cursor_node
        if node is not None and node.data is not None and node.data.is_hunk:
            await self.app.run_action("focus_preview")
            return
        if node is None or not node.allow_expand:
            return
        if not node.is_expanded:
            node.expand()
        elif node.children:
            self.move_cursor(node.children[0], animate=False)

    def populate(
        self,
        patches: tuple[Patch, ...],
        staged: tuple[FileChange, ...],
        unstaged: tuple[FileChange, ...],
        *,
        newest_first: bool,
        omitted_patch_statuses: tuple[PatchStatus, ...] = (),
        preferred_selection: TreeItem | None = None,
        expansion_fallback_path: str | None = None,
        history: tuple[tuple[Commit, CommitDetails | None], ...] = (),
        saved_expansion: TreeExpansion | None = None,
        restore_cursor: bool = True,
    ) -> None:
        # Textual may highlight a temporary row while rebuilding the visible lines.
        self.restoring_cursor = not restore_cursor and bool(
            self.cursor_node and self.cursor_node.data
        )
        self._remembered_expansion = (
            saved_expansion if saved_expansion is not None else self.expansion_state()
        )
        state = TreeBuilder(self).build(
            patches,
            staged,
            unstaged,
            newest_first=newest_first,
            omitted_patch_statuses=omitted_patch_statuses,
            preferred_selection=preferred_selection,
            expansion_fallback_path=expansion_fallback_path,
            history=history,
            saved_expansion=self._remembered_expansion,
        )
        if state.selection is not None or state.expansion_states:
            self.call_after_refresh(
                self._restore_tree_state,
                state.selection if restore_cursor else None,
                state.expansion_states,
            )

    def _restore_tree_state(
        self,
        node: TreeNode[TreeItem] | None,
        expansion_states: list[tuple[TreeNode[TreeItem], bool]],
    ) -> None:
        for expanded_node, is_expanded in expansion_states:
            if is_expanded:
                expanded_node.expand()
            else:
                expanded_node.collapse()
        if node is not None:
            self.call_after_refresh(self.restore_selection, node)

    def expansion_state(self) -> TreeExpansion:
        return self._remembered_expansion | {
            node.data.selection_key: node.is_expanded
            for node in walk_nodes(self.root)
            if node.data is not None and node.allow_expand
        }

    def restore_descendant_expansion(self, parent: TreeNode[TreeItem]) -> None:
        states = []
        for node in walk_nodes(parent):
            if node.data is None or not node.allow_expand:
                continue
            expanded = self._remembered_expansion.get(node.data.selection_key)
            if expanded is not None:
                states.append((node, expanded))
        self._restore_tree_state(None, states)

    def reveal_selection(self, node: TreeNode[TreeItem]) -> None:
        ancestor = node.parent
        while ancestor is not None:
            ancestor.expand()
            ancestor = ancestor.parent
        self.call_after_refresh(self.restore_selection, node)

    def restore_selection(self, node: TreeNode[TreeItem]) -> None:
        ancestor = node.parent
        while ancestor is not None:
            if ancestor.data is not None and ancestor.data.is_directory:
                ancestor.expand()
            ancestor = ancestor.parent
        self.restoring_cursor = False
        self.move_cursor(node, animate=False)
        self.post_message(self.NodeHighlighted(node))
