import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import islice
from typing import TYPE_CHECKING

from textual.containers import Horizontal
from textual.geometry import Offset
from textual.timer import Timer
from textual.widgets import Input, Static
from textual.widgets._tree import TreeNode
from textual.widgets.text_area import Selection

from stg_layers.diff_preview import DiffPreview, DiffTextArea
from stg_layers.file_preview import FilePreview, HunkLocation
from stg_layers.models import TreeItem
from stg_layers.refresh import locate, remap_selection
from stg_layers.tree_view import LayerTree
from stg_layers.tree_walker import iter_nodes

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp


@dataclass(frozen=True)
class SearchOrigin:
    focused: LayerTree | DiffTextArea
    node: TreeNode[TreeItem] | None
    tree_scroll: Offset
    shown_item: TreeItem | None
    preview: DiffTextArea
    selection: Selection
    preview_scroll: Offset
    search_node: TreeNode[TreeItem] | None
    search_row: int
    tree_order: dict[TreeNode[TreeItem], int]


@dataclass(frozen=True)
class TreeMatch:
    node: TreeNode[TreeItem]
    spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class DiffMatch:
    node: TreeNode[TreeItem]
    row: int
    spans: tuple[tuple[int, int], ...]

    def location(self) -> HunkLocation:
        item = self.node.data
        assert item is not None and item.hunk_index is not None
        return HunkLocation(item.patch_name, item.change_area, item.hunk_index, self.row)


