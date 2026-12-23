import asyncio
import inspect
from dataclasses import replace
from unittest.mock import Mock
from unittest.mock import patch as mock_patch

import pytest

from stg_layers.app import StgLayersApp
from stg_layers.command_menu import MenuCommand
from stg_layers.dialogs import RebaseDialog
from stg_layers.diff_preview import DiffPreview
from stg_layers.models import Commit, Patch, PatchStatus, TreeItem
from stg_layers.operations import Shortcut


def selection_menu(app: Mock, item: TreeItem) -> tuple[MenuCommand, ...]:
    app.selected_item = item
    app._open_command_menu.reset_mock()
    StgLayersApp.action_selection_menu(app)
    if not app._open_command_menu.called:
        return ()
    return app._open_command_menu.call_args.args[1]


def test_shortcuts_reference_concrete_operations() -> None:
    assert all(not inspect.isabstract(shortcut.value) for shortcut in Shortcut)


@pytest.mark.parametrize("parameters", [(), ("unknown",), (42,), ("STAGE", "extra")])
def test_invalid_operation_shortcuts_are_disabled(parameters: tuple[object, ...]) -> None:
    assert StgLayersApp.check_action(Mock(), "operation", parameters) is False


@pytest.mark.parametrize(
    ("status", "enabled"),
    [
        (PatchStatus.HIDDEN, "meHds"),
        (PatchStatus.UNAPPLIED, "mpehcds"),
        (PatchStatus.CURRENT, "mPehcxds"),
        (PatchStatus.APPLIED, "mPehcxds"),
    ],
)
def test_patch_menu_and_bindings_share_status_rules(status: PatchStatus, enabled: str) -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    patch = Patch("example", status, "", ())
    item = TreeItem.for_patch_selection(patch.name)
    app.file_view.display = False
    app.selected_item = item
    app.patches = (patch,)

    commands = selection_menu(app, item)
    assert "".join(command.key for command in commands) == "mpPehHcxds"
    assert "".join(command.key for command in commands if command.enabled) == enabled
    bindings = {"m": Shortcut.MOVE_TO, "e": Shortcut.EDIT_PATCH, "d": Shortcut.DELETE_PATCH}
    for command in commands:
        if command.key in bindings:
            assert bindings[command.key].operation(app).check_binding() == command.enabled


def test_preview_commands_share_line_validation_and_recheck_after_cursor_moves() -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    app.file_view.display = False
    preview = DiffPreview()
    app.focused = app.diff_view = preview
    app.patches = ()
    item = TreeItem(
        "Staged / a", "@@ -1 +1 @@\n-old\n+new", file_path="a", hunk_index=0, change_area="staged"
    )
    app._shown_item = item
    preview.load_diff(item.diff_text)
    with mock_patch.object(preview, "selected_lines", wraps=preview.selected_lines) as validate:
        commands = {command.key: command for command in selection_menu(app, item)}
        assert not any(commands[key].enabled for key in "ond")
        assert Shortcut.MOVE_NEWER.operation(app).check_binding()
        validate.assert_called_once_with(item)

        preview.move_cursor((1, 0))
        commands = {command.key: command for command in selection_menu(app, item)}
        assert commands["n"].enabled and commands["d"].enabled
        assert validate.call_count == 2
    older, newer = commands["o"], commands["n"]
    assert not older.enabled and newer.enabled
    for shortcut, command in ((Shortcut.MOVE_OLDER, older), (Shortcut.MOVE_NEWER, newer)):
        assert shortcut.operation(app).check_binding() == command.enabled


def test_line_validation_rechecks_changed_diff_at_same_cursor_position() -> None:
    preview = DiffPreview()
    item = TreeItem(
        "Staged / a", "@@ -1 +1 @@\n-old\n+new", file_path="a", hunk_index=0, change_area="staged"
    )
    preview.load_diff(item.diff_text)
    preview.move_cursor((1, 0))
    assert preview.has_selected_lines(item)
    refreshed = replace(item, diff_text="@@ -1,2 +1,2 @@\n context\n-old\n+new")
    preview.load_diff(refreshed.diff_text)
    preview.move_cursor((1, 0))
    assert not preview.has_selected_lines(refreshed)


def test_preview_menu_unstages_and_toggles_the_selected_item() -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    app.patches = ()
    app.focused = Mock(spec=DiffPreview)
    app.file_view.display = False
    item = TreeItem("Staged / a", "", file_path="a", change_area="staged")
    app.selected_item = app._shown_item = item
    commands = {c.key: c for c in selection_menu(app, item)}
    with mock_patch("stg_layers.operations.changes.move_change") as move:
        for key in ("a", "f"):
            execute = commands[key].execute
            asyncio.run(execute())
        move.assert_awaited_once_with(app, item, toward_newer=True, advance_selection=True)
    app.active_preview.toggle_view.assert_called_once_with()


