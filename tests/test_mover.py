import asyncio
from unittest.mock import Mock

import pytest

from stg_layers.change_moves import MoveTarget
from stg_layers.models import Patch, PatchStatus, TreeItem
from stg_layers.mover import (
    MoveController,
    MoveNotPerformed,
    MoveRepository,
    MoveResult,
    MoveSource,
)
from stg_layers.partial_diff import HunkLineSelection
from stg_layers.repository import PatchChangeMoveResult, PatchMoveResult


def test_patch_lookups_use_the_supplied_snapshot() -> None:
    repository = Mock(spec=MoveRepository)
    earlier = Patch("earlier", PatchStatus.APPLIED, "", ())
    current = Patch("current", PatchStatus.CURRENT, "", ())
    queued = Patch("queued", PatchStatus.UNAPPLIED, "", ())
    mover = MoveController(repository, (earlier, current, queued))
    assert mover.get_patch("earlier") is earlier
    assert mover.get_patch("queued") is queued
    assert mover.get_patch("missing") is None
    assert mover.get_patch(None) is None
    assert mover.current_patch is current

    empty = MoveController(repository, ())
    assert empty.get_patch("current") is None
    assert empty.current_patch is None


@pytest.mark.parametrize("advance", [False, True])
def test_stage_follows_destination_or_advances_in_source(advance: bool) -> None:
    repository = Mock(spec=MoveRepository)
    moves = MoveController(repository, ())
    file = TreeItem("a.py", "", change_area="unstaged", file_path="a.py")
    sibling = TreeItem("b.py", "", change_area="unstaged", file_path="b.py")
    source = MoveSource(file, ("a.py",), next_item=sibling if advance else None)

    result = asyncio.run(moves.move(source, toward_newer=False))

    repository.git.stage_files.assert_called_once_with(("a.py",))
    if advance:
        assert result == MoveResult(sibling, "Staged a.py.")
    else:
        assert result == MoveResult(file.as_selection(change_area="staged"), "Staged a.py.", "a.py")


def test_move_across_patch_boundary_reports_status_without_a_destination() -> None:
    repository = Mock(spec=MoveRepository)
    repository.move_patch_one_step.return_value = PatchMoveResult.APPLICATION_BOUNDARY
    patch = Patch("top", PatchStatus.CURRENT, "", ())
    moves = MoveController(repository, (patch,))
    source = MoveSource(TreeItem.for_patch_selection("top"), ())

    with pytest.raises(MoveNotPerformed, match="applied/unapplied boundary"):
        asyncio.run(moves.move(source, toward_newer=True))
    repository.move_patch_one_step.assert_called_once_with("top", toward_newer=True)


def test_patch_file_move_uses_destination_returned_by_repository() -> None:
    repository = Mock(spec=MoveRepository)
    repository.move_patch_changes.return_value = (PatchChangeMoveResult.MOVED, "older")
    patch = Patch("top", PatchStatus.CURRENT, "", ())
    moves = MoveController(repository, (patch,))
    item = TreeItem("top / a.py", "", file_path="a.py", patch_name="top")
    result = asyncio.run(moves.move(MoveSource(item, ("a.py",)), toward_newer=False))
    repository.move_patch_changes.assert_called_once_with("top", ("a.py",), toward_newer=False)
    assert result == MoveResult(
        item.as_selection(patch_name="older"), "Moved top / a.py to patch older.", "a.py"
    )


def test_moving_past_unstaged_never_discards_lines() -> None:
    repository = Mock(spec=MoveRepository)
    moves = MoveController(repository, ())
    item = TreeItem("a.py", "", file_path="a.py", change_area="unstaged")
    lines = HunkLineSelection("a.py", "@@ -1 +1 @@\n-old\n+new", 1, 2)
    assert moves.line_transfer_directions(item) == (True, False)
    with pytest.raises(MoveNotPerformed):
        asyncio.run(moves.move(MoveSource(item, ("a.py",), lines), toward_newer=True))
    assert repository.mock_calls == []

    result = asyncio.run(moves.discard_lines(item, lines))
    repository.discard_selected_lines.assert_called_once_with(lines, staged=False, patch_name=None)
    assert result == MoveResult(item.as_selection(), "Discarded selected lines in a.py.", "a.py")


def test_target_move_selects_destination_patch() -> None:
    repository = Mock(spec=MoveRepository)
    moves = MoveController(repository, ())
    item = TreeItem("a.py", "", file_path="a.py", change_area="staged")
    selection = moves.target_selection(MoveSource(item, ("a.py",)))
    target = MoveTarget(patch_name="destination")
    result = asyncio.run(moves.move_to_target(selection, target))
    repository.move_to_target.assert_called_once_with(selection, target, message=None)
    assert result == MoveResult(
        TreeItem.for_patch_selection("destination"), "Moved a.py to patch destination."
    )


def test_patch_line_move_keeps_the_source_patch_selected() -> None:
    repository = Mock(spec=MoveRepository)
    repository.move_patch_lines.return_value = (PatchChangeMoveResult.MOVED, "first")
    patches = (
        Patch("first", PatchStatus.APPLIED, "", ()),
        Patch("second", PatchStatus.CURRENT, "", ()),
    )
    moves = MoveController(repository, patches)
    item = TreeItem.for_patch_selection("second")
    lines = HunkLineSelection("a.py", "@@ -1 +1 @@\n-old\n+new", 1, 2)
    result = asyncio.run(moves.move(MoveSource(item, ("a.py",), lines), toward_newer=False))
    repository.move_patch_lines.assert_called_once_with("second", lines, toward_newer=False)
    assert result == MoveResult(item, "Moved selected lines in patch second to patch first.")


@pytest.mark.parametrize("toward_newer", [True, False])
def test_reorder_summary_names_the_patch_and_direction(toward_newer: bool) -> None:
    repository = Mock(spec=MoveRepository)
    repository.move_patch_one_step.return_value = PatchMoveResult.MOVED
    item = TreeItem.for_patch_selection("fix")
    result = asyncio.run(
        MoveController(repository, ()).move(MoveSource(item, ()), toward_newer=toward_newer)
    )
    direction = "newer" if toward_newer else "older"
    assert result == MoveResult(item, f"Moved patch fix one position toward {direction} patches.")


@pytest.mark.parametrize("newest_first", [True, False])
def test_move_targets_exclude_hidden_patches_and_source(newest_first: bool) -> None:
    patches = (
        Patch("first", PatchStatus.APPLIED, "", ()),
        Patch("second", PatchStatus.CURRENT, "", ()),
        Patch("third", PatchStatus.UNAPPLIED, "", ()),
        Patch("hidden", PatchStatus.HIDDEN, "", ()),
    )
    mover = MoveController(Mock(spec=MoveRepository), patches)
    unstaged = MoveTarget(change_area="unstaged")
    staged = MoveTarget(change_area="staged")
    first, second, third = (MoveTarget(patch_name=p.name) for p in patches[:3])
    ordered = (third, second, first) if newest_first else (first, second, third)
    for source in (unstaged, staged, second):
        targets = mover.move_targets(source, newest_first=newest_first)
        assert targets == tuple(t for t in (unstaged, staged, *ordered) if t != source)
