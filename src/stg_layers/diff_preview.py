import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.geometry import Offset
from textual.strip import Strip
from textual.widgets import TextArea
from textual.widgets.text_area import Selection

from stg_layers.errors import RepositoryError
from stg_layers.git import parse_diff
from stg_layers.models import TreeItem
from stg_layers.operations import Shortcut
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.tree_view import ACTIVE_SEARCH_MATCH_STYLE, SEARCH_MATCH_STYLE
from stg_layers.tree_walker import walk_nodes

if TYPE_CHECKING:
    from stg_layers.app import StgLayersApp

_DIFF_LINE_STYLES = (
    (("+",), Style(color="#98c379")),
    (("-",), Style(color="#e06c75")),
    (("~",), Style(color="#7f848e")),
    (("@@",), Style(color="#c678dd")),
    (("diff --", "Binary files ", "GIT binary patch"), Style(color="#61afef")),
)
_ACTIVE_SEARCH_STYLE = Style.parse(ACTIVE_SEARCH_MATCH_STYLE)


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_line_numbers(text: str) -> dict[int, tuple[int | None, int | None]]:
    numbers: dict[int, tuple[int | None, int | None]] = {}
    old = new = old_end = new_end = 0
    for row, line in enumerate(text.splitlines()):
        if header := _HUNK_HEADER.match(line):
            old_start, old_count, new_start, new_count = header.groups()
            old, new = int(old_start), int(new_start)
            old_end, new_end = old + int(old_count or 1), new + int(new_count or 1)
        elif line.startswith((" ", "-", "+")):
            has_old = old < old_end and not line.startswith("+")
            has_new = new < new_end and not line.startswith("-")
            if has_old or has_new:
                numbers[row] = (old if has_old else None, new if has_new else None)
                old += has_old
                new += has_new
    return numbers


def remap_selection(selection: Selection, before: str, after: str) -> Selection:
    """Follow moved lines, keeping the nearest occurrence for repeated text."""
    if before == after:
        return selection
    old, new = before.splitlines(), after.splitlines()

    def move(point: tuple[int, int]) -> tuple[int, int]:
        row, column = point
        if row < len(old) and old[row]:
            rows = (i for i, line in enumerate(new) if line == old[row])
            row = min(rows, key=lambda i: abs(i - row), default=row)
        return row, column

    return Selection(move(selection.start), move(selection.end))


