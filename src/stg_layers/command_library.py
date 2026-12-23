"""User-editable shell commands, ordered within a project."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from string import Formatter

from stg_layers.settings import save_toml, toml_string


@dataclass(frozen=True)
class SavedCommand:
    name: str
    command: str
    success_codes: tuple[int, ...] = (0,)
    summary: str = ""

    def __post_init__(self) -> None:
        for value in (self.name, self.command):
            if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
                raise ValueError("Names and commands must be non-empty single lines.")

        if not self.success_codes or any(
            type(code) is not int or not 0 <= code <= 255 for code in self.success_codes
        ):
            raise ValueError("Enter at least one success code, each between 0 and 255.")
        if not isinstance(self.summary, str) or any(c in self.summary for c in "\r\n\0"):
            raise ValueError("Cell summary must be a single line.")
        for _, field, spec, conversion in Formatter().parse(self.summary):
            if field is not None and (
                field not in {"first", "last", "lines", "exit", "duration"} or spec or conversion
            ):
                raise ValueError("Use only {first}, {last}, {lines}, {exit} or {duration}.")

    def succeeds(self, code: int | None) -> bool:
        return code in self.success_codes

    @property
    def needs_output(self) -> bool:
        return any(
            field in {"first", "last", "lines"}
            for _, field, _, _ in Formatter().parse(self.summary)
        )

    def cell_label(self, code: int, duration: float, output: str) -> str:
        if not self.summary:
            return "Pass"
        lines = output.splitlines()
        text = self.summary.format(
            first=next((line.strip() for line in lines if line.strip()), ""),
            last=next((line.strip() for line in reversed(lines) if line.strip()), ""),
            lines=len(lines),
            exit=code,
            duration=f"{duration:.1f}s",
        )
        return text.strip() or "Pass"

    def toml(self) -> str:
        text = (
            f"[[commands]]\nname = {toml_string(self.name)}\n"
            f"command = {toml_string(self.command)}\n"
        )
        if self.success_codes != (0,):
            text += f"success_codes = {list(self.success_codes)}\n"
        if self.summary:
            text += f"summary = {toml_string(self.summary)}\n"
        return text


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _parse(text: str) -> tuple[SavedCommand, ...]:
    data = tomllib.loads(text)
    rows = data.get("commands", [])
    if data.keys() - {"commands"} or not isinstance(rows, list):
        raise ValueError("Expected a list of [[commands]] tables.")
    entries = []
    fields = {"name", "command", "success_codes", "summary"}
    for row in rows:
        if not isinstance(row, dict) or "command" not in row or row.keys() - fields:
            raise ValueError("Invalid [[commands]] entry. Check the command and field names.")
        codes = row.get("success_codes", [0])
        if not isinstance(codes, list):
            raise ValueError("success_codes must be an array of integers.")
        entries.append(
            SavedCommand(
                row.get("name", row["command"]),
                row["command"],
                tuple(codes),
                row.get("summary", ""),
            )
        )
    if len({entry.command for entry in entries}) != len(entries):
        raise ValueError("This command is already in the library.")
    return tuple(entries)


class CommandLibrary:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._text = _read(path)
        self.entries = _parse(self._text)

    def remember(self, command: str) -> None:
        if any(entry.command == command for entry in self.entries):
            return
        entry = SavedCommand(command, command)
        # Preserve hand-written comments and formatting on automatic additions.
        text = self._text.rstrip() + "\n\n" + entry.toml() if self._text else entry.toml()
        try:
            self._write(text)
        except tomllib.TOMLDecodeError:
            # A TOML inline array cannot be extended with a table header.
            self.save((*self.entries, entry))

    def save(self, entries: tuple[SavedCommand, ...]) -> None:
        self._write("\n".join(entry.toml() for entry in entries))

    def _write(self, text: str) -> None:
        entries = _parse(text)
        if _read(self.path) != self._text:
            raise ValueError("Library changed on disk. Reopen it to load the latest version.")
        save_toml(self.path, text, mode=0o600)
        self.entries = entries
        self._text = text
