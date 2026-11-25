from rich.text import Text
from textual.binding import Binding

from stg_layers.diff_preview import DiffTextArea
from stg_layers.models import Patch


class FilePreview(DiffTextArea):
    """Read-only changes to one path across the patch stack."""

    BINDINGS = [Binding("f", "toggle_file_view", "Patch view", priority=True)]

    def show_file(self, path: str, patches: tuple[Patch, ...]) -> None:
        sections = []
        for patch in patches:
            for file in patch.files:
                if file.path != path:
                    continue
                header = f"Patch: {patch.name}\n"
                if file.hunks:
                    sections.extend(header + hunk.diff_text.rstrip("\n") for hunk in file.hunks)
                else:
                    sections.append(
                        header + (file.diff_text.rstrip("\n") or "No text diff available.")
                    )
        text = "\n\n".join(sections) or "No patches in the stack change this file."
        if text != self.text:
            self.load_text(text)

    def get_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        if line.plain.startswith("Patch: "):
            line.stylize("bold cyan")
        return line
