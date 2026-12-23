import os
from dataclasses import replace
from pathlib import Path

from stg_layers.command_library import SavedCommand
from stg_layers.command_results import CommandResult, CommandResults


def test_results_scoped_by_branch_patch_and_command(tmp_path: Path) -> None:
    path = tmp_path / "test.sqlite3"
    store = CommandResults(path, "main", "first")
    assert not store.list_results()
    assert not path.exists()
    result = CommandResult("pytest", "a", 123, 3.7, 1)
    output = "first\n" + "€\n" * 11000 + "last"
    store.save(result, output)
    assert CommandResults(path, "main", "first").output(result) == output
    assert not replace(store, branch="other").list_results()
    assert not replace(store, patch="other").list_results()
    assert not replace(store, patch=None).list_results()
    assert not replace(store, path=tmp_path / "other.sqlite3").list_results()
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    cancelled = replace(result, command="make", started=124, exit_code=None)
    store.save(cancelled, "interrupted")
    assert store.list_results() == [cancelled, result]
    rerun = replace(result, started=125, exit_code=0)
    store.save(rerun, "")
    store.clear(result)
    assert store.list_results() == [rerun, cancelled]
    assert store.output(rerun) == ""
    store.clear(rerun)
    assert store.list_results() == [cancelled]


def test_staleness() -> None:
    result = CommandResult("pytest", "first", 0, 0, 0)
    assert not result.stale_reason("first", {"pytest"})
    assert "command" in result.stale_reason("first", {"pytest -q"})
    assert "commit" in result.stale_reason("second", {"pytest"})
    assert "library" in result.stale_reason("first", None)


def test_reinterpret_saved_output(tmp_path: Path) -> None:
    store = CommandResults(tmp_path / "test.sqlite3", "main", "first")
    result = CommandResult("check", "a", 123, 3.7, 1)
    store.save(result, "hello\nworld\n")
    entry = SavedCommand("Check", "check", (0, 1), "{last}")
    saved = store.branch_results((entry,))["first", "check"]
    assert saved.cell_summary == "world"
    assert store.output(saved) == "hello\nworld\n"
    edited = replace(entry, summary="{lines} lines")
    assert store.branch_results((edited,))["first", "check"].cell_summary == "2 lines"
    strict = replace(entry, success_codes=(0,))
    assert not store.branch_results((strict,))["first", "check"].cell_summary
    assert store.list_results() == [result]