def test_menu_executes_directly_and_rechecks_selection_and_status() -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    item = TreeItem.for_patch_selection("example")
    app.file_view.display = False
    app.selected_item = item
    app.patches = (Patch("example", PatchStatus.UNAPPLIED, "", ()),)
    app._ensure_repository_ready.return_value = True
    push = next(c for c in selection_menu(app, item) if c.key == "p")
    with mock_patch("stg_layers.operations.patches.run_patch_operation") as run:
        asyncio.run(push.execute())
        run.assert_awaited_once_with(app, "push", "example")
        app.run_action.assert_not_called()

        app.selected_item = TreeItem.for_patch_selection("other")
        asyncio.run(push.execute())
        app.selected_item = item
        app.patches = (Patch("example", PatchStatus.CURRENT, "", ()),)
        asyncio.run(push.execute())
        run.assert_awaited_once()


@pytest.mark.parametrize("refreshed", [None, Patch("example", PatchStatus.CURRENT, "", ())])
def test_push_rechecks_patch_after_waiting_for_refresh(refreshed: Patch | None) -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    app.file_view.display = False
    item = TreeItem.for_patch_selection("example")
    app.selected_item = item
    app.patches = (Patch("example", PatchStatus.UNAPPLIED, "", ()),)

    async def finish_refresh() -> bool:
        app.patches = (refreshed,) if refreshed else ()
        return True

    app._ensure_repository_ready.side_effect = finish_refresh
    push = next(c for c in selection_menu(app, item) if c.key == "p")
    assert push.enabled
    asyncio.run(push.execute())
    app._ensure_repository_ready.assert_awaited_once()
    app._handle_repository_conflict_error.assert_not_called()


def test_run_command_only_on_top_history_commit() -> None:
    app = Mock(spec=StgLayersApp)
    app.file_view.display = False
    app._history = (Commit("abc", "Base"), Commit("def", "Older"))
    for commit in app._history:
        item = TreeItem("Commit", "", commit_id=commit.oid)
        keys = {command.key for command in selection_menu(app, item) if command.enabled}
        assert ("x" in keys) == (commit.oid == "abc")


def test_uncommit_rechecks_latest_commit_after_waiting_for_refresh() -> None:
    app = Mock(spec=StgLayersApp)
    app.file_view.display = False
    app._history = (Commit("abc", "Original"),)
    app.selected_item = TreeItem("Original", "", commit_id="abc")

    async def finish_refresh() -> bool:
        app._history = (Commit("def", "New"), *app._history)
        return True

    app._ensure_repository_ready.side_effect = finish_refresh
    uncommit = next(c for c in selection_menu(app, app.selected_item) if c.key == "u")
    assert uncommit.enabled
    asyncio.run(uncommit.execute())
    app._ensure_repository_ready.assert_awaited_once()
    app._handle_repository_conflict_error.assert_not_called()


def test_workspace_operations_respect_search_and_repository_activity() -> None:
    app = Mock(spec=StgLayersApp)
    app.focused = Mock(spec=DiffPreview)
    app._search = Mock(active=False)
    app._auto_refresh_done = Mock()
    app._auto_refresh_done.is_set.return_value = True
    app._repository_busy = 1
    app.workers = ()
    StgLayersApp.action_workspace_menu(app)
    commands = app._open_command_menu.call_args.args[1]
    assert "".join(command.key for command in commands) == "rnscbx/tvq"
    assert next(command.label for command in commands if command.key == "x") == "Run commands…"
    assert [command.key for command in commands if not command.enabled] == ["x", "/"]
    rebase = next(command for command in commands if command.key == "b")
    asyncio.run(rebase.execute())
    app.push_screen.assert_called_once()
    dialog, callback = app.push_screen.call_args.args
    assert isinstance(dialog, RebaseDialog)
    callback(None)
    app.run_worker.assert_not_called()

    app._repository_busy = 0
    assert Shortcut.START_SEARCH.operation(app).check_binding() is True
    app._search.active = True
    StgLayersApp.action_workspace_menu(app)
    commands = app._open_command_menu.call_args.args[1]
    assert [c.key for c in commands if not c.enabled] == ["r", "x", "/", "t", "v"]


@pytest.mark.parametrize(
    ("item", "tree_keys", "preview_keys"),
    [
        (TreeItem("History", ""), "", ""),
        (TreeItem("Commit", "", commit_id="abc"), "us", "us"),
        (TreeItem("File", "", file_path="a", commit_id="abc"), "s", "s"),
        (TreeItem("Group", "", change_area="unstaged"), "mads", "s"),
        (TreeItem("Dir", "", directory_path="src", change_area="unstaged"), "ads", "s"),
        (TreeItem("File", "", file_path="a", change_area="unstaged"), "mafds", "mafods"),
        (TreeItem.for_patch_selection("p"), "mpPehHcxds", "mpPehHcxonds"),
        (TreeItem("File", "", file_path="a", change_area="staged"), "mafs", "mafonds"),
        (TreeItem("Hunk", "", file_path="a", hunk_index=0, patch_name="p"), "mfs", "mfonds"),
    ],
)
def test_selection_shortcuts_by_pane(item: TreeItem, tree_keys: str, preview_keys: str) -> None:
    app = Mock(spec=StgLayersApp, repository=Mock())
    app.file_view.display = False
    app._history = ()
    app._shown_item = item
    app.patches = ()
    app.focused = None
    assert "".join(c.key for c in selection_menu(app, item)) == tree_keys
    app.focused = Mock(spec=DiffPreview)
    assert "".join(c.key for c in selection_menu(app, item)) == preview_keys