class DiffTextArea(TextArea):
    if TYPE_CHECKING:

        @property
        def app(self) -> StgLayersApp: ...

    BINDINGS = [
        Shortcut.TOGGLE_FILE_VIEW.binding("f", "File view", priority=True, show=True),
        Binding("shift+up,shift+left", "extend_line_selection(False)", show=False, priority=True),
        Binding("shift+down,shift+right", "extend_line_selection(True)", show=False, priority=True),
    ]

    def __init__(
        self, *, id: str | None = None, soft_wrap: bool = False, show_line_numbers: bool = True
    ) -> None:
        self._diff_numbers: Mapping[int, tuple[int | None, ...]] = {}
        self._number_columns = 2
        self._number_width = 1
        self._search_spans: dict[int, tuple[tuple[int, int], ...]] = {}
        self._active_search_row: int | None = None
        self.diff_start = 0
        super().__init__(
            "",
            read_only=True,
            show_cursor=True,
            show_line_numbers=show_line_numbers,
            soft_wrap=soft_wrap,
            compact=True,
            id=id,
        )

    def restore_selection(
        self, selection: Selection, scroll: Offset, text: str, item: TreeItem, row: int
    ) -> None:
        restored = self._selection_after_refresh(selection, text, item, row)
        self.selection = restored
        self.scroll_to(
            scroll.x, scroll.y + restored.end[0] - selection.end[0], animate=False, immediate=True
        )

    def _selection_after_refresh(
        self, selection: Selection, text: str, item: TreeItem, row: int
    ) -> Selection:
        return remap_selection(selection, text, self.text)

    def load_text(self, text: str) -> None:
        self.load_diff(text)

    def load_diff(self, text: str, *, header: str = "") -> None:
        prefix = f"{header}\n\n" if header else ""
        self.diff_start = prefix.count("\n")
        numbers = {row + self.diff_start: pair for row, pair in diff_line_numbers(text).items()}
        self._load_numbered_text(prefix + text, numbers, columns=2)

    def _load_numbered_text(
        self, text: str, numbers: Mapping[int, tuple[int | None, ...]], *, columns: int
    ) -> None:
        self._diff_numbers = numbers
        self._number_columns = columns
        self._number_width = max(
            (len(str(number)) for row in numbers.values() for number in row if number is not None),
            default=1,
        )
        super().load_text(text)

    @property
    def gutter_width(self) -> int:
        if not self.show_line_numbers:
            return 0
        return max(self._number_columns * (self._number_width + 1) + 1, super().gutter_width)

    def _render_line(self, y: int) -> Strip:
        # Retain TextArea's wrapped text, selection, and gutter style.
        strip = super()._render_line(y)
        visual_row = y + self.scroll_offset.y
        if visual_row >= self.wrapped_document.height:
            return strip
        row, column = self.wrapped_document.offset_to_location(Offset(0, visual_row))
        if self.show_line_numbers:
            gutter = self._render_gutter(
                row, continuation=column != 0, style=next(iter(strip)).style
            )
            strip = Strip.join([gutter, strip.crop(self.gutter_width)])
        if row == self._active_search_row:
            # TextArea applies its cursor-line style after rendering the search spans.
            strip = Strip(
                [
                    Segment(segment.text, segment.style + _ACTIVE_SEARCH_STYLE)
                    if segment.style and segment.style.meta.get("active_search_match")
                    else segment
                    for segment in strip
                ],
                strip.cell_length,
            )
        return strip

    def _render_gutter(self, row: int, *, continuation: bool, style: Style | None) -> Strip:
        gutter = self._gutter_text(row, continuation=continuation).rjust(self.gutter_width)
        return Strip([Segment(gutter, style)])

    def _gutter_text(self, row: int, *, continuation: bool) -> str:
        numbers = () if continuation else self._diff_numbers.get(row, ())
        return (
            " ".join(
                f"{'' if number is None else number!s:>{self._number_width}}" for number in numbers
            )
            + "  "
        )

    def get_line(self, line_index: int) -> Text:
        line = self._get_diff_line(line_index)
        if spans := self._search_spans.get(line_index):
            highlight = (
                ACTIVE_SEARCH_MATCH_STYLE
                if line_index == self._active_search_row
                else SEARCH_MATCH_STYLE
            )
            for start, end in spans:
                line.stylize(highlight, start, end)
                if line_index == self._active_search_row:
                    line.stylize(Style(meta={"active_search_match": True}), start, end)
        return line

    def _get_diff_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        if line_index < self.diff_start:
            return line
        for prefixes, style in _DIFF_LINE_STYLES:
            if line.plain.startswith(prefixes):
                line.stylize(style)
                break
        return line

    def show_search_matches(
        self, spans: dict[int, tuple[tuple[int, int], ...]], active_row: int | None
    ) -> None:
        if spans == self._search_spans and active_row == self._active_search_row:
            return
        self._search_spans = spans
        self._active_search_row = active_row
        self._line_cache.clear()
        self.refresh()

    def move_to_search_row(self, row: int) -> None:
        visual_row = self.wrapped_document.location_to_offset((row, 0)).y
        visible_row = visual_row - self.scroll_offset.y
        height = self.scrollable_content_region.height
        in_middle_third = height // 3 <= visible_row < height - height // 3
        self.move_cursor((row, 0), center=not in_middle_third)

    def _validate_selection(self, selection: Selection) -> Selection:
        selection = super()._validate_selection(selection)
        first, last = sorted(selection)
        start = (first[0], 0)
        end = (last[0], len(self.document[last[0]]))
        return Selection(start, end) if selection.start <= selection.end else Selection(end, start)

    def action_extend_line_selection(self, forward: bool) -> None:
        anchor, cursor = self.selection
        row = max(0, min(self.document.line_count - 1, cursor[0] + (1 if forward else -1)))
        if row >= anchor[0]:
            self.selection = Selection((anchor[0], 0), (row, len(self.document[row])))
        else:
            self.selection = Selection((anchor[0], len(self.document[anchor[0]])), (row, 0))
        self.record_cursor_width()

    def action_cursor_up(self, select: bool = False) -> None:
        if select:
            self.action_extend_line_selection(False)
        else:
            self.move_cursor((max(0, self.cursor_location[0] - 1), 0))

    def action_cursor_down(self, select: bool = False) -> None:
        if select:
            self.action_extend_line_selection(True)
        else:
            self.move_cursor((min(self.document.line_count - 1, self.cursor_location[0] + 1), 0))


