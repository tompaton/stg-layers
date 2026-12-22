from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import groupby
from operator import itemgetter

from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.geometry import Offset
from textual.strip import Strip
from textual.widgets import Static

from stg_layers.diff_preview import DiffTextArea, diff_line_numbers
from stg_layers.models import ChangeArea, DiffHunk, FileChange, FileStatus, Patch, TreeItem
from stg_layers.operations import Shortcut
from stg_layers.tree_walker import walk_nodes


class _LineMap:
    """Translate existing lines across one change in either direction."""

    def __init__(self, file: FileChange, *, reverse: bool = False) -> None:
        self._lines: dict[int, int | None] = {}
        self._offsets: list[tuple[int, int]] = []
        self._has_both_versions = file.status not in (
            FileStatus.ADDED,
            FileStatus.DELETED,
            FileStatus.BINARY,
        )
        for hunk in file.hunks:
            for old, new in diff_line_numbers(hunk.diff_text).values():
                source, target = (new, old) if reverse else (old, new)
                if source is not None:
                    self._lines[source] = target
            # An empty range names the line before the change, rather than its first line.
            old_after = hunk.source_start + max(hunk.source_length, 1)
            new_after = hunk.target_start + max(hunk.target_length, 1)
            source_after, target_after = (
                (new_after, old_after) if reverse else (old_after, new_after)
            )
            self._offsets.append((source_after, target_after - source_after))
        self._offsets.sort(key=itemgetter(0))

    def translate(self, line: int | None) -> int | None:
        if line is None or not self._has_both_versions:
            return None
        if line in self._lines:
            return self._lines[line]
        index = bisect_right(self._offsets, line, key=itemgetter(0))
        offset = self._offsets[index - 1][1] if index else 0
        return line + offset


def _project_lines(
    layer: int,
    old: int | None,
    new: int | None,
    forwards: list[_LineMap],
    backwards: list[_LineMap],
) -> tuple[int | None, ...]:
    earlier = [old]
    for index in range(layer - 1, -1, -1):
        earlier.append(backwards[index].translate(earlier[-1]))
    later = [new]
    for index in range(layer + 1, len(forwards)):
        later.append(forwards[index].translate(later[-1]))
    return (*reversed(earlier), *later)


@dataclass(frozen=True)
class HunkLocation:
    patch_name: str | None
    change_area: ChangeArea | None
    hunk_index: int
    row: int = 0

    def matches(self, item: TreeItem) -> bool:
        return (self.patch_name, self.change_area, self.hunk_index) == (
            item.patch_name,
            item.change_area,
            item.hunk_index,
        )


@dataclass(frozen=True)
class _HunkRow:
    text: str
    numbers: tuple[int | None, ...]
    projected_numbers: tuple[int | None, ...]
    layer: int = 0
    origins: tuple[HunkLocation, ...] = ()
    removing_layer: int | None = None

    @property
    def anchor(self) -> tuple[str, tuple[int | None, ...]]:
        return self.text[1:], self.projected_numbers

    @property
    def is_context(self) -> bool:
        return self.text.startswith(" ")

    @property
    def edited_columns(self) -> tuple[int, ...]:
        if self.removing_layer is not None:
            return self.layer + 1, self.removing_layer + 1
        if self.numbers and self.text.startswith(("+", "-")):
            return (self.layer + 1,)
        return ()

    def aligned_with(self, other: _HunkRow) -> tuple[_HunkRow, ...]:
        if not (self.is_context or other.is_context):
            # A line introduced in one layer and removed in another anchors both edits.
            return (self, other) if self.text.startswith("+") else (other, self)

        source, context = (other, self) if self.is_context else (self, other)
        return (source.with_provenance(context),)

    def with_provenance(self, other: _HunkRow) -> _HunkRow:
        # Matching anchors ensure the two rows agree wherever both supply a number.
        numbers = tuple(
            left if left is not None else right
            for left, right in zip(self.numbers, other.numbers, strict=True)
        )
        return replace(self, numbers=numbers, origins=self.origins + other.origins)


