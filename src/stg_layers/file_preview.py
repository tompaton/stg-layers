from operator import itemgetter

from rich.text import Text
from textual.binding import Binding

from stg_layers.diff_preview import DiffTextArea
from stg_layers.models import FileChange, Patch


class FilePreview(DiffTextArea):
    """Read-only changes to one path across patches and local changes."""

    BINDINGS = [Binding("f", "toggle_file_view", "Patch view", priority=True)]

    def show_file(
        self,
        path: str,
        patches: tuple[Patch, ...],
        staged: tuple[FileChange, ...],
        unstaged: tuple[FileChange, ...],
    ) -> None:
        layers = [
            *((f"Patch: {patch.name}", patch.files) for patch in patches),
            ("Staged changes", staged),
            ("Unstaged changes", unstaged),
        ]
        hunks: list[tuple[int, str]] = []
        metadata_sections = []
        for layer, files in layers:
            for file in files:
                if file.path != path:
                    continue
                header = f"{layer}\n"
                if file.hunks:
                    hunks.extend(
                        (hunk.target_start, header + hunk.diff_text.rstrip("\n"))
                        for hunk in file.hunks
                    )
                else:
                    metadata_sections.append(
                        header + (file.diff_text.rstrip("\n") or "No text diff available.")
                    )
        # The stable sort preserves oldest-to-newest layer order for ties.
        sections = [section for _, section in sorted(hunks, key=itemgetter(0))]
        sections.extend(metadata_sections)
        text = "\n\n".join(sections) or "No changes to this file."
        if text != self.text:
            self.load_text(text)

    def get_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        if line.plain.startswith("Patch: ") or line.plain in ("Staged changes", "Unstaged changes"):
            line.stylize("bold cyan")
        return line