class DiffPreview(DiffTextArea):
    _line_validation: tuple[tuple[TreeItem, Selection, int], bool] | None = None

    BINDINGS = [
        Shortcut.MOVE_LINES_TO.binding("m", "Move to…", priority=True),
        Binding("n", "next_hunk", "Next hunk", priority=True, show=True),
        Binding("p", "previous_hunk", "Previous hunk", priority=True, show=True),
        Shortcut.STAGE_PREVIEW.binding("enter", "Stage/unstage", priority=True),
        Shortcut.MOVE_OLDER.binding("s", "Stage/Move lines", priority=True, show=True),
        Shortcut.MOVE_NEWER.binding("d", "Move/Unstage lines", priority=True, show=True),
        Shortcut.DISCARD_LINES.binding("delete", "Discard lines", priority=True),
    ]

    def show_item(self, item: TreeItem, *, same_selection: bool, refreshing: bool) -> None:
        if self.display:
            self.app._show_selection_title(item.title)
        scroll = self.scroll_offset
        selection = self.selection
        self._line_validation = None
        self.load_diff(item.diff_text or "No text diff available.", header=item.commit_header)
        # Automatic refresh restores the selection after remapping changed lines.
        if refreshing and same_selection and self.display:
            return
        if same_selection:
            self.selection = selection
            self.scroll_to(scroll.x, scroll.y, animate=False, immediate=True)
        else:
            self.scroll_home(animate=False, immediate=True)

    def source_row(self, item: TreeItem | None) -> int:
        return self.cursor_location[0]

    def _selection_after_refresh(
        self, selection: Selection, text: str, item: TreeItem, row: int
    ) -> Selection:
        if item.is_hunk and row >= 0 and selection.start[0] == selection.end[0]:
            return Selection.cursor((row, 0))
        return super()._selection_after_refresh(selection, text, item, row)

    def toggle_view(self) -> None:
        node = self.app.patch_tree.cursor_node
        item = node.data if node is not None else None
        file_view = self.app.file_view
        if item is None or not file_view.can_show(item):
            return
        self.app._show_tree_item(item)
        source_row = self.cursor_location[0] if self.has_focus else 1
        file_view.open_view()
        file_view.focus()
        if item.is_hunk:
            file_view.call_after_refresh(file_view.jump_to_hunk, item, source_row)

    def action_next_hunk(self) -> None:
        self._navigate_hunk(forward=True)

    def action_previous_hunk(self) -> None:
        self._navigate_hunk(forward=False)

    def has_selected_lines(self, item: TreeItem) -> bool:
        # Move and discard share the same validation, which can parse the entire diff.
        key = (item, self.selection, self.diff_start)
        if self._line_validation is not None and self._line_validation[0] == key:
            return self._line_validation[1]
        try:
            self.selected_lines(item)
        except RepositoryError:
            valid = False
        else:
            valid = True
        self._line_validation = (key, valid)
        return valid

    def selected_lines(self, item: TreeItem) -> HunkLineSelection:
        first, last = sorted(row - self.diff_start for row, _ in self.selection)
        candidates = (
            [(item.require_file_path(), item.diff_text)]
            if item.is_hunk
            else [
                (file.path, hunk.diff_text)
                for file in parse_diff("preview", item.diff_text)
                for hunk in file.hunks
            ]
        )
        lines = item.diff_text.splitlines()
        starts = (row for row, line in enumerate(lines) if line.startswith("@@ "))
        for start, (path, diff) in zip(starts, candidates, strict=False):
            hunk_lines = diff.splitlines()
            if start <= first <= last < start + len(hunk_lines):
                selected = hunk_lines[first - start : last - start + 1]
                if not any(line.startswith(("+", "-")) for line in selected):
                    raise RepositoryError("Select added or removed lines within one diff hunk.")
                return HunkLineSelection(path, diff, first - start, last - start)
        raise RepositoryError("Select lines within a single diff hunk.")

    def _navigate_hunk(self, *, forward: bool) -> None:
        tree = self.app.patch_tree
        nodes = walk_nodes(tree.root)
        current = tree.cursor_node
        index = nodes.index(current) if current in nodes else (-1 if forward else len(nodes))
        candidates = nodes[index + 1 :] if forward else reversed(nodes[:index])
        selected = next(
            (node for node in candidates if node.data is not None and node.data.is_hunk),
            None,
        )
        if selected is not None:
            tree.reveal_selection(selected)