@dataclass
class _HunkBlock:
    headings: list[tuple[int, str, str, HunkLocation]]
    rows: list[_HunkRow]
    start_line: int
    ranges: dict[int, tuple[int, int]] = field(init=False)

    def __post_init__(self) -> None:
        self.ranges = {}
        for row in self.rows:
            for column, number in enumerate(row.projected_numbers):
                if number is not None:
                    start, end = self.ranges.get(column, (number, number))
                    self.ranges[column] = min(start, number), max(end, number)

    def overlaps(self, other: _HunkBlock) -> bool:
        for column, (start, end) in self.ranges.items():
            if column in other.ranges:
                other_start, other_end = other.ranges[column]
                if start <= other_end and other_start <= end:
                    return True
        return False

    def header_rows(self) -> Iterator[tuple[str, tuple[int, ...], bool, HunkLocation]]:
        columns: list[int] = []
        for (column, label), hunks in groupby(
            sorted(self.headings, key=itemgetter(0)), key=itemgetter(0, 1)
        ):
            columns.append(column)
            active_columns = tuple(columns)
            first, *rest = hunks
            yield label, active_columns, True, first[3]
            for _, _, header, location in (first, *rest):
                yield header, active_columns, False, location

    def display_rows(self) -> Iterator[_HunkRow]:
        index = 0
        while index < len(self.rows):
            row = self.rows[index]
            index += 1
            if row.text.startswith("+") and index < len(self.rows):
                following = self.rows[index]
                if following.text.startswith("-") and row.anchor == following.anchor:
                    row = replace(
                        row.with_provenance(following),
                        text="~" + row.text[1:],
                        removing_layer=following.layer,
                    )
                    index += 1
            yield row


def _anchor_groups(rows: list[_HunkRow]) -> list[tuple[_HunkRow, ...]] | None:
    groups = [tuple(group) for _, group in groupby(rows, key=lambda row: row.anchor)]
    for group in groups:
        if len(group) > 1 and tuple(row.text[0] for row in group) != ("+", "-"):
            return None
    if len({group[0].anchor for group in groups}) != len(groups):
        return None
    return groups


def _can_align(first: tuple[_HunkRow, ...], second: tuple[_HunkRow, ...]) -> bool:
    left, right = first[0], second[0]
    if len(first) > 1 or len(second) > 1:
        return left.is_context or right.is_context
    return left.is_context or right.is_context or left.text[0] != right.text[0]


def _compare_rows(first: _HunkRow, second: _HunkRow) -> int:
    orders = {
        (left > right) - (left < right)
        for left, right in zip(first.projected_numbers, second.projected_numbers, strict=True)
        if left is not None and right is not None
    }
    if orders:
        return orders.pop() if len(orders) == 1 else 0
    if first.is_context or second.is_context:
        return 0
    # Edits on different versions can share a gap without sharing a line coordinate.
    return (first.layer > second.layer) - (first.layer < second.layer)


def _align_gap(first: list[_HunkRow], second: list[_HunkRow]) -> list[_HunkRow] | None:
    aligned = []
    left = right = 0
    while left < len(first) and right < len(second):
        order = _compare_rows(first[left], second[right])
        if order < 0:
            aligned.append(first[left])
            left += 1
        elif order > 0:
            aligned.append(second[right])
            right += 1
        else:
            return None
    aligned.extend(first[left:])
    aligned.extend(second[right:])
    return aligned


def _align_rows(first: list[_HunkRow], second: list[_HunkRow]) -> list[_HunkRow] | None:
    """Merge hunks when matching rows give an unambiguous ordering."""
    if any(not row.numbers for row in (*first, *second)):
        return None
    first_groups = _anchor_groups(first)
    second_groups = _anchor_groups(second)
    if first_groups is None or second_groups is None:
        return None
    first_indices = {group[0].anchor: index for index, group in enumerate(first_groups)}
    anchors = [
        (first_index, second_index)
        for second_index, group in enumerate(second_groups)
        if (first_index := first_indices.get(group[0].anchor)) is not None
        and _can_align(first_groups[first_index], group)
    ]
    if not anchors:
        return None

    aligned = []
    first_start = second_start = 0
    for first_index, second_index in (*anchors, (len(first_groups), len(second_groups))):
        if first_index < first_start:
            return None
        gap = _align_gap(
            [row for group in first_groups[first_start:first_index] for row in group],
            [row for group in second_groups[second_start:second_index] for row in group],
        )
        if gap is None:
            return None
        aligned.extend(gap)
        if first_index < len(first_groups):
            left, *left_tail = first_groups[first_index]
            right, *right_tail = second_groups[second_index]
            aligned.extend(left.aligned_with(right))
            aligned.extend(left_tail)
            aligned.extend(right_tail)
        first_start, second_start = first_index + 1, second_index + 1
    return aligned