class Search:
    """Manage the search prompt and navigation in the tree and previews."""

    RESULT_LIMIT = 100
    DIFF_DEBOUNCE_SECONDS = 0.15

    def __init__(self, app: StgLayersApp) -> None:
        self.app = app
        self._origin: SearchOrigin | None = None
        self._results: tuple[TreeMatch | DiffMatch, ...] = ()
        self._current_index: int | None = None
        self._truncated = False
        self._timer: Timer | None = None
        self._pending_query: str | None = None
        self._pending_jump: DiffMatch | None = None

    @property
    def active(self) -> bool:
        return self._origin is not None

    def build_prompt(self) -> Horizontal:
        prompt = Horizontal(
            Static("/", id="search-label", markup=False),
            Input(placeholder="Search", id="search-input"),
            Static("0 / 0", id="search-count", markup=False),
            id="search-bar",
        )
        prompt.display = False
        return prompt

    def start(self) -> None:
        focused = self.app.focused
        if self.active or not isinstance(focused, (LayerTree, DiffTextArea)):
            return
        tree = self.app.query_one("#patch-tree", LayerTree)
        preview = self.app.query_one("#file-view", FilePreview)
        if not preview.display:
            preview = self.app.query_one("#diff-view", DiffPreview)
        search_node, search_row = self._starting_position(focused, tree, preview)
        self._origin = SearchOrigin(
            focused,
            tree.cursor_node,
            tree.scroll_offset,
            self.app._shown_item,
            preview,
            preview.selection,
            preview.scroll_offset,
            search_node,
            search_row,
            {node: index for index, node in enumerate(iter_nodes(tree.root))},
        )
        self.app.query_one("#status", Static).display = False
        self.app.query_one("#search-bar", Horizontal).display = True
        self._update_count()
        self.focus()

    def focus(self) -> None:
        self.app.screen.set_focus(self.app.query_one("#search-input", Input))

    @staticmethod
    def _starting_position(
        focused: LayerTree | DiffTextArea, tree: LayerTree, preview: DiffTextArea
    ) -> tuple[TreeNode[TreeItem] | None, int]:
        node = tree.cursor_node
        if isinstance(focused, LayerTree) or node is None or node.data is None:
            return node, -1
        item = node.data
        row = preview.cursor_location[0]
        if isinstance(preview, FilePreview):
            location = preview.hunk_at_cursor(item)
            if location is not None:
                hunk = next(
                    (
                        child
                        for child in iter_nodes(tree.root)
                        if child.data is not None
                        and child.data.file_path == item.file_path
                        and location.matches(child.data)
                    ),
                    None,
                )
                if hunk is not None:
                    return hunk, location.row
            return node, -1
        if item.is_hunk:
            return node, row
        return Search._patch_preview_position(node, max(0, row - preview.diff_start))

    @staticmethod
    def _patch_preview_position(
        node: TreeNode[TreeItem], row: int
    ) -> tuple[TreeNode[TreeItem], int]:
        item = node.data
        assert item is not None
        text = item.diff_text
        cursor_offset = sum(len(line) for line in text.splitlines(keepends=True)[:row])
        best_node, best_offset = node, -1
        files = (node,) if item.is_file else iter_nodes(node)
        for file in files:
            if file.data is None or not file.data.is_file:
                continue
            offset = text.find(file.data.diff_text.rstrip("\n"))
            if offset < 0:
                continue
            for hunk in file.children:
                assert hunk.data is not None
                hunk_text = hunk.data.diff_text.rstrip("\n")
                offset = text.find(hunk_text, offset)
                if offset < 0 or offset > cursor_offset:
                    break
                if offset > best_offset:
                    best_node, best_offset = hunk, offset
                offset += len(hunk_text)
        return (
            (best_node, text.count("\n", best_offset, cursor_offset))
            if best_offset >= 0
            else (node, -1)
        )

    def _find_matches(self, query: str, *, from_tree: bool) -> tuple[TreeMatch | DiffMatch, ...]:
        tree = self.app.query_one("#patch-tree", LayerTree)
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        origin = self._origin
        applied = (
            self.app._applied_patch_names()
            if origin is not None and isinstance(origin.focused, FilePreview)
            else None
        )
        matches = (
            self._tree_matches(tree, pattern, search_paths="/" in query)
            if from_tree
            else self._diff_matches(tree, pattern, applied=applied)
        )
        return tuple(islice(matches, self.RESULT_LIMIT + 1))

    @staticmethod
    def _tree_matches(
        tree: LayerTree, pattern: re.Pattern[str], *, search_paths: bool
    ) -> Iterator[TreeMatch]:
        for node in iter_nodes(tree.root):
            item = node.data
            if item is None or item.name_span is None or item.commit_id is not None:
                continue
            start, end = item.name_span
            label = str(node.label)
            spans = tuple(match.span() for match in pattern.finditer(label, start, end))
            if not spans and search_paths and item.is_file:
                path = item.require_file_path()
                matches = tuple(pattern.finditer(path))
                if matches:
                    name = label[start:end]
                    offset = len(path) - len(name)
                    if path.endswith(name):
                        spans = tuple(
                            (start + max(0, match.start() - offset), start + match.end() - offset)
                            for match in matches
                            if match.end() > offset
                        )
                    if not spans:
                        spans = ((start, end),)
            if spans:
                yield TreeMatch(node, spans)

    @staticmethod
    def _diff_matches(
        tree: LayerTree, pattern: re.Pattern[str], *, applied: set[str] | None
    ) -> Iterator[DiffMatch]:
        for node in iter_nodes(tree.root):
            item = node.data
            if item is None or not item.is_hunk or item.commit_id is not None:
                continue
            if (
                applied is not None
                and item.patch_name is not None
                and item.patch_name not in applied
            ):
                continue
            for row, line in enumerate(item.diff_text.splitlines()):
                if line.startswith((" ", "+", "-")):
                    spans = tuple(match.span() for match in pattern.finditer(line, 1))
                    if spans:
                        yield DiffMatch(node, row, spans)

    def update(self, query: str) -> None:
        origin = self._origin
        if origin is None:
            return
        if query and isinstance(origin.focused, DiffTextArea):
            self._clear_pending_query()
            self._pending_query = query
            self._timer = self.app.set_timer(self.DIFF_DEBOUNCE_SECONDS, self._flush_query)
            return
        self._clear_pending_query()
        self._apply_query(query)

    def _clear_pending_query(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._timer = None
        self._pending_query = None

    def _flush_query(self) -> None:
        if self._pending_query is not None:
            query = self._pending_query
            self._clear_pending_query()
            self._apply_query(query)

    def refresh(self, nodes: list[TreeNode[TreeItem]]) -> bool:
        """Rebind the cancel destination and current match to the new tree."""
        origin = self._origin
        if origin is None:
            return False
        self._clear_pending_query()
        node, _ = locate(nodes, origin.node.data if origin.node else None, origin.selection.end[0])
        if node is None and origin.node is not None and nodes:
            node = nodes[0]
        start, row = locate(
            nodes, origin.search_node.data if origin.search_node else None, origin.search_row
        )
        item = node.data if node else None
        selection = origin.selection
        if isinstance(origin.preview, DiffPreview) and origin.shown_item and item:
            selection = remap_selection(selection, origin.shown_item.diff_text, item.diff_text)
        self._origin = replace(
            origin,
            node=node,
            shown_item=item,
            selection=selection,
            search_node=start or node,
            search_row=row,
            tree_order={n: i for i, n in enumerate(nodes)},
        )
        current = self._results[self._current_index] if self._current_index is not None else None
        query = self.app.query_one("#search-input", Input).value
        self._apply_query(query, current=current, previous=origin)
        return self._current_index is not None

    def _resume_index(self, match: TreeMatch | DiffMatch, previous: SearchOrigin) -> int:
        origin = self._origin
        assert origin is not None
        row = match.row if isinstance(match, DiffMatch) else -1
        node, row = locate(list(origin.tree_order), match.node.data, row, forward=True)
        if node is not None:
            return self._starting_index(replace(origin, search_node=node, search_row=row - 1)) or 0

        # The whole item disappeared. Continue at the next surviving result in tree order.
        ranks = {n.data.selection_key: i for n, i in previous.tree_order.items() if n.data}
        old_rank = previous.tree_order[match.node]
        return next(
            (
                i
                for i, result in enumerate(self._results)
                if result.node.data and ranks.get(result.node.data.selection_key, -1) > old_rank
            ),
            0,
        )

    def _apply_query(
        self,
        query: str,
        *,
        current: TreeMatch | DiffMatch | None = None,
        previous: SearchOrigin | None = None,
    ) -> None:
        origin = self._origin
        assert origin is not None
        self._pending_jump = None
        results = (
            self._find_matches(query, from_tree=isinstance(origin.focused, LayerTree))
            if query
            else ()
        )
        self._truncated = len(results) > self.RESULT_LIMIT
        self._results = results[: self.RESULT_LIMIT]
        self._current_index = self._starting_index(origin)
        if self._results and current is not None and previous is not None:
            self._current_index = self._resume_index(current, previous)
        if previous is None:
            self._show_current_match()
        else:
            self.app.query_one(LayerTree).call_after_refresh(self._show_current_match)

    def _starting_index(self, origin: SearchOrigin) -> int | None:
        if not self._results:
            return None
        ranks = origin.tree_order
        start = ranks.get(origin.search_node, -1), origin.search_row
        return next(
            (
                index
                for index, match in enumerate(self._results)
                if (ranks.get(match.node, -1), match.row if isinstance(match, DiffMatch) else -1)
                > start
            ),
            0,
        )

    def move(self, step: int) -> None:
        self._flush_query()
        if self._current_index is not None:
            self._current_index = (self._current_index + step) % len(self._results)
            self._show_current_match()

    def _show_current_match(self) -> None:
        tree = self.app.query_one("#patch-tree", LayerTree)
        active = self._results[self._current_index] if self._current_index is not None else None
        tree.show_search_matches(
            {match.node: match.spans for match in self._results if isinstance(match, TreeMatch)},
            active.node if isinstance(active, TreeMatch) else None,
        )
        if isinstance(active, TreeMatch):
            tree.reveal_selection(active.node)
        elif isinstance(active, DiffMatch):
            self._show_diff_match(tree, active)
        elif self._origin is not None:
            self._origin.preview.show_search_matches({}, None)
        self._update_count()

    def _show_diff_match(self, tree: LayerTree, match: DiffMatch) -> None:
        origin = self._origin
        assert origin is not None
        preview = origin.preview
        if isinstance(preview, FilePreview) and not preview.display:
            self.app.query_one(DiffPreview).display = False
            preview.display = True
        target = match.node.parent if isinstance(preview, FilePreview) else match.node
        assert target is not None
        self._pending_jump = match
        tree.reveal_selection(target)
        tree.call_after_refresh(self._jump_to_diff_match, preview, target, match)

    def _jump_to_diff_match(
        self, preview: DiffTextArea, target: TreeNode[TreeItem], match: DiffMatch
    ) -> None:
        if self._pending_jump is not match:
            return
        self._pending_jump = None
        self.app._show_tree_item(target.data)
        if isinstance(preview, FilePreview):
            item = match.node.data
            assert item is not None
            preview.jump_to_hunk(item, match.row, for_search=True)
        else:
            preview.move_to_search_row(match.row)
        if self.active:
            self._highlight_diff_matches(preview, target, match)

    def _highlight_diff_matches(
        self, preview: DiffTextArea, target: TreeNode[TreeItem], active: DiffMatch
    ) -> None:
        if isinstance(preview, FilePreview):
            assert target.data is not None
            path = target.data.file_path
            matches = {
                match.location(): match.spans
                for match in self._results
                if isinstance(match, DiffMatch)
                and match.node.data is not None
                and match.node.data.file_path == path
            }
            rows = preview.display_rows_for_hunk_locations(set(matches))
            preview.show_search_matches(
                {row: matches[location] for location, row in rows.items()},
                rows.get(active.location()),
            )
        else:
            preview.show_search_matches(
                {
                    match.row: match.spans
                    for match in self._results
                    if isinstance(match, DiffMatch) and match.node is target
                },
                active.row,
            )

    def _update_count(self) -> None:
        index = self._current_index + 1 if self._current_index is not None else 0
        suffix = "+" if self._truncated else ""
        self.app.query_one("#search-count", Static).update(
            f"{index} / {len(self._results)}{suffix}"
        )

    def finish(self, *, cancel: bool = False) -> None:
        origin = self._origin
        if origin is None:
            return
        if cancel:
            self._clear_pending_query()
            self._pending_jump = None
        else:
            self._flush_query()
        self._origin = None
        self._results = ()
        self._current_index = None
        self._truncated = False
        origin.preview.show_search_matches({}, None)
        self.app.query_one("#patch-tree", LayerTree).show_search_matches({}, None)
        self.app.query_one("#search-input", Input).clear()
        self.app.query_one("#search-bar", Horizontal).display = False
        self.app.query_one("#status", Static).display = True
        if isinstance(origin.focused, LayerTree):
            origin.focused.focus()
        else:
            self.app.action_focus_preview()
        if cancel:
            self.app.call_after_refresh(self._restore_origin, origin)

    def _restore_origin(self, origin: SearchOrigin) -> None:
        app = self.app
        tree = app.query_one("#patch-tree", LayerTree)
        if origin.node is None:
            tree.move_cursor(None)
        else:
            tree.restore_selection(origin.node)
        if origin.shown_item is None:
            app._shown_item = None
            app.query_one("#selection-title", Static).update(app.EMPTY_PREVIEW_TITLE)
            origin.preview.load_text("")
        else:
            app._show_tree_item(origin.shown_item)
        if isinstance(origin.preview, FilePreview):
            app.query_one("#diff-view", DiffPreview).display = False
            origin.preview.display = True
            app._refresh_file_preview()
        else:
            app._close_file_preview()
        origin.focused.focus()
        origin.preview.selection = origin.selection
        tree.scroll_to(*origin.tree_scroll, animate=False, immediate=True)
        origin.preview.scroll_to(*origin.preview_scroll, animate=False, immediate=True)
