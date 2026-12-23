"""Verified stack navigation for shell commands."""

import json
import tomllib
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from platformdirs import user_state_path

from stg_layers.command_results import CommandResults
from stg_layers.errors import RepositoryError
from stg_layers.models import PatchStatus
from stg_layers.settings import toml_string

if TYPE_CHECKING:
    from stg_layers.app import StackReader


@dataclass(frozen=True)
class Position:
    branch: str
    stack: str
    current: str | None
    base_commit: str | None = None

    @classmethod
    def read(cls, repo: StackReader) -> Position:
        branch = repo.git.current_branch()
        if not branch:
            raise RepositoryError("A checked out branch is required.")
        series = repo.stg.series_with_ids()
        # Moving the current marker should be the only change to the series.
        identity = [(name, commit, status == PatchStatus.HIDDEN) for name, status, commit in series]
        stack = sha256(json.dumps(identity).encode()).hexdigest()
        for name, status, commit in series:
            if status == PatchStatus.CURRENT:
                if repo.git.head_commit() != commit:
                    raise RepositoryError("HEAD does not match the current patch.")
                return cls(branch, stack, name)
        return cls(branch, stack, None, repo.git.head_commit())


@dataclass(frozen=True)
class ReturnPoint:
    branch: str
    stack: str
    original: str
    target: str | None = None
    base_commit: str | None = None
    advancing_to: str | None = None

    def at(self, patch: str | None) -> Position:
        return Position(self.branch, self.stack, patch, self.base_commit if patch is None else None)


def _project_name(directory: Path, root: Path) -> str:
    digest = sha256(str(root).encode()).hexdigest()
    name = root.absolute().as_posix().strip("/").replace("/", "-").replace(":", "") or "root"
    # Leave space for a collision suffix and the file extension.
    if len(name.encode()) > 220:
        name = name.encode()[:200].decode(errors="ignore") + "-" + digest[:12]
    # Both /a/b-c and /a-b/c map to a-b-c. Reserve the plain name for
    # the first project even when it has no saved commands or pending run.
    marker = directory / ".command-roots" / name
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as file:
            file.write(digest)
    except FileExistsError:
        if marker.read_text(encoding="utf-8") != digest:
            return f"{name}-{digest[:12]}"
    return name


class CommandStack:
    def __init__(
        self,
        repo: StackReader,
        config: Path | None,
        selected: str | None,
        *,
        base_commit: str | None = None,
    ) -> None:
        self.repo = repo
        directory = config.parent if config else user_state_path("stg-layers")
        try:
            name = _project_name(directory, repo.root)
            self.path = directory / "command-recovery" / f"{name}.toml"
            self.library_path = directory / "commands" / f"{name}.toml"
        except OSError as error:
            raise RepositoryError(f"Could not prepare command files: {error}") from error
        self.position = Position.read(repo)
        self.results = CommandResults(
            directory / "command-results" / f"{name}.sqlite3", self.position.branch, selected
        )
        self.target = selected
        self.base_commit = base_commit
        self._moved = False
        self.pending = self._read_point()
        if selected is not None and self.position.current is None:
            raise RepositoryError("The selected patch is no longer applied.")
        if selected is None and (not base_commit or repo.stg.base_commit() != base_commit):
            raise RepositoryError("The stack base changed. Refresh and select it again.")

    def _read_point(self) -> ReturnPoint | None:
        try:
            return ReturnPoint(**tomllib.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as error:
            raise RepositoryError(
                f"Cannot read command recovery file {self.path}: {error}"
            ) from error

    def _save_point(self, point: ReturnPoint) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Publish a complete record without replacing another session's return point.
        with TemporaryDirectory(dir=self.path.parent) as directory:
            temporary = Path(directory) / "position.toml"
            contents = "".join(
                f"{key} = {toml_string(value)}\n"
                for key, value in asdict(point).items()
                if value is not None
            )
            temporary.write_text(contents, encoding="utf-8")
            try:
                if self.pending is None:
                    self.path.hardlink_to(temporary)
                elif self.pending == self._read_point():
                    temporary.replace(self.path)
                else:
                    raise RepositoryError("Saved position changed. Reopen the dialog.")
            except FileExistsError as error:
                raise RepositoryError("Saved position changed. Reopen the dialog.") from error
        self.pending = point

    def _check(self, expected: Position) -> None:
        if Position.read(self.repo) != expected:
            raise RepositoryError("Branch, stack or current patch changed. Close and try again.")
        if self.repo.git.has_local_changes():
            raise RepositoryError(
                "A clean working tree and index are required before running or restoring."
            )

    def target_commit(self) -> str | None:
        """Resolve the target without changing the stack or checking for local edits."""
        if self.repo.git.current_branch() != self.position.branch:
            raise RepositoryError("Branch changed. Close and try again.")
        if self.target is None:
            return self.repo.stg.base_commit()
        return next(
            (commit for name, _, commit in self.repo.stg.series_with_ids() if name == self.target),
            None,
        )

    def prepare(self) -> str:
        self._moved = False
        self._check(self.position)
        original = self.position.current
        if self.target == original:
            return self.repo.git.head_commit()
        if self.pending:
            raise RepositoryError("Restore or keep the previous position before moving again.")
        if original is None or (
            self.target is not None
            and not any(
                name == self.target and status == PatchStatus.APPLIED
                for name, status, _ in self.repo.stg.series()
            )
        ):
            raise RepositoryError("The selected patch is no longer applied.")
        point = ReturnPoint(
            self.position.branch, self.position.stack, original, self.target, self.base_commit
        )
        self._save_point(point)
        self.repo.goto_clean_patch(self.target)
        self._moved = True
        self.position = point.at(self.target)
        self._check(self.position)
        return self.repo.git.head_commit()

    def advance(self, target: str | None) -> str:
        """Continue an oldest-first run without returning to the top between cells."""
        self._check(self.position)
        if target == self.position.current:
            return self.repo.git.head_commit()
        point = self.pending
        if not self._moved or point is None or target is None:
            raise RepositoryError("Cannot advance outside the original applied stack.")
        if target == point.original:
            self.restore()
        else:
            # Recovery must recognise either end if interrupted during goto.
            self._save_point(replace(point, advancing_to=target))
            self.repo.goto_clean_patch(target)
            self.position = point.at(target)
            self._check(self.position)
            self._save_point(replace(point, target=target, base_commit=None))
        self.target = target
        self.base_commit = None
        self.results = replace(self.results, patch=target)
        return self.repo.git.head_commit()

    def finish(self, success: bool) -> str:
        if self.repo.git.has_local_changes():
            return "Local changes detected. Review them before running again."
        if Position.read(self.repo) != self.position:
            return "Branch or stack changed. Automatic restoration skipped."
        if success and self._moved:
            return self.restore()
        return ""

    def restore(self) -> str:
        point = self.pending
        if not point or point != self._read_point():
            raise RepositoryError("Saved position changed. Reopen the dialog.")
        original = point.at(point.original)
        current = Position.read(self.repo)
        if current != original:
            expected = point.at(point.target)
            if point.advancing_to and current == point.at(point.advancing_to):
                expected = current
            self._check(expected)
            self.repo.goto_clean_patch(point.original)
        self._check(original)
        self.position = original
        self.forget()
        return f"Restored {point.original}."

    def forget(self) -> None:
        if self.pending != self._read_point():
            raise RepositoryError("Saved position changed. Reopen the dialog.")
        self.path.unlink(missing_ok=True)
        self.pending = None
        self._moved = False
