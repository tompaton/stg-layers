import re
from collections.abc import Mapping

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
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.tree_view import ACTIVE_SEARCH_MATCH_STYLE, SEARCH_MATCH_STYLE, LayerTree
from stg_layers.tree_walker import walk_nodes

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


class DiffTextArea(TextArea):
    BINDINGS = [
        Binding("f", "toggle_file_view", "File view", priority=True),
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

    async def action_toggle_file_view(self) -> None:
        await self.app.run_action("toggle_file_view")


class DiffPreview(DiffTextArea):
    BINDINGS = [
        Binding("m", "choose_move_target", "Move to…", priority=True),
        Binding("n", "next_hunk", "Next hunk", priority=True),
        Binding("p", "previous_hunk", "Previous hunk", priority=True),
        Binding("enter", "apply_change", "Stage/unstage", priority=True),
        Binding("s", "stage_selected_lines", "Stage lines", priority=True),
        Binding("delete", "discard_preview_lines", "Discard lines", priority=True),
        Binding("d", "remove_selected_lines", "Unstage/discard lines", priority=True),
    ]

    def action_next_hunk(self) -> None:
        self._navigate_hunk(forward=True)

    def action_previous_hunk(self) -> None:
        self._navigate_hunk(forward=False)

    async def action_choose_move_target(self) -> None:
        await self.app.run_action("choose_move_target(True)")

    async def action_apply_change(self) -> None:
        await self.app.run_action("apply_preview_change")

    async def action_stage_selected_lines(self) -> None:
        await self.app.run_action("stage_selected_lines")

    async def action_remove_selected_lines(self) -> None:
        await self.app.run_action("remove_selected_lines")

    async def action_discard_preview_lines(self) -> None:
        await self.app.run_action("discard_preview_lines")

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
        offset = 0
        for path, diff in candidates:
            hunk_lines = diff.splitlines()
            start = lines.index(hunk_lines[0], offset)
            offset = start + len(hunk_lines)
            if start <= first <= last < offset:
                selected = hunk_lines[first - start : last - start + 1]
                if not any(line.startswith(("+", "-")) for line in selected):
                    raise RepositoryError("Select added or removed lines within one diff hunk.")
                return HunkLineSelection(path, diff, first - start, last - start)
        raise RepositoryError("Select lines within a single diff hunk.")

    def _navigate_hunk(self, *, forward: bool) -> None:
        tree = self.app.query_one("#patch-tree", LayerTree)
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
