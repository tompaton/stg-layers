from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.widgets import Tree
from textual.widgets._tree import TreeNode

from stg_layers.models import FileChange, Patch, PatchStatus, TreeItem
from stg_layers.tree_builder import TreeBuilder

SEARCH_MATCH_STYLE = "black on yellow"
ACTIVE_SEARCH_MATCH_STYLE = "bold black on bright_yellow"


class LayerTree(Tree[TreeItem]):
    _search_spans: dict[TreeNode[TreeItem], tuple[tuple[int, int], ...]]
    _active_search_node: TreeNode[TreeItem] | None = None

    BINDINGS = [
        Binding("f", "toggle_file_view", "File view"),
        Binding("m", "choose_move_target", "Move to…", priority=True),
        Binding(
            "enter",
            "apply_selected_change",
            "Stage/unstage",
            show=False,
            priority=True,
        ),
        Binding("n", "create_patch", "New patch"),
        Binding("c", "patch_operation('commit')", "Commit patch"),
        Binding("C,shift+c", "patch_operation('uncommit')", "Uncommit", key_display="Shift+C"),
        Binding("h", "patch_operation('hide')", "Hide patch"),
        Binding("H,shift+h", "patch_operation('unhide')", "Unhide patch", key_display="Shift+H"),
        Binding("delete", "delete_selected", "Delete/discard"),
        Binding("e", "edit_patch", "Edit patch"),
        Binding("p", "patch_operation('push')", "Push patch"),
        Binding("P,shift+p", "patch_operation('pop')", "Pop patch", key_display="Shift+P"),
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

    async def action_toggle_file_view(self) -> None:
        await self.app.run_action("toggle_file_view")

    async def on_click(self, event: events.Click) -> None:
        if await self.app.run_action("cancel_search"):
            event.prevent_default()
            event.stop()

    async def action_choose_move_target(self) -> None:
        await self.app.run_action("choose_move_target(False)")

    async def action_move_change_down(self) -> None:
        await self.app.run_action("move_change_down")

    async def action_move_change_up(self) -> None:
        await self.app.run_action("move_change_up")

    async def action_edit_patch(self) -> None:
        await self.app.run_action("edit_selected_patch")

    async def action_create_patch(self) -> None:
        await self.app.run_action("create_patch")

    async def action_delete_selected(self) -> None:
        await self.app.run_action("delete_selected")

    async def action_patch_operation(self, operation: str) -> None:
        await self.app.run_action(f"patch_operation('{operation}')")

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
    ) -> None:
        state = TreeBuilder(self).build(
            patches,
            staged,
            unstaged,
            newest_first=newest_first,
            omitted_patch_statuses=omitted_patch_statuses,
            preferred_selection=preferred_selection,
            expansion_fallback_path=expansion_fallback_path,
        )
        if state.selection is not None:
            self.call_after_refresh(
                self._restore_tree_state, state.selection, state.expansion_states
            )

    def _restore_tree_state(
        self,
        node: TreeNode[TreeItem],
        expansion_states: list[tuple[TreeNode[TreeItem], bool]],
    ) -> None:
        for expanded_node, is_expanded in expansion_states:
            if is_expanded:
                expanded_node.expand()
            else:
                expanded_node.collapse()
        self.call_after_refresh(self.restore_selection, node)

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
        self.move_cursor(node, animate=False)
        self.post_message(self.NodeHighlighted(node))