def _insert_hunk_block(blocks: list[_HunkBlock], incoming: _HunkBlock) -> list[_HunkBlock]:
    separate = blocks.copy()
    index = 0
    while index < len(separate):
        block = separate[index]
        rows = _align_rows(block.rows, incoming.rows) if block.overlaps(incoming) else None
        if rows is None:
            index += 1
            continue
        incoming = _HunkBlock(
            block.headings + incoming.headings,
            rows,
            min(block.start_line, incoming.start_line),
        )
        del separate[index]
        # The combined block may now overlap or align with one we already tried.
        index = 0
    separate.append(incoming)
    return separate


def _align_hunks(
    hunks: list[tuple[int, str, DiffHunk, HunkLocation]],
    forwards: list[_LineMap],
    backwards: list[_LineMap],
) -> list[_HunkBlock]:
    blocks: list[_HunkBlock] = []
    # Align in layer order so intermediate changes can connect older and newer hunks.
    for layer, label, hunk, location in hunks:
        header, *body = hunk.diff_text.splitlines()
        hunk_numbers = diff_line_numbers(hunk.diff_text)
        rows = []
        for row, line in enumerate(body, 1):
            origins = (replace(location, row=row),)
            if row not in hunk_numbers:
                rows.append(_HunkRow(line, (), (), layer, origins))
                continue
            old, new = hunk_numbers[row]
            projected = _project_lines(layer, old, new, forwards, backwards)
            numbers = (None,) * layer + (old, new) + (None,) * (len(forwards) - layer - 1)
            rows.append(_HunkRow(line, numbers, projected, layer, origins))
        heading = layer + 1, label, header, location
        blocks = _insert_hunk_block(blocks, _HunkBlock([heading], rows, hunk.target_start))
    return sorted(blocks, key=lambda block: block.start_line)


