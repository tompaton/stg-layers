import asyncio
import os
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Input, Log, Static

from stg_layers.app import StgLayersApp
from stg_layers.command_batch import BatchDialog
from stg_layers.command_library import CommandLibrary, SavedCommand
from stg_layers.command_library_screen import LibraryScreen
from stg_layers.command_matrix import MatrixScreen
from stg_layers.command_menu import CommandMenu
from stg_layers.command_results import CommandResult
from stg_layers.command_results_screen import ResultsScreen
from stg_layers.command_screen import CommandScreen
from stg_layers.command_stack import CommandStack, Position
from stg_layers.commands import CommandRunner
from stg_layers.errors import RepositoryError
from stg_layers.repository import StGitRepository
from stg_layers.settings import ViewSettings
from stg_layers.shell import run_shell
from stg_layers.tree_walker import walk_nodes


@pytest.fixture
def repository(tmp_path: Path) -> StGitRepository:
    return create_repository(tmp_path)


def create_repository(tmp_path: Path) -> StGitRepository:
    commands = CommandRunner(tmp_path)
    commands.run("git", "init", "-q")
    commands.run("git", "config", "user.name", "Test")
    commands.run("git", "config", "user.email", "test@example.invalid")
    (tmp_path / "file").write_text("base")
    (tmp_path / ".gitignore").write_text("ignored\n")
    commands.run("git", "add", ".")
    commands.run("git", "commit", "-qm", "base")
    commands.run("stg", "init")
    commands.run("stg", "new", "-m", "example")
    return StGitRepository.discover(tmp_path)


async def select_command(app: StgLayersApp, pilot: Pilot, name: str) -> None:
    tree = app.patch_tree
    patch = next(
        node
        for node in walk_nodes(tree.root)
        if node.data and node.data.is_patch and node.data.patch_name == name
    )
    tree.focus()
    tree.reveal_selection(patch)
    await pilot.pause()
    await pilot.press("space", "x")


@pytest.mark.parametrize("state", ["unstaged", "staged", "mixed", "untracked"])
def test_command_rechecks_changes_before_start(repository: StGitRepository, state: str) -> None:
    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            path = repository.root / ("new" if state == "untracked" else "file")
            path.write_text("edit")
            if state in ("staged", "mixed"):
                repository.git.stage_files(("file",))
            if state == "mixed":
                path.write_text("second edit")
            before = repository.git.index_tree(), path.read_text()
            screen.query_one(Input).value = "echo started > sentinel"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert "before running" in str(screen.query_one("#shell-status", Static).content)
            assert not (repository.root / "sentinel").exists()
            assert (repository.git.index_tree(), path.read_text()) == before

    asyncio.run(run())


def test_command_output_and_refresh(repository: StGitRepository) -> None:
    async def run() -> None:
        (repository.root / "ignored").write_text("build")
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            entry = screen.query_one(Input)
            assert entry.has_focus
            await pilot.press(*"echo out")
            assert entry.value == "echo out"
            entry.value += "; echo err >&2; exit 7"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert list(screen.query_one(Log).lines)[:2] == ["out", "err"]
            status = screen.query_one("#shell-status", Static)
            assert "Exit 7" in str(status.content)
            (saved,) = screen.stack.results.list_results()
            assert saved.exit_code == 7
            assert screen.stack.results.output(saved) == "out\nerr\n"
            await pilot.press("ctrl+o", "enter")
            await pilot.pause()
            assert "Saved" in str(status.content)
            assert list(screen.query_one(Log).lines)[:2] == ["out", "err"]
            assert screen.stack.results.list_results() == [saved]
            entry.value = "echo changed > file"
            await pilot.click("#shell-run")
            await app.workers.wait_for_complete()
            assert "Exit 0" in str(status.content)
            assert "Local changes" in str(status.content)
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            assert app._loaded_data and app._loaded_data[2][0].path == "file"
            assert (repository.root / "file").read_text() == "changed\n"

    asyncio.run(run())


