import os
from pathlib import Path

import pytest

from stg_layers.command_library import CommandLibrary, SavedCommand


def test_remember_preserves_comments_names_and_order(tmp_path: Path) -> None:
    path = tmp_path / "commands.toml"
    original = '# Tests\n[[commands]]\nname = "Quick"\ncommand = "pytest -q"\n'
    path.write_text(original)
    library = CommandLibrary(path)
    library.remember("pytest -q")
    assert path.read_text() == original
    command = r"""printf '%s' "it's €" | grep '\w'"""
    library.remember(command)
    assert path.read_text().startswith(original)
    assert CommandLibrary(path).entries == (
        SavedCommand("Quick", "pytest -q"),
        SavedCommand(command, command),
    )


@pytest.mark.parametrize(
    "text",
    [
        "invalid",
        "commands = 1",
        "[[commands]]",
        "other = 42",
        "[[commands]]\ncommand = 42",
        "[[commands]]\ncommand = ' '",
        "[[commands]]\ncommand = 'test'\nextra = 1",
        "[[commands]]\ncommand = 'test'\n[[commands]]\ncommand = 'test'",
    ],
)
def test_invalid_file_is_untouched(tmp_path: Path, text: str) -> None:
    path = tmp_path / "commands.toml"
    path.write_text(text)
    with pytest.raises(ValueError):
        CommandLibrary(path)
    assert path.read_text() == text


def test_external_edit_wins(tmp_path: Path) -> None:
    path = tmp_path / "commands.toml"
    library = CommandLibrary(path)
    library.remember("one")
    path.write_text("[[commands]]\ncommand = 'two'")
    with pytest.raises(ValueError, match="changed on disk"):
        library.save(())
    assert CommandLibrary(path).entries == (SavedCommand("two", "two"),)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_saved_commands_are_private(tmp_path: Path) -> None:
    path = tmp_path / "commands.toml"
    CommandLibrary(path).remember("pytest")
    assert path.stat().st_mode & 0o077 == 0


def test_custom_success_and_summary(tmp_path: Path) -> None:
    path = tmp_path / "commands.toml"
    entry = SavedCommand("Check", "check", (1,), "{exit} {duration} {lines} {first} {last}")
    CommandLibrary(path).save((entry,))
    assert CommandLibrary(path).entries == (entry,)
    assert entry.succeeds(1)
    assert not entry.succeeds(0)
    assert not entry.succeeds(None)
    assert entry.cell_label(1, 1.25, "  abc\n\ndef\n") == "1 1.2s 3 abc def"
    assert SavedCommand("Check", "check", summary="{last}").cell_label(0, 1, "") == "Pass"


@pytest.mark.parametrize(
    "setting",
    [
        "success_codes = []",
        "success_codes = 1",
        "success_codes = [true]",
        "success_codes = [-1]",
        "success_codes = [256]",
        "summary = 3",
        'summary = "{first.upper}"',
        'summary = "{exit:04d}"',
        'summary = "{"',
    ],
)
def test_invalid_custom_settings(tmp_path: Path, setting: str) -> None:
    path = tmp_path / "commands.toml"
    path.write_text(f'[[commands]]\ncommand = "test"\n{setting}\n')
    with pytest.raises(ValueError):
        CommandLibrary(path)