class FilePreview(DiffTextArea):
    """Read-only changes to one path across patches and local changes."""

    BINDINGS = [
        Shortcut.TOGGLE_FILE_VIEW.binding("f", "Patch view", priority=True, show=True),
        Binding("n", "move_file_layer(True)", "Newer layer", priority=True, show=True),
        Binding("p", "move_file_layer(False)", "Older layer", priority=True, show=True),
    ]
    _header_guides: dict[int, tuple[tuple[int, ...], bool]] | None = None
    _edited_rows: dict[int, tuple[int, ...]] | None = None
    _selected_column: int | None = None
    _origins: dict[int, tuple[HunkLocation, ...]] | None = None
    _block_starts: tuple[int, ...] = ()

    def __init__(
        self,
        *,
        id: str | None = None,
        soft_wrap: bool = False,
        show_line_numbers: bool = True,
        sticky_header: Static | None = None,
    ) -> None:
        self._sticky_header = sticky_header
        self._shown_sticky_labels: list[tuple[str, str]] = []
        super().__init__(id=id, soft_wrap=soft_wrap, show_line_numbers=show_line_numbers)

    def show_item(self, item: TreeItem, *, same_selection: bool, refreshing: bool) -> None:
        # Keep the hidden diff ready when returning from File view.
        self.app.diff_view.show_item(item, same_selection=same_selection, refreshing=refreshing)
        if item.is_file or same_selection or (refreshing and item.file_path):
            self.refresh_item()
        else:
            self.close()

    def can_show(self, item: TreeItem | None) -> bool:
        return (
            item is not None
            and item.commit_id is None
            and item.file_path is not None
            and self.app._loaded_data is not None
        )

    def open_view(self) -> None:
        self.app.diff_view.display = False
        self.display = True
        self.refresh_item()

    def refresh_item(self) -> None:
        if not self.display:
            return
        item = self.app._shown_item
        if not self.can_show(item):
            self.close()
            return
        assert item is not None and self.app._loaded_data is not None
        path = item.require_file_path()
        self.show_file(
            path,
            *self.app._loaded_data,
            selected_patch=item.patch_name,
            selected_area=item.change_area,
        )
        self.app._show_selection_title(f"File: {path}")

    def source_row(self, item: TreeItem | None) -> int:
        if item and item.is_hunk:
            location = self.hunk_at_cursor(item)
            if location and location.matches(item):
                return location.row
        return self.app.diff_view.cursor_location[0]

    def close(self) -> None:
        if not self.display:
            return
        restore_focus = self.has_focus
        self.display = False
        self.update_sticky_header()
        preview = self.app.diff_view
        preview.display = True
        if self.app._shown_item is not None:
            self.app._show_selection_title(self.app._shown_item.title)
        if restore_focus:
            preview.focus()

    def toggle_view(self) -> None:
        item = self.app._shown_item
        location = self.hunk_at_cursor(item) if self.has_focus and item else None
        self.close()
        if location is None or item is None:
            return
        tree = self.app.patch_tree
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
        self.app._show_tree_item(target.data)
        tree.reveal_selection(target)
        preview = self.app.diff_view
        preview.call_after_refresh(preview.move_cursor, (location.row, 0))

    def action_move_file_layer(self, newer: bool) -> None:
        if not self.display:
            return
        tree = self.app.patch_tree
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
            if newer == self.app.newest_first
            else iter(file_nodes[index + 1 :])
        )
        applied = self.app._applied_patch_names()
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

    def load_text(self, text: str) -> None:
        self._header_guides = None
        self._edited_rows = None
        self._selected_column = None
        self._origins = None
        self._block_starts = ()
        super().load_text(text)
        self.update_sticky_header()

    def show_file(
        self,
        path: str,
        patches: tuple[Patch, ...],
        staged: tuple[FileChange, ...],
        unstaged: tuple[FileChange, ...],
        *,
        selected_patch: str | None = None,
        selected_area: ChangeArea | None = None,
    ) -> None:
        layers: list[tuple[str, str | None, ChangeArea | None, tuple[FileChange, ...]]] = [
            *(
                (f"Patch: {patch.name}", patch.name, None, patch.files)
                for patch in patches
                if patch.is_applied
            ),
            ("Staged changes", None, "staged", staged),
            ("Unstaged changes", None, "unstaged", unstaged),
        ]
        changes = [
            (label, patch, area, file)
            for label, patch, area, files in layers
            for file in files
            if file.path == path
        ]
        selected_label = f"Patch: {selected_patch}" if selected_patch is not None else None
        if selected_area is not None:
            selected_label = f"{selected_area.capitalize()} changes"
        selected_column = next(
            (
                column
                for column, (label, _, _, _) in enumerate(changes, 1)
                if label == selected_label
            ),
            None,
        )
        forwards = [_LineMap(file) for _, _, _, file in changes]
        backwards = [_LineMap(file, reverse=True) for _, _, _, file in changes]
        hunks: list[tuple[int, str, DiffHunk, HunkLocation]] = []
        metadata_sections = []
        for layer, (label, patch, area, file) in enumerate(changes):
            if file.hunks:
                hunks.extend(
                    (layer, label, hunk, HunkLocation(patch, area, hunk.index))
                    for hunk in file.hunks
                )
            else:
                metadata_sections.append(
                    (
                        layer,
                        f"{label}\n" + (file.diff_text.rstrip("\n") or "No text diff available."),
                    )
                )

        self._show_blocks(
            _align_hunks(hunks, forwards, backwards),
            metadata_sections,
            columns=len(changes) + 1,
            selected_column=selected_column,
        )

    def _show_blocks(
        self,
        blocks: list[_HunkBlock],
        metadata_sections: list[tuple[int, str]],
        *,
        columns: int,
        selected_column: int | None,
    ) -> None:
        selection_changed = selected_column != self._selected_column
        self._selected_column = selected_column
        lines: list[str] = []
        numbers: dict[int, tuple[int | None, ...]] = {}
        header_guides: dict[int, tuple[tuple[int, ...], bool]] = {}
        edited_rows: dict[int, tuple[int, ...]] = {}
        origins: dict[int, tuple[HunkLocation, ...]] = {}
        block_starts: list[int] = []
        for block in blocks:
            block_starts.append(len(lines))
            for label, active_columns, is_heading, location in block.header_rows():
                header_guides[len(lines)] = (active_columns, is_heading)
                origins[len(lines)] = (location,)
                lines.append(label)
            for row in block.display_rows():
                if edit_columns := row.edited_columns:
                    edited_rows[len(lines)] = edit_columns
                origins[len(lines)] = row.origins
                if row.numbers:
                    numbers[len(lines)] = row.numbers
                lines.append(row.text)
            lines.append("")

        for layer, section in metadata_sections:
            block_starts.append(len(lines))
            header_guides[len(lines)] = ((layer + 1,), True)
            header_guides[len(lines) + 1] = ((layer + 1,), False)
            lines.extend(section.splitlines())
            lines.append("")
        text = "\n".join(lines[:-1]) or "No changes to this file."
        self._block_starts = tuple(block_starts)
        if (
            text != self.text
            or numbers != self._diff_numbers
            or columns != self._number_columns
            or header_guides != self._header_guides
            or edited_rows != self._edited_rows
            or origins != self._origins
        ):
            self._header_guides = header_guides
            self._edited_rows = edited_rows
            self._origins = origins
            self._load_numbered_text(text, numbers, columns=columns)
        elif selection_changed:
            self._line_cache.clear()
            self.refresh()
        self.update_sticky_header()

    def _watch_scroll_y(self) -> None:
        super()._watch_scroll_y()
        self.update_sticky_header()

    def _watch_show_line_numbers(self) -> None:
        super()._watch_show_line_numbers()
        self.update_sticky_header()

    def update_sticky_header(self) -> None:
        header = self._sticky_header
        if header is None or not header.is_mounted:
            return
        labels = self._sticky_labels() if self.display else []
        if labels == self._shown_sticky_labels:
            return
        self._shown_sticky_labels = labels
        if labels:
            header.update(
                Text("\n", no_wrap=True, overflow="crop").join(
                    Text.assemble((prefix, "dim"), (label, "bold cyan")) for prefix, label in labels
                )
            )
        header.display = bool(labels)

    def _sticky_labels(self) -> list[tuple[str, str]]:
        guides = self._header_guides
        if not guides or not self._block_starts:
            return []
        top, _ = self.wrapped_document.offset_to_location(Offset(0, self.scroll_offset.y))
        block_index = bisect_right(self._block_starts, top) - 1
        if block_index < 0:
            return []
        labels = []
        row = self._block_starts[block_index]
        while row < top and row in guides:
            if guides[row][1]:
                gutter = self._gutter_text(row, continuation=False)
                prefix = gutter.rjust(self.gutter_width) if self.show_line_numbers else ""
                labels.append((prefix, self.document.get_line(row)))
            row += 1
        return labels

    def hunk_at_cursor(self, selected: TreeItem) -> HunkLocation | None:
        row = self.cursor_location[0]
        origins = self._origins.get(row, ()) if self._origins is not None else ()
        if not origins:
            return None
        if self.document.get_line(row).startswith(("+", "-")):
            return origins[0]
        return next(
            (
                origin
                for origin in origins
                if (origin.patch_name, origin.change_area)
                == (selected.patch_name, selected.change_area)
            ),
            origins[0],
        )

    def jump_to_hunk(self, item: TreeItem, source_row: int, *, for_search: bool = False) -> None:
        if self._origins is None:
            return
        row = next(
            (
                row
                for row, origins in self._origins.items()
                if (source_row != 0 or self.document.get_line(row).startswith("@@"))
                and any(origin.matches(item) and origin.row == source_row for origin in origins)
            ),
            None,
        )
        if row is not None:
            if for_search:
                self.move_to_search_row(row)
            else:
                self.move_cursor((row, 0))
                offset = self.wrapped_document.location_to_offset((row, 0))
                self.scroll_to(y=offset.y, animate=False, immediate=True)

    def display_rows_for_hunk_locations(
        self, locations: set[HunkLocation]
    ) -> dict[HunkLocation, int]:
        return {
            origin: row
            for row, origins in (self._origins or {}).items()
            for origin in origins
            if origin in locations
        }

    def _render_gutter(self, row: int, *, continuation: bool, style: Style | None) -> Strip:
        gutter = super()._render_gutter(row, continuation=continuation, style=style)
        if self._selected_column is None:
            return gutter
        stride = self._number_width + 1
        offset = self.gutter_width - (self._number_columns * stride + 1)
        start = offset + self._selected_column * stride
        end = start + self._number_width
        return Strip.join(
            [
                gutter.crop(0, start),
                gutter.crop(start, end).apply_style(Style(bold=True)),
                gutter.crop(end),
            ]
        )

    def _gutter_text(self, row: int, *, continuation: bool) -> str:
        guide = self._header_guides.get(row) if self._header_guides is not None else None
        if guide is None:
            return super()._gutter_text(row, continuation=continuation)
        columns, is_heading = guide
        stride = self._number_width + 1
        width = self._number_columns * stride + 1
        gutter = [" "] * width
        for column in columns:
            gutter[(column + 1) * stride - 2] = "│"
        if is_heading and not continuation:
            anchor = (columns[-1] + 1) * stride - 2
            gutter[anchor:-1] = "╭" + "─" * (width - anchor - 2)
        return "".join(gutter)

    def _get_diff_line(self, line_index: int) -> Text:
        line = super()._get_diff_line(line_index)
        if line.plain.startswith("Patch: ") or line.plain in (
            "Staged changes",
            "Unstaged changes",
        ):
            line.stylize("bold cyan")
        if (
            self._selected_column is not None
            and self._edited_rows is not None
            and self._selected_column in self._edited_rows.get(line_index, ())
        ):
            line.stylize("bold")
        return line