def test_command_cancel_while_streaming(repository: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            screen.query_one(Input).value = "printf ready; sleep 20"
            await pilot.press("enter")
            async with asyncio.timeout(5):
                while not screen.query_one(Log).lines:
                    await asyncio.sleep(0.02)
                assert screen.query_one(Log).lines[0] == "ready"
                await pilot.press("escape")
                await app.workers.wait_for_complete()
            assert "Cancelled" in str(screen.query_one("#shell-status", Static).content)
            (saved,) = screen.stack.results.list_results()
            assert saved.exit_code is None
            assert screen.stack.results.output(saved) == "ready"
            assert app.screen is screen
            await pilot.press("escape")
            assert app.screen is not screen

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell signals")
def test_cancel_stops_child_ignoring_term(tmp_path: Path) -> None:
    async def run() -> None:
        cancel = asyncio.Event()
        marker = tmp_path / "survived"
        command = """sh -c 'trap "" TERM; echo ready; sleep 1; touch survived' & wait"""
        async with asyncio.timeout(3):
            assert await run_shell(tmp_path, command, lambda _: cancel.set(), cancel) is None
        await asyncio.sleep(1)
        assert not marker.exists()

    asyncio.run(run())


def test_command_disabled_on_unapplied_patch(repository: StGitRepository) -> None:
    CommandRunner(repository.root).run("stg", "pop")

    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            assert isinstance(app.screen, CommandMenu)
            assert not next(c for c in app.screen.commands if c.key == "x").enabled

    asyncio.run(run())


def test_command_rechecks_current_patch(repository: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            CommandRunner(repository.root).run("stg", "pop")
            screen.query_one(Input).value = "echo started > sentinel"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert "patch changed" in str(screen.query_one("#shell-status", Static).content)
            assert not (repository.root / "sentinel").exists()

    asyncio.run(run())


@pytest.fixture
def stack(repository: StGitRepository) -> StGitRepository:
    commands = CommandRunner(repository.root)
    for name in ("middle", "top"):
        (repository.root / "file").write_text(name)
        commands.run("stg", "new", "--refresh", "-m", name)
    return repository


def test_selected_patch_run_and_restart(stack: StGitRepository) -> None:
    config = stack.root / ".git" / "test-config.toml"
    original = Position.read(stack)

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            assert screen.stack.target == "middle"
            assert Position.read(stack) == original
            entry = screen.query_one(Input)
            entry.value = "cat file"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert screen.query_one(Log).lines[0] == "middle"
            assert Position.read(stack) == original
            assert not screen.stack.path.exists()
            entry.value = "exit 3"
            await pilot.click("#shell-run")
            await app.workers.wait_for_complete()
            assert "Exit 3" in str(screen.query_one("#shell-status", Static).content)
            assert Position.read(stack).current == "middle"
            assert screen.stack.path.exists()
            await pilot.press("escape")
            await app.workers.wait_for_complete()
        app = StgLayersApp(StGitRepository.discover(stack.root), config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            await pilot.click("#shell-restore")
            await pilot.pause()
            assert Position.read(stack) == original
            assert not screen.stack.path.exists()

    asyncio.run(run())


def test_command_clean_checks_and_recovery(stack: StGitRepository) -> None:
    session = CommandStack(stack, stack.root / ".git/config.toml", "middle")
    changed = stack.root / "untracked"
    changed.write_text("before")
    with pytest.raises(RepositoryError, match="clean"):
        session.prepare()
    assert Position.read(stack).current == "top"
    assert not session.path.exists()
    changed.unlink()
    session.prepare()
    changed.write_text("during")
    assert "Local changes" in session.finish(True)
    with pytest.raises(RepositoryError, match="clean"):
        session.restore()
    assert Position.read(stack).current == "middle"
    assert changed.read_text() == "during"
    changed.unlink()
    session.restore()
    assert Position.read(stack).current == "top"


def test_command_changed_stack_blocks_restore(stack: StGitRepository) -> None:
    session = CommandStack(stack, stack.root / ".git/config.toml", "middle")
    session.prepare()
    CommandRunner(stack.root).run("stg", "new", "-m", "unexpected")
    assert "skipped" in session.finish(True)
    with pytest.raises(RepositoryError, match="changed"):
        session.restore()
    session.forget()
    assert Position.read(stack).current == "unexpected"
    assert not session.path.exists()


def test_command_cancel_at_middle_and_keep_position(stack: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(stack, config_path=stack.root / ".git/config.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            session = CommandStack(stack, app._config_path, "middle")
            screen = CommandScreen(session)
            await app.push_screen(screen)
            screen.query_one(Input).value = "printf ready; sleep 20"
            await pilot.press("enter")
            async with asyncio.timeout(5):
                while not screen.query_one(Log).lines:
                    await asyncio.sleep(0.02)
                await pilot.press("escape")
                await app.workers.wait_for_complete()
            assert Position.read(stack).current == "middle"
            assert session.path.exists()
            await pilot.pause()
            assert await pilot.click("#shell-keep")
            await pilot.pause()
            assert Position.read(stack).current == "middle"
            assert not session.path.exists()

    asyncio.run(run())


def test_command_return_point_requires_same_branch(stack: StGitRepository) -> None:
    session = CommandStack(stack, stack.root / ".git/config.toml", "middle")
    session.prepare()
    commands = CommandRunner(stack.root)
    commands.run("git", "switch", "-c", "elsewhere")
    commands.run("stg", "init")
    with pytest.raises(RepositoryError, match="changed"):
        session.restore()
    assert stack.git.current_branch() == "elsewhere"
    assert session.path.exists()


def test_restore_conflict_opens_recovery_dialog(
    stack: StGitRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = stack.root / ".git/config.toml"
    session = CommandStack(stack, config, "middle")
    session.prepare()

    def conflict(name: str) -> None:
        assert name == "top"
        stack._pending_stack_operation = True
        raise RepositoryError("Simulated restoration conflict")

    monkeypatch.setattr(stack, "goto_clean_patch", conflict)

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            await pilot.click("#shell-restore")
            await pilot.pause()
            assert app.screen.query_one("#undo-conflict")
            assert session.path.exists()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["applied", "popped", "empty"])
def test_run_on_history_base(repository: StGitRepository, state: str) -> None:
    commands = CommandRunner(repository.root)
    if state == "popped":
        commands.run("stg", "pop", "--all")
    elif state == "empty":
        commands.run("stg", "delete", "example")
    original = Position.read(repository)
    base = repository.stg.base_commit()

    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.patch_tree
            node = next(
                node
                for node in walk_nodes(tree.root)
                if node.data and node.data.is_commit and node.data.commit_id == base
            )
            tree.focus()
            tree.reveal_selection(node)
            await pilot.pause()
            await pilot.press("space", "x")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            assert base[:12] in str(screen.query_one("#shell-title", Static).content)
            screen.query_one(Input).value = "git rev-parse HEAD"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert screen.query_one(Log).lines[0] == base
            assert Position.read(repository) == original
            assert not screen.stack.path.exists()

    asyncio.run(run())


def test_failed_base_command_can_restore_after_restart(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    base = stack.stg.base_commit()
    original = Position.read(stack)
    session = CommandStack(stack, config, None, base_commit=base)
    session.prepare()
    session.finish(False)
    assert stack.git.head_commit() == base
    assert stack.current_patch is None
    reopened = CommandStack(stack, config, None, base_commit=base)
    reopened.restore()
    assert Position.read(stack) == original


def test_base_command_rechecks_head_before_run(repository: StGitRepository) -> None:
    commands = CommandRunner(repository.root)
    commands.run("stg", "pop", "--all")
    session = CommandStack(
        repository,
        repository.root / ".git/test.toml",
        None,
        base_commit=repository.stg.base_commit(),
    )
    commands.run("git", "commit", "--allow-empty", "-m", "New base")
    with pytest.raises(RepositoryError, match="changed"):
        session.prepare()


def test_library_edit_reorder_and_recall(repository: StGitRepository) -> None:
    config = repository.root / ".git/test.toml"

    async def run() -> None:
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            runner = app.screen
            assert isinstance(runner, CommandScreen)
            path = runner.stack.library_path
            assert [
                str(button.label) for button in runner.query_one("#shell-entry").query(Button)
            ] == [
                "Run",
                "Close",
                "Library",
            ]
            assert "Ctrl+O" in str(runner.query_one("#shell-help", Static).content)
            entry = runner.query_one(Input)
            for command in ("echo first", "exit 2"):
                entry.focus()
                entry.value = command
                await pilot.press("enter")
                await app.workers.wait_for_complete()
            assert len(CommandLibrary(path).entries) == 2
            await pilot.press("ctrl+o")
            assert isinstance(app.screen, LibraryScreen)
            await pilot.press("ctrl+down")
            assert CommandLibrary(path).entries[0].command == "exit 2"
            await pilot.click("#library-edit")
            assert not app.screen.query_one("#saved-name", Input).selected_text
            await pilot.press("tab", "x")
            assert app.screen.query_one("#saved-command", Input).value == "echo firstx"
            app.screen.query_one("#saved-name", Input).value = "Custom"
            app.screen.query_one("#saved-command", Input).value = "echo edited"
            app.screen.query_one("#saved-codes", Input).value = "0, 1"
            app.screen.query_one("#saved-summary", Input).value = "{last}"
            await pilot.click("#editor-save")
            await pilot.pause()
            assert CommandLibrary(path).entries[1] == SavedCommand(
                "Custom", "echo edited", (0, 1), "{last}"
            )
            await pilot.press("enter")
            assert app.screen is runner
            assert entry.value == "echo edited"
            assert "No saved result" in str(runner.query_one("#shell-status", Static).content)

        path.write_text(path.read_text().replace("echo edited", "echo manual"))
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            runner = app.screen
            await pilot.click("#shell-library")
            await pilot.press("down", "enter")
            assert runner.query_one(Input).value == "echo manual"
            await pilot.press("ctrl+o")
            await pilot.click("#library-delete")
            await pilot.click("#editor-save")
            await pilot.pause()
            assert CommandLibrary(path).entries == (
                SavedCommand("Custom", "echo manual", (0, 1), "{last}"),
            )
            await pilot.click("#library-new")
            app.screen.query_one("#saved-name", Input).value = "Tests"
            app.screen.query_one("#saved-command", Input).value = "pytest"
            await pilot.click("#editor-save")
            await pilot.pause()
            assert CommandLibrary(path).entries[1] == SavedCommand("Tests", "pytest")

    asyncio.run(run())


def test_invalid_library_does_not_block_command(repository: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            runner = app.screen
            assert isinstance(runner, CommandScreen)
            path = runner.stack.library_path
            path.parent.mkdir()
            path.write_text("broken =")
            runner.query_one(Input).value = "echo works"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert runner.query_one(Log).lines[0] == "works"
            assert "not saved" in str(runner.query_one("#library-warning", Static).content)
            assert path.read_text() == "broken ="

    asyncio.run(run())


def test_library_is_per_repository(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    repo = create_repository(first)
    path = CommandStack(repo, config, "example").library_path
    CommandLibrary(path).remember("pytest")
    other = CommandStack(create_repository(second), config, "example")
    assert not CommandLibrary(other.library_path).entries
    assert CommandLibrary(CommandStack(repo, config, "example").library_path).entries == (
        SavedCommand("pytest", "pytest"),
    )
    assert not repo.git.has_local_changes()
    assert not config.exists()


def test_flattened_repository_names_do_not_collide(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    first = tmp_path / "a-b" / "c"
    second = tmp_path / "a" / "b-c"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    one = CommandStack(create_repository(first), config, "example")
    two = CommandStack(create_repository(second), config, "example")
    name = first.as_posix().strip("/").replace("/", "-") + ".toml"
    assert one.library_path.name == one.path.name == name
    assert one.library_path != two.library_path
    assert one.path != two.path
    assert CommandStack(two.repo, config, "example").library_path == two.library_path


def test_results_after_middle_patch_edit(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    for patch in ("example", "middle", "top"):
        session = CommandStack(stack, config, patch)
        commit = session.prepare()
        assert commit == stack.git.head_commit()
        session.results.save(CommandResult("pytest", commit, 1, 1, 0), patch)
        session.finish(True)
    CommandRunner(stack.root).run("stg", "edit", "-m", "updated", "middle")
    for patch in ("example", "middle", "top"):
        session = CommandStack(stack, config, patch)
        (row,) = session.results.list_results()
        assert bool(row.stale_reason(session.target_commit(), {"pytest"})) == (patch != "example")
        assert session.results.output(row) == patch


def test_browse_and_clear_saved_output_on_dirty_tree(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    original = Position.read(stack)

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            entry = screen.query_one(Input)
            entry.value = "cat file; echo error >&2"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert Position.read(stack) == original
            store = screen.stack.results
            (result,) = store.list_results()
            assert result.commit == screen.stack.target_commit()
            assert store.output(result) == "middleerror\n"
            assert result.exit_code == 0
            assert result.started > 0 and result.duration > 0
            CommandLibrary(screen.stack.library_path).save((SavedCommand("Changed", "echo new"),))

        dirty = stack.root / "file"
        dirty.write_text("local edit")
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            runner = app.screen
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert isinstance(app.screen, ResultsScreen)
            assert "Stale" in str(app.screen.query_one("#result-details", Static).content)
            assert app.screen.query_one(Log).lines[0] == "middleerror"
            await pilot.press("enter")
            assert app.screen is runner
            assert runner.query_one(Input).value == result.command
            assert Position.read(stack) == original
            assert dirty.read_text() == "local edit"
            assert store.list_results() == [result]
            await pilot.press("ctrl+r", "delete")
            assert store.list_results() == [result]
            await pilot.press("delete")
            await pilot.pause()
            assert not store.list_results()
            assert not app.screen.query_one(Log).lines

    asyncio.run(run())


def test_results_rerun_and_navigate(repository: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(repository, config_path=repository.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "example")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            entry = screen.query_one(Input)
            source = repository.root / "ignored"
            for value in ("one", "two"):
                source.write_text(value)
                entry.focus()
                entry.value = "cat ignored"
                await pilot.press("enter")
                await app.workers.wait_for_complete()
            (latest,) = screen.stack.results.list_results()
            assert screen.stack.results.output(latest) == "two"
            entry.focus()
            entry.value = "echo three"
            await pilot.pause()
            assert screen.query_one("#output-notice").display
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert not screen.query_one("#output-notice").display
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert app.screen.query_one(Log).lines[0] == "three"
            await pilot.press("down")
            await pilot.pause()
            assert app.screen.query_one(Log).lines[0] == "two"
            await pilot.press("delete", "delete")
            await pilot.pause()
            assert app.screen.query_one(Log).lines[0] == "three"
            assert len(screen.stack.results.list_results()) == 1

    asyncio.run(run())


def test_result_storage_failure_preserves_output_and_restores(stack: StGitRepository) -> None:
    async def run() -> None:
        app = StgLayersApp(stack, config_path=stack.root / ".git/test.toml")
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            screen = app.screen
            assert isinstance(screen, CommandScreen)
            path = screen.stack.results.path
            path.parent.mkdir()
            path.write_text("unrelated content")
            screen.query_one(Input).value = "cat file"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert "Output not saved" in str(screen.query_one("#library-warning", Static).content)
            assert screen.query_one(Log).lines[0] == "middle"
            assert "Exit 0" in str(screen.query_one("#shell-status", Static).content)
            assert Position.read(stack).current == "top"
            assert path.read_text() == "unrelated content"

    asyncio.run(run())


def test_matrix_preview_run_and_restore(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    original = Position.read(stack)
    session = CommandStack(stack, config, "middle")
    CommandLibrary(session.library_path).save(
        (SavedCommand("Show", "cat file"), SavedCommand("Fail", "echo oops; exit 4"))
    )
    session.results.save(CommandResult("cat file", "old", 1, 1, 0), "old output")
    dirty = stack.root / "untracked"
    dirty.write_text("local")

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, MatrixScreen)
            table = screen.query_one(DataTable)
            log = screen.query_one(Log)
            assert table.row_count == 4
            assert table.has_focus
            assert table.cursor_row == 0
            await pilot.press("down")
            await pilot.pause()
            assert table.get_cell_at(table.cursor_coordinate).plain == "Stale"
            assert log.lines[0] == "old output"
            await pilot.press("right")
            await pilot.pause()
            assert not log.lines
            assert table.get_cell_at(table.cursor_coordinate).plain == "·"
            await pilot.press("left", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "clean" in str(screen.query_one("#matrix-status", Static).content)
            assert Position.read(stack) == original
            assert dirty.read_text() == "local"
            dirty.unlink()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert table.get_cell_at(table.cursor_coordinate).plain == "Pass"
            assert "+ middle" in table.render_line(2).text
            assert log.lines[0] == "middle"
            assert Position.read(stack) == original
            await pilot.press("right", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert table.get_cell_at(table.cursor_coordinate).plain == "Fail 4"
            assert log.lines[0] == "oops"
            assert Position.read(stack).current == "middle"
            await pilot.press("up", "enter")
            await pilot.pause()
            assert "Apply" in str(screen.query_one("#matrix-status", Static).content)
            await pilot.press("r")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert Position.read(stack) == original
            await pilot.press("escape")
            assert app.screen is not screen

    asyncio.run(run())


def test_matrix_empty_library_and_cancel(repository: StGitRepository) -> None:
    config = repository.root / ".git/test.toml"

    async def run() -> None:
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x")
            screen = app.screen
            assert isinstance(screen, MatrixScreen)
            assert "No commands" in str(screen.query_one("#matrix-details", Static).content)
            await pilot.press("ctrl+o")
            assert isinstance(app.screen, LibraryScreen)
            await pilot.click("#library-new")
            app.screen.query_one("#saved-command", Input).value = "echo ready; sleep 15"
            await pilot.click("#editor-save")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            table = screen.query_one(DataTable)
            assert table.row_count == 2
            await pilot.press("down", "enter")
            async with asyncio.timeout(6):
                while not screen.query_one(Log).lines:
                    await asyncio.sleep(0.02)
                assert table.get_cell_at(table.cursor_coordinate).plain == "Running"
                await pilot.press("escape")
                await app.workers.wait_for_complete()
            await pilot.pause()
            assert table.get_cell_at(table.cursor_coordinate).plain == "Cancelled"
            assert repository.current_patch is None
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert repository.current_patch is not None

    asyncio.run(run())


def test_matrix_rechecks_command_before_execution(repository: StGitRepository) -> None:
    config = repository.root / ".git/test.toml"
    session = CommandStack(repository, config, "example")
    library = CommandLibrary(session.library_path)
    library.remember("echo original > sentinel")

    async def run() -> None:
        app = StgLayersApp(repository, config_path=config)
        async with app.run_test(size=(64, 18)) as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, MatrixScreen)
            library.save((SavedCommand("Edited", "echo changed > sentinel"),))
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (repository.root / "sentinel").exists()
            assert "library changed" in str(screen.query_one("#matrix-status", Static).content)
            assert "echo changed" in str(screen.query_one("#matrix-details", Static).content)

    asyncio.run(run())


@pytest.mark.parametrize("fail, keep_going", [(False, False), (True, False), (True, True)])
def test_batch_range_order_and_recovery(
    stack: StGitRepository, monkeypatch: pytest.MonkeyPatch, fail: bool, keep_going: bool
) -> None:
    config = stack.root / ".git/test.toml"
    session = CommandStack(stack, config, "middle")
    original = Position.read(stack)
    if keep_going:
        ViewSettings(newest_first=False).save(config)
    second = "echo B-$(cat file) >> ignored"
    if fail:
        second += '; test "$(cat file)" != middle'
    CommandLibrary(session.library_path).save(
        (
            SavedCommand("A", "echo A-$(cat file) >> ignored"),
            SavedCommand("B", second),
            SavedCommand("Excluded", "exit 55"),
        )
    )
    moves = []
    goto = stack.goto_clean_patch

    def track(target: str | None) -> None:
        moves.append(target)
        goto(target)

    monkeypatch.setattr(stack, "goto_clean_patch", track)

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            direction = "up" if keep_going else "down"
            await pilot.press("backslash", "x", "space", "right", direction, direction, "enter")
            await pilot.pause()
            assert isinstance(app.screen, BatchDialog)
            assert "6 runs" in str(app.screen.query_one("#batch-summary", Static).content)
            if keep_going:
                await pilot.click("#batch-continue")
            await pilot.click("#batch-run")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, MatrixScreen)
            expected = ["A-base", "B-base", "A-middle", "B-middle"]
            if not fail or keep_going:
                expected += ["A-top", "B-top"]
            assert (stack.root / "ignored").read_text().splitlines() == expected
            results = session.results.branch_results()
            assert len(results) == len(expected)
            assert results["middle", second].exit_code == int(fail)
            if fail and not keep_going:
                assert Position.read(stack).current == "middle"
                assert moves == ["example", "middle"]
                reopened = CommandStack(stack, config, "middle")
                reopened.restore()
            assert moves == ["example", "middle", "top"]
            assert Position.read(stack) == original
            assert not session.path.exists()

    asyncio.run(run())


def test_batch_column_includes_base_and_skips_only_current_passes(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    session = CommandStack(stack, config, "top")
    command = "stg top >> ignored || echo base >> ignored"
    CommandLibrary(session.library_path).save(
        (SavedCommand("Record", command), SavedCommand("Other", "exit 3"))
    )
    for patch, code in (("example", 0), ("middle", 1), ("top", 0)):
        layer = CommandStack(stack, config, patch)
        commit = layer.target_commit()
        assert commit is not None
        if patch == "top":
            commit = "old"
        layer.results.save(CommandResult(command, commit, 1, 1, code), "cached")

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x", "b")
            assert isinstance(app.screen, BatchDialog)
            await pilot.click("#batch-column")
            await pilot.click("#batch-base")
            await pilot.click("#batch-skip")
            assert "3 runs" in str(app.screen.query_one("#batch-summary", Static).content)
            await pilot.click("#batch-run")
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.screen.query_one(DataTable)
            for index, label in enumerate(("> top", "+ middle", "+ example", "Stack base"), 1):
                assert label in table.render_line(index).text
            assert (stack.root / "ignored").read_text().splitlines() == ["base", "middle", "top"]
            results = session.results.branch_results()
            assert len(results) == 4
            assert results["example", command].started == 1
            assert results["middle", command].exit_code == 0
            assert Position.read(stack).current == "top"

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_batch_stops_for_dirty_tree_or_cancel(stack: StGitRepository, cancel: bool) -> None:
    config = stack.root / ".git/test.toml"
    session = CommandStack(stack, config, "middle")
    first = "echo ready; sleep 20" if cancel else "echo edit > file; exit 1"
    CommandLibrary(session.library_path).save(
        (SavedCommand("First", first), SavedCommand("Next", "echo ran > sentinel"))
    )

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x", "down", "b")
            assert isinstance(app.screen, BatchDialog)
            await pilot.click("#batch-continue")
            await pilot.click("#batch-run")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, MatrixScreen)
            if cancel:
                async with asyncio.timeout(6):
                    while not screen.query_one(Log).lines:
                        await asyncio.sleep(0.02)
                    await pilot.press("escape")
                    await app.workers.wait_for_complete()
            else:
                await app.workers.wait_for_complete()
                assert (stack.root / "file").read_text() == "edit\n"
            await pilot.pause()
            assert not (stack.root / "sentinel").exists()
            assert Position.read(stack).current == "middle"
            assert session.path.exists()
            (result,) = session.results.list_results()
            assert result.exit_code == (None if cancel else 1)
            assert "Stopped at 1/2" in str(screen.query_one("#matrix-status", Static).content)

    asyncio.run(run())


def test_batch_all_subset_restores_start_after_last_command(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    original = Position.read(stack)
    session = CommandStack(stack, config, "top")
    commands = ("echo A-$(cat file) >> ignored", "echo B-$(cat file) >> ignored")
    library = CommandLibrary(session.library_path)
    for command in commands:
        library.remember(command)
        session.results.save(CommandResult(command, stack.git.head_commit(), 1, 1, 0), "ok")

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("backslash", "x", "b")
            await pilot.click("#batch-all")
            await pilot.click("#batch-skip")
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (stack.root / "ignored").read_text().splitlines() == [
                "A-base",
                "B-base",
                "A-middle",
                "B-middle",
            ]
            assert Position.read(stack) == original
            assert not session.path.exists()
            assert "Completed 4 runs" in str(app.screen.query_one("#matrix-status", Static).content)

    asyncio.run(run())


@pytest.mark.parametrize("after_move", [False, True])
def test_batch_interrupted_advance_can_restore(
    stack: StGitRepository, monkeypatch: pytest.MonkeyPatch, after_move: bool
) -> None:
    config = stack.root / ".git/test.toml"
    original = Position.read(stack)
    session = CommandStack(stack, config, "example")
    session.prepare()
    goto = stack.goto_clean_patch

    def interrupt(target: str | None) -> None:
        if after_move:
            goto(target)
        raise RepositoryError("Interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(stack, "goto_clean_patch", interrupt)
        with pytest.raises(RepositoryError, match="Interrupted"):
            session.advance("middle")

    reopened = CommandStack(stack, config, "middle" if after_move else "example")
    reopened.restore()
    assert Position.read(stack) == original
    assert not session.path.exists()


def test_custom_success_and_matrix_summary(stack: StGitRepository) -> None:
    config = stack.root / ".git/test.toml"
    session = CommandStack(stack, config, "middle")
    original = Position.read(stack)
    command = "git grep -n TODO -- file"
    CommandLibrary(session.library_path).save(
        (
            SavedCommand("TODO", command, (0, 1), "{lines} TODOs"),
            SavedCommand("Check", "echo done"),
        )
    )

    async def run() -> None:
        app = StgLayersApp(stack, config_path=config)
        async with app.run_test() as pilot:
            await pilot.pause()
            await select_command(app, pilot, "middle")
            app.screen.query_one(Input).value = command
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert Position.read(stack) == original
            assert "Pass · Exit 1" in str(app.screen.query_one("#shell-status", Static).content)
            await pilot.press("escape", "backslash", "x")
            table = app.screen.query_one(DataTable)
            assert table.get_cell_at(table.cursor_coordinate).plain == "0 TODOs"
            await pilot.press("b")
            await pilot.click("#batch-run")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert Position.read(stack) == original
            assert len(session.results.list_results()) == 2

    asyncio.run(run())
