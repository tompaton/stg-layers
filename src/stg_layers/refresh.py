"""Locate a selection in a rebuilt repository tree."""

from textual.widgets._tree import TreeNode
from textual.widgets.text_area import Selection

from stg_layers.diff_preview import diff_line_numbers
from stg_layers.models import TreeItem
from stg_layers.tree_walker import find_selection_node

Node = TreeNode[TreeItem]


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


def _line_position(text: str, row: int) -> tuple[int, int]:
    numbers = diff_line_numbers(text)
    old, new = numbers.get(row, next(iter(numbers.values()), (None, None)))
    return (1, new) if new is not None else (0, old or 0)


def _nearest_hunk(file: Node, item: TreeItem, row: int, forward: bool) -> tuple[Node, int]:
    side, number = _line_position(item.diff_text, row)
    lines = item.diff_text.splitlines()
    selected = lines[row] if 0 < row < len(lines) else None
    best = None
    for child in file.children:
        assert child.data is not None
        text = child.data.diff_text
        content = text.splitlines()
        for index, pair in diff_line_numbers(text).items():
            position = pair[side]
            if position is not None:
                score = (
                    content[index] != selected,
                    forward and position < number,
                    abs(position - number),
                )
                if best is None or score < best[0]:
                    best = score, child, index
    if best is None:
        return file, -1
    (different, earlier, _), node, index = best
    if different and earlier:
        # The removed match was past the last remaining line on this side.
        index += 1
    return node, index if row > 0 else row


def locate(
    nodes: list[Node], item: TreeItem | None, row: int = -1, *, forward: bool = False
) -> tuple[Node | None, int]:
    node = find_selection_node(nodes, item)
    if item is None or item.file_path is None:
        return node, row
    if node is None and item.commit_id is None:
        node = next(
            (
                n
                for n in nodes
                if n.data
                and n.data.is_file
                and n.data.commit_id is None
                and n.data.file_path == item.file_path
            ),
            None,
        )
    if node is None or not item.is_hunk:
        return node, row
    file = node if node.data and node.data.is_file else node.parent
    assert file is not None
    if node.data and node.data.is_hunk and node.data.diff_text == item.diff_text:
        return node, row
    return _nearest_hunk(file, item, row, forward)
