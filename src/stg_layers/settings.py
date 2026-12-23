from __future__ import annotations

import json
import tomllib
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from stg_layers.models import PatchStatus

type TreeExpansion = dict[tuple[str | None, ...], bool]


def tree_state_path(config_path: Path, root: Path, branch: str | None) -> Path:
    identity = json.dumps([str(root), branch])
    digest = sha256(identity.encode()).hexdigest()
    return config_path.with_name(f"{config_path.stem}-trees") / f"{digest}.toml"


def load_tree_expansion(path: Path) -> TreeExpansion:
    try:
        with path.open("rb") as state:
            nodes = tomllib.load(state).get("nodes", {})
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return {}
    if not isinstance(nodes, dict):
        return {}
    expansion: TreeExpansion = {}
    for key, expanded in nodes.items():
        try:
            parts = json.loads(key)
        except ValueError:
            continue
        if (
            isinstance(expanded, bool)
            and isinstance(parts, list)
            and all(isinstance(part, str) or part is None for part in parts)
        ):
            expansion[tuple(parts)] = expanded
    return expansion


def save_tree_expansion(path: Path, expansion: TreeExpansion) -> None:
    contents = "[nodes]\n" + "".join(
        f"{json.dumps(json.dumps(key))} = {str(expanded).lower()}\n"
        for key, expanded in expansion.items()
    )
    save_toml(path, contents)


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def save_toml(path: Path, contents: str, *, mode: int = 0o666) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary_path = Path(directory) / path.name
        temporary_path.touch(mode=mode)
        temporary_path.write_text(contents, encoding="utf-8")
        temporary_path.replace(path)


@dataclass(frozen=True, slots=True)
class ViewSettings:
    newest_first: bool = True
    word_wrap: bool = False
    show_hidden: bool = True
    show_unapplied: bool = True
    show_diff_line_numbers: bool = True

    @property
    def omitted_patch_statuses(self) -> tuple[PatchStatus, ...]:
        return tuple(
            status
            for status, show in (
                (PatchStatus.HIDDEN, self.show_hidden),
                (PatchStatus.UNAPPLIED, self.show_unapplied),
            )
            if not show
        )

    @classmethod
    def load(cls, path: Path) -> ViewSettings:
        try:
            with path.open("rb") as config:
                view = tomllib.load(config).get("view")
        except OSError, UnicodeError, tomllib.TOMLDecodeError:
            return cls()
        if not isinstance(view, dict):
            return cls()
        return cls(**{key: view[key] for key in asdict(cls()) if isinstance(view.get(key), bool)})

    def save(self, path: Path) -> None:
        contents = "[view]\n" + "".join(
            f"{key} = {str(value).lower()}\n" for key, value in asdict(self).items()
        )
        save_toml(path, contents)
