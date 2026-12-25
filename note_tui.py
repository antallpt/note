#!/usr/bin/env python3
"""note – Markdown notes in the terminal.

Editor on the left (regular navigation, no vim), live preview on the right
with rendered tables and images.

Usage:  note [file]   – .md is appended if there is no extension,
                        the file is created if it does not exist.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import quote

from rich.style import Style
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.geometry import Size
from textual.theme import Theme
from textual.widgets import Footer, Header, Markdown, Static, TextArea
from textual.widgets.text_area import Selection, TextAreaTheme

def _import_image_widget():
    """Import textual-image, without terminal queries on Apple Terminal.

    On import, textual-image sends Sixel and Kitty graphics queries to the
    terminal. Apple Terminal does not understand them and prints the Kitty
    query as text ('Gi=…'), which stays in the scrollback after quitting.
    Apple Terminal has no graphics protocol anyway, so the queries are
    swallowed there and rendering falls back to half cells.
    """
    # Never print textual-image warnings (such as the cell size fallback) to
    # stderr: they would show up in the scrollback after quitting.
    ti_logger = logging.getLogger("textual_image")
    ti_logger.addHandler(logging.NullHandler())
    ti_logger.propagate = False

    if (
        os.environ.get("TERM_PROGRAM") == "Apple_Terminal"
        and sys.__stdout__ is not None
        and sys.__stdout__.isatty()
    ):

        class _QuietTTY(io.TextIOBase):
            """Swallows writes (escape queries) but passes on the real terminal
            descriptor, so that ioctl queries such as the cell size still work."""

            def __init__(self, fd: int) -> None:
                self._fd = fd

            def write(self, s: str) -> int:
                return len(s)

            def flush(self) -> None:
                return None

            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return self._fd

        real_stdout = sys.__stdout__
        sys.__stdout__ = _QuietTTY(real_stdout.fileno())
        try:
            from textual_image.renderable import Image as renderable
            from textual_image.widget import Image as widget
        finally:
            sys.__stdout__ = real_stdout
        return renderable, widget
    from textual_image.renderable import Image as renderable
    from textual_image.widget import Image as widget
    return renderable, widget


try:
    _ImageRenderable, Image = _import_image_widget()
except Exception:
    Image = None

if Image is not None:

    class NoteImage(Image, Renderable=_ImageRenderable):
        """Preview image; a click opens the file in full quality.

        At most MAX_ROWS high. In a narrow preview it gets smaller as a whole
        instead of being squeezed, so the aspect ratio is kept.
        """

        MAX_ROWS = 18

        def __init__(self, path: Path) -> None:
            super().__init__(str(path))
            self._img_path = path
            self.tooltip = "Click to open the image in full quality"

        def get_content_width(self, container: Size, viewport: Size) -> int:
            box = Size(container.width, self.MAX_ROWS)
            return super().get_content_width(box, viewport)

        def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
            box = Size(container.width, self.MAX_ROWS)
            return super().get_content_height(box, viewport, width)

        def on_click(self, event: events.Click) -> None:
            if sys.platform == "win32":
                os.startfile(str(self._img_path))
            else:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(self._img_path)])

else:
    NoteImage = None

# A line that consists of an image link only: ![title](path)
# Spaces in the path are allowed, optionally in <angle brackets>.
IMAGE_LINE = re.compile(r"^\s*!\[([^\]]*)\]\(<?([^)>]+)>?\)\s*$")
IMAGE_LINK = re.compile(r"^(\s*)!\[([^\]]*)\]\([^)]*\)\s*$")
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
SEP_CELL = re.compile(r":?-+:?")

# Formats that PIL/textual-image can render reliably
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

# A bare image path in the text, e.g. typed by drag & drop from Finder.
# Apple Terminal escapes spaces and similar characters with a backslash.
BARE_IMAGE_PATH = re.compile(
    r"(?:\\.|[^\s|()\[\]<>])+\.(?:png|jpe?g|gif|webp|bmp)", re.IGNORECASE
)
MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

LIGHT_THEME = Theme(
    name="note-light",
    primary="#5a5a5a",
    secondary="#7a7a7a",
    accent="#3a3a3a",
    foreground="#1f1f1f",
    background="#f5f5f5",
    surface="#ffffff",
    panel="#ececec",
    success="#4a4a4a",
    warning="#6a6a6a",
    error="#8b3a3a",
    dark=False,
)

EDITOR_THEME = TextAreaTheme(
    name="note-light",
    base_style=Style(color="#1f1f1f", bgcolor="#ffffff"),
    gutter_style=Style(color="#b5b5b5", bgcolor="#f5f5f5"),
    cursor_style=Style(color="#ffffff", bgcolor="#1f1f1f"),
    cursor_line_style=Style(bgcolor="#f2f2f2"),
    cursor_line_gutter_style=Style(color="#8a8a8a", bgcolor="#f2f2f2"),
    selection_style=Style(bgcolor="#dcdcdc"),
    bracket_matching_style=Style(bgcolor="#e4e4e4", bold=True),
    syntax_styles={
        "heading": Style(color="#262626", bold=True),
        "bold": Style(color="#1f1f1f", bold=True),
        "italic": Style(color="#1f1f1f", italic=True),
        "link": Style(color="#4a4a4a", underline=True),
        "inline_code": Style(color="#333333", bgcolor="#efefef"),
        "punctuation.special": Style(color="#7a7a7a"),
        "punctuation.delimiter": Style(color="#7a7a7a"),
        "punctuation.bracket": Style(color="#7a7a7a"),
        "string": Style(color="#4a4a4a"),
        "comment": Style(color="#7a7a7a", italic=True),
    },
)

TABLE_SNIPPET = (
    "\n|     |     |\n"
    "|-----|-----|\n"
    "|     |     |\n"
)

def find_chrome() -> str | None:
    """Find a Chromium-based browser for the PDF export: macOS bundles,
    Windows install paths (Edge is preinstalled) and the PATH (Linux)."""
    candidates = [
        # macOS
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        # Windows
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    for name in (
        "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
        "brave-browser", "microsoft-edge", "msedge", "chrome",
    ):
        found = shutil.which(name)
        if found:
            return found
    return None

# Gray palette based on the Tailwind "Neutral" scale (pure gray, no blue tint).
# Hierarchy: title dark gray (#262626), graded subheadings, body text light
# gray (#737373), table header as an intermediate step (#525252).
# Contrast on white (WCAG): H1 15.1:1 · H2 10.4:1 · H3 7.8:1 · text 4.7:1 (AA).
HTML_TEMPLATE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title><style>
@page {{ margin: 1.5cm; }}
body {{ font-family: -apple-system, 'Helvetica Neue', sans-serif; color: #737373;
       max-width: 720px; margin: 0 auto; line-height: 1.5; font-size: 11pt; }}
h1 {{ font-size: 1.5em; text-align: center; color: #262626; }}
h2 {{ font-size: 1.25em; color: #404040; }}
h3 {{ font-size: 1.1em; color: #525252; }}
h1, h2, h3 {{ margin: 0.8em 0 0.35em; break-after: avoid; }}
p {{ margin: 0.4em 0; }}
strong {{ color: #262626; }}
a {{ color: #525252; }}
li::marker {{ color: #a3a3a3; }}
table {{ border-collapse: collapse; margin: 0.7em 0; break-inside: avoid; }}
th, td {{ border: 1px solid #d4d4d4; padding: 0.3em 0.6em; text-align: left; }}
th {{ background: #f5f5f5; color: #525252; }}
tr:nth-child(even) td {{ background: #fafafa; }}
img {{ max-width: 100%; max-height: 10cm; width: auto; height: auto;
      display: block; margin: 0.5em 0; break-inside: avoid; }}
code {{ background: #f5f5f5; color: #404040; padding: 0.1em 0.3em; border-radius: 3px; }}
pre {{ break-inside: avoid; }}
pre code {{ display: block; padding: 0.8em; overflow-x: auto; }}
blockquote {{ border-left: 3px solid #d4d4d4; margin-left: 0; padding-left: 1em;
             color: #737373; font-style: italic; }}
hr {{ border: none; border-top: 1px solid #e5e5e5; margin: 1em 0; }}
</style></head><body>
{body}
</body></html>
"""


class NoteEditor(TextArea):
    """TextArea that inserts dropped image files as Markdown links."""

    async def _on_paste(self, event: events.Paste) -> None:
        app = self.app
        if isinstance(app, NoteApp) and app.handle_image_drop(self, event.text):
            event.stop()
            return
        await super()._on_paste(event)


class NoteApp(App):
    CSS = """
    * {
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 1;
        scrollbar-color: #c4c4c4;
        scrollbar-color-hover: #a4a4a4;
        scrollbar-color-active: #848484;
        scrollbar-background: $surface;
        scrollbar-background-hover: $surface;
        scrollbar-background-active: $surface;
        scrollbar-corner-color: $surface;
    }
    #panes {
        border: solid #7a7a7a;
        background: $surface;
    }
    #editor {
        width: 1fr;
        border: none;
        background: $surface;
    }
    #editor:focus {
        border: none;
    }
    #preview {
        width: 1fr;
        background: $surface;
        border-left: solid #7a7a7a;
        padding: 0 1;
    }
    #preview.hidden {
        display: none;
    }
    #preview Markdown {
        margin: 0;
        padding: 0;
        color: #737373;
    }
    /* Same gray hierarchy as the PDF: dark title, light text, table header in between */
    MarkdownH1 { color: #262626; }
    MarkdownH2 { color: #404040; }
    MarkdownH3 { color: #525252; }
    MarkdownTableContent > .header { color: #525252; }
    MarkdownBullet { color: #a3a3a3; }
    Footer {
        scrollbar-size: 0 0;
    }
    Toast {
        width: auto;
        min-width: 20;
        max-width: 50%;
        padding: 0 1;
        margin: 0 1 0 0;
        background: $surface;
        color: $foreground;
        border: solid #7a7a7a;
    }
    Toast.-information, Toast.-warning, Toast.-error {
        border: solid #7a7a7a;
    }
    .note-image {
        height: auto;
        width: auto;
        margin: 1 0 0 0;
    }
    .image-caption {
        color: #a3a3a3;
        text-style: italic;
        margin: 0 0 1 0;
    }
    """

    # super+X is the Cmd key. It only works in terminals that pass Cmd through
    # (Ghostty, kitty, WezTerm); Apple Terminal keeps Cmd for itself.
    BINDINGS = [
        Binding("ctrl+s,super+s", "save", "Save"),
        Binding("ctrl+r,super+r", "toggle_preview", "Preview"),
        Binding("ctrl+t,super+t", "insert_table", "Table"),
        Binding("ctrl+n,super+n", "add_table_row", "+Row"),
        Binding("ctrl+o,super+o", "remove_table_row", "−Row"),
        Binding("ctrl+b,super+b", "add_table_column", "+Column"),
        Binding("ctrl+f,super+f", "remove_table_column", "−Column"),
        Binding("ctrl+g,super+g", "insert_image", "Image"),
        Binding("ctrl+l,super+l", "toggle_pdf", "PDF"),
        Binding("ctrl+q,super+q", "quit_save", "Quit"),
    ]

    def __init__(self, note_path: Path) -> None:
        super().__init__()
        self.note_path = note_path
        self.dirty = False
        self.pdf_live = False
        self._picking = False

    # ---------- Layout ----------

    def compose(self) -> ComposeResult:
        text = ""
        if self.note_path.exists():
            text = self.note_path.read_text(encoding="utf-8")
        editor = NoteEditor.code_editor(text, id="editor", soft_wrap=True)
        try:
            editor.language = "markdown"
        except Exception:
            pass
        # The preview must not take focus, or keyboard input (including
        # drag & drop paths) would not reach the editor.
        preview = VerticalScroll(id="preview")
        preview.can_focus = False
        footer = Footer()
        footer.compact = True
        yield Header()
        with Horizontal(id="panes"):
            yield editor
            yield preview
        yield footer

    def on_mount(self) -> None:
        self.register_theme(LIGHT_THEME)
        self.theme = "note-light"
        editor = self.query_one("#editor", TextArea)
        editor.register_theme(EDITOR_THEME)
        editor.theme = "note-light"
        self._update_title()
        self.run_worker(self._render_preview(), exclusive=True, group="preview")

    # ---------- Preview ----------

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.dirty = True
        self._update_title()
        # Debounce: render only after 0.5s without typing
        if getattr(self, "_timer", None):
            self._timer.stop()
        self._timer = self.set_timer(0.5, self._schedule_render)

    def _schedule_render(self) -> None:
        if not self.is_running:
            return
        editor = self._editor()
        self._auto_link_images(editor)
        self._format_table(editor)
        self.run_worker(self._render_preview(), exclusive=True, group="preview")

    async def _render_preview(self) -> None:
        try:
            preview = self.query_one("#preview", VerticalScroll)
            text = self.query_one("#editor", TextArea).text
            base = self.note_path.parent

            widgets = []
            buffer: list[str] = []

            def flush() -> None:
                if buffer:
                    widgets.append(Markdown("\n".join(buffer)))
                    buffer.clear()

            blank_run = 0
            for line in text.splitlines():
                if not line.strip():
                    blank_run += 1
                    buffer.append("")
                    continue
                if blank_run > 1:
                    # Keep extra blank lines as visible spacing
                    flush()
                    spacer = Static("", classes="spacer")
                    spacer.styles.height = blank_run - 1
                    widgets.append(spacer)
                blank_run = 0
                match = IMAGE_LINE.match(line)
                if match and Image is not None and "://" not in match.group(2):
                    raw = match.group(2).strip().replace("\\ ", " ")
                    img_path = (base / raw).expanduser()
                    if img_path.is_file() and img_path.suffix.lower() in IMAGE_EXTS:
                        flush()
                        image = NoteImage(img_path)
                        image.add_class("note-image")
                        widgets.append(image)
                        title = match.group(1).strip()
                        if title:
                            widgets.append(Static(title, classes="image-caption"))
                        continue
                buffer.append(line)
            flush()

            scroll_y = preview.scroll_y
            await preview.remove_children()
            if widgets:
                await preview.mount(*widgets)
            preview.scroll_to(y=scroll_y, animate=False)
        except Exception:
            # On quit the preview may already be gone: leave quietly
            # instead of crashing with a traceback.
            pass

    # ---------- Actions ----------

    def action_save(self) -> None:
        self._save()
        self._schedule_render()
        if self.pdf_live:
            self.run_worker(self._export_pdf(open_after=False), exclusive=True, group="pdf")
        self.notify(f"Saved: {self.note_path.name}", timeout=2)

    def _save(self) -> None:
        text = self.query_one("#editor", TextArea).text
        self.note_path.parent.mkdir(parents=True, exist_ok=True)
        self.note_path.write_text(text, encoding="utf-8")
        self.dirty = False
        self._update_title()

    def action_toggle_preview(self) -> None:
        self.query_one("#preview").toggle_class("hidden")

    def action_insert_table(self) -> None:
        editor = self._editor()
        row = editor.cursor_location[0]
        editor.insert(TABLE_SNIPPET)
        # Move the cursor to the first cell of the new table
        editor.move_cursor((row + 1, 2))

    def action_insert_image(self) -> None:
        """Open the native file dialog and link the chosen image."""
        if self._picking:
            return
        self.run_worker(self._pick_image(), group="pick")

    @staticmethod
    def _file_dialog_command() -> list[str] | None:
        """Native image file dialog per platform: Finder (macOS),
        zenity/kdialog (Linux), Explorer via PowerShell (Windows)."""
        if sys.platform == "darwin":
            script = (
                'set p to POSIX path of (choose file of type {"public.image"} '
                'with prompt "Choose an image for the note")\n'
                "return p"
            )
            return ["osascript", "-e", script]
        if sys.platform == "win32":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$f = New-Object System.Windows.Forms.OpenFileDialog;"
                "$f.Title = 'Choose an image for the note';"
                "$f.Filter = 'Images|*.png;*.jpg;*.jpeg;*.gif;*.webp;*.bmp';"
                "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.FileName }"
            )
            return ["powershell", "-NoProfile", "-STA", "-Command", ps]
        if shutil.which("zenity"):
            return [
                "zenity", "--file-selection",
                "--title=Choose an image for the note",
                "--file-filter=Images | *.png *.jpg *.jpeg *.gif *.webp *.bmp",
            ]
        if shutil.which("kdialog"):
            return [
                "kdialog", "--getopenfilename", ".",
                "*.png *.jpg *.jpeg *.gif *.webp *.bmp",
            ]
        return None

    async def _pick_image(self) -> None:
        self._picking = True
        try:
            command = self._file_dialog_command()
            if command is None:
                self.notify(
                    "No file dialog available – please install zenity or kdialog",
                    severity="error", timeout=5,
                )
                return
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            self._refocus_terminal()
            selected = out.decode(errors="replace").strip()
            if proc.returncode != 0 or not selected:
                return  # dialog cancelled
            path = Path(selected)
            if path.is_file():
                self._insert_image_link(self._editor(), path)
        finally:
            self._picking = False

    @staticmethod
    def _refocus_terminal() -> None:
        """Bring the terminal back to the front after a dialog."""
        term_apps = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm"}
        app_name = term_apps.get(os.environ.get("TERM_PROGRAM", ""))
        if app_name:
            subprocess.Popen(
                ["osascript", "-e", f'tell application "{app_name}" to activate'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

    # ---------- PDF preview ----------

    def action_toggle_pdf(self) -> None:
        """Toggle the live PDF: write the PDF next to the note and open it in
        the PDF viewer; every save updates it."""
        self.pdf_live = not self.pdf_live
        if self.pdf_live:
            self.notify("PDF preview on – updates on every save", timeout=3)
            self.run_worker(self._export_pdf(open_after=True), exclusive=True, group="pdf")
        else:
            self.notify("PDF preview off", timeout=2)

    def _md_for_export(self, text: str) -> str:
        """Make image paths URL-safe and keep extra blank lines as spacing
        (Markdown would otherwise collapse them into one break)."""
        lines = []
        for line in text.splitlines():
            match = IMAGE_LINE.match(line)
            if match and "://" not in match.group(2):
                raw = self._unescape_path(match.group(2).strip())
                if sys.platform == "win32":
                    raw = raw.replace("\\", "/")
                lines.append(f"![{match.group(1)}]({quote(raw, safe='/:')})")
            else:
                lines.append(line)
        # python-markdown only recognizes tables as separate blocks:
        # add missing blank lines before and after.
        adjusted: list[str] = []
        in_table = False
        for line in lines:
            is_table = bool(TABLE_ROW.match(line))
            if is_table and not in_table and adjusted and adjusted[-1].strip():
                adjusted.append("")
            if not is_table and in_table and line.strip():
                adjusted.append("")
            adjusted.append(line)
            in_table = is_table
        lines = adjusted
        out: list[str] = []
        run = 0
        for line in lines:
            if not line.strip():
                run += 1
                continue
            if run:
                out.append("")
                if run > 1:
                    out.append("<br>" * (run - 1))
                    out.append("")
                run = 0
            out.append(line)
        return "\n".join(out)

    async def _export_pdf(self, open_after: bool) -> None:
        chrome = find_chrome()
        if chrome is None:
            self.pdf_live = False
            self.notify(
                "PDF export needs a Chromium browser (Chrome/Chromium/Edge) – none found",
                severity="error", timeout=5,
            )
            return
        import markdown as md

        body = md.markdown(
            self._md_for_export(self._editor().text),
            extensions=["tables", "fenced_code"],
        )
        html = HTML_TEMPLATE.format(title=self.note_path.stem, body=body)
        html_path = self.note_path.parent / (self.note_path.stem + ".preview.html")
        pdf_path = self.note_path.with_suffix(".pdf")
        html_path.write_text(html, encoding="utf-8")
        try:
            proc = await asyncio.create_subprocess_exec(
                chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer",
                f"--print-to-pdf={pdf_path}", str(html_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        finally:
            html_path.unlink(missing_ok=True)
        if proc.returncode != 0 or not pdf_path.is_file():
            self.notify("PDF export failed", severity="error", timeout=4)
            return
        if open_after:
            self._open_pdf(pdf_path)
        elif (
            self.pdf_live
            and sys.platform == "darwin"
            and not Path("/Applications/Skim.app").exists()
        ):
            # Only Preview.app needs the nudge; Skim, Evince, Okular and
            # others reload changed files on their own.
            self._refresh_preview_app(pdf_path)

    @staticmethod
    def _open_pdf(pdf_path: Path) -> None:
        if sys.platform == "darwin":
            viewer = "Skim" if Path("/Applications/Skim.app").exists() else "Preview"
            subprocess.Popen(["open", "-a", viewer, str(pdf_path)])
        elif sys.platform == "win32":
            os.startfile(str(pdf_path))
        else:
            subprocess.Popen(
                ["xdg-open", str(pdf_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

    @staticmethod
    def _refresh_preview_app(pdf_path: Path) -> None:
        """Preview.app reloads changed PDFs only when it is activated: bring it
        to the front briefly, then give the focus back to the terminal.
        `open -a` activates reliably and needs no automation permission.
        (Skim needs none of this, it reloads changes on its own.)"""
        term = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm"}.get(
            os.environ.get("TERM_PROGRAM", "")
        )
        if term is None:
            return
        pdf = shlex.quote(str(pdf_path))
        subprocess.Popen(
            ["/bin/sh", "-c", f"open -a Preview {pdf}; sleep 0.45; open -a {term}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def _insert_image_link(self, editor: TextArea, path: Path) -> None:
        link = self._link_for(path)
        row, col = editor.cursor_location
        line = editor.document.get_line(row)
        prefix = "" if not line.strip() else "\n"
        editor.insert(f"{prefix}![{path.stem}]({link})")
        if prefix:
            self._select_title(editor, row + 1, 2, path.stem)
        else:
            self._select_title(editor, row, col + 2, path.stem)

    # ---------- Tables ----------

    def _editor(self) -> TextArea:
        return self.query_one("#editor", TextArea)

    def _table_bounds(self, editor: TextArea) -> tuple[int, int] | None:
        doc = editor.document
        row = editor.cursor_location[0]
        if not TABLE_ROW.match(doc.get_line(row)):
            return None
        start = row
        while start > 0 and TABLE_ROW.match(doc.get_line(start - 1)):
            start -= 1
        end = row
        while end < doc.line_count - 1 and TABLE_ROW.match(doc.get_line(end + 1)):
            end += 1
        return start, end

    def _table_or_warn(self, editor: TextArea) -> tuple[int, int] | None:
        bounds = self._table_bounds(editor)
        if bounds is None:
            self.notify("The cursor is not in a table", severity="warning", timeout=3)
        return bounds

    @staticmethod
    def _cells(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    @classmethod
    def _is_separator(cls, line: str) -> bool:
        cells = cls._cells(line)
        return bool(cells) and all(SEP_CELL.fullmatch(c) for c in cells)

    def action_add_table_row(self) -> None:
        editor = self._editor()
        if (bounds := self._table_or_warn(editor)) is None:
            return
        start, end = bounds
        cols = len(self._cells(editor.document.get_line(start)))
        last = editor.document.get_line(end)
        editor.insert("\n|" + "   |" * cols, (end, len(last)))
        self._format_table(editor)

    def action_remove_table_row(self) -> None:
        editor = self._editor()
        if self._table_or_warn(editor) is None:
            return
        doc = editor.document
        row = editor.cursor_location[0]
        if row + 1 < doc.line_count:
            editor.replace("", (row, 0), (row + 1, 0))
        elif row > 0:
            editor.replace("", (row - 1, len(doc.get_line(row - 1))), (row, len(doc.get_line(row))))
        else:
            editor.replace("", (row, 0), (row, len(doc.get_line(row))))

    def _change_table_columns(self, delta: int) -> None:
        editor = self._editor()
        if (bounds := self._table_or_warn(editor)) is None:
            return
        start, end = bounds
        doc = editor.document
        lines = [doc.get_line(i) for i in range(start, end + 1)]
        if delta < 0 and len(self._cells(lines[0])) <= 1:
            self.notify("Only one column left", severity="warning", timeout=3)
            return
        new_lines = []
        for line in lines:
            stripped = line.rstrip()
            if not stripped.endswith("|"):
                stripped += " |"
            if delta > 0:
                stripped += "---|" if self._is_separator(stripped) else "   |"
            else:
                body = stripped[:-1]
                stripped = body[: body.rfind("|") + 1]
            new_lines.append(stripped)
        editor.replace("\n".join(new_lines), (start, 0), (end, len(lines[-1])))
        self._format_table(editor)

    def action_add_table_column(self) -> None:
        self._change_table_columns(1)

    def action_remove_table_column(self) -> None:
        self._change_table_columns(-1)

    @staticmethod
    def _cell_cursor(line: str, col: int) -> tuple[int, int]:
        """Return (cell index, offset in the cell content) for a cursor column."""
        pipes = [i for i, ch in enumerate(line) if ch == "|"]
        if not pipes:
            return 0, 0
        cell = 0
        for n, p in enumerate(pipes):
            if col > p:
                cell = n
        cell = min(cell, len(pipes) - 1)
        inner_start = pipes[cell] + 1
        inner_end = pipes[cell + 1] if cell + 1 < len(pipes) else len(line)
        inner = line[inner_start:inner_end]
        lead = len(inner) - len(inner.lstrip())
        offset = min(max(0, col - inner_start - lead), len(inner.strip()))
        return cell, offset

    def _format_table(self, editor: TextArea) -> None:
        """Align the table under the cursor; the cursor stays in its cell."""
        bounds = self._table_bounds(editor)
        if bounds is None:
            return
        start, end = bounds
        doc = editor.document
        lines = [doc.get_line(i) for i in range(start, end + 1)]
        rows = [self._cells(line) for line in lines]
        seps = [self._is_separator(line) for line in lines]

        # "- " at the start of a cell becomes a bullet: real Markdown lists
        # are not possible inside table cells.
        for r, sep in zip(rows, seps):
            if sep:
                continue
            for i, cell in enumerate(r):
                if cell.startswith("- "):
                    r[i] = "•" + cell[1:]

        # Do not trim spaces just typed before the cursor, or the space of
        # "- " would disappear while typing.
        cursor_row, cursor_col = editor.cursor_location
        cur_rel = cursor_row - start
        cursor_keep = None
        if 0 <= cur_rel < len(lines) and not seps[cur_rel]:
            cur_line = lines[cur_rel]
            pipes = [i for i, ch in enumerate(cur_line) if ch == "|"]
            if pipes:
                cell_idx, _ = self._cell_cursor(cur_line, cursor_col)
                inner_start = pipes[cell_idx] + 1
                inner_end = pipes[cell_idx + 1] if cell_idx + 1 < len(pipes) else len(cur_line)
                inner = cur_line[inner_start:inner_end]
                lead = len(inner) - len(inner.lstrip())
                raw_off = max(0, cursor_col - inner_start - lead)
                if cell_idx < len(rows[cur_rel]):
                    base = rows[cur_rel][cell_idx]
                    keep_len = min(max(len(base), raw_off), max(len(inner) - lead, 0))
                    if keep_len > len(base):
                        kept = inner[lead:lead + keep_len]
                        if kept.startswith("- "):
                            kept = "•" + kept[1:]
                        rows[cur_rel][cell_idx] = kept
                    cursor_keep = (cell_idx, min(raw_off, keep_len))

        ncols = max(len(r) for r in rows)
        widths = [3] * ncols
        for r, sep in zip(rows, seps):
            if sep:
                continue
            for i, cell in enumerate(r):
                widths[i] = max(widths[i], len(cell))
        new_lines = []
        for r, sep in zip(rows, seps):
            if sep:
                cells = []
                for i in range(ncols):
                    spec = r[i] if i < len(r) else "---"
                    left = ":" if spec.startswith(":") else ""
                    right = ":" if spec.endswith(":") and len(spec) > 1 else ""
                    cells.append(left + "-" * (widths[i] + 2 - len(left) - len(right)) + right)
                new_lines.append("|" + "|".join(cells) + "|")
            else:
                cells = [(r[i] if i < len(r) else "").ljust(widths[i]) for i in range(ncols)]
                new_lines.append("| " + " | ".join(cells) + " |")
        if new_lines == lines:
            return
        row, col = editor.cursor_location
        cell, offset = self._cell_cursor(lines[row - start], col)
        if cursor_keep is not None and cursor_keep[0] == cell:
            offset = cursor_keep[1]
        editor.replace("\n".join(new_lines), (start, 0), (end, len(lines[-1])))
        new_line = new_lines[row - start]
        pipes = [i for i, ch in enumerate(new_line) if ch == "|"]
        if pipes:
            cell = min(cell, len(pipes) - 1)
            editor.move_cursor((row, min(pipes[cell] + 2 + offset, len(new_line))))

    def _auto_link_images(self, editor: TextArea) -> None:
        """Turn a bare image path on the cursor line into a Markdown link.

        This also catches drag & drop when the terminal delivers the path as
        keyboard input instead of a paste event.
        """
        row = editor.cursor_location[0]
        line = editor.document.get_line(row)
        link_spans = [m.span() for m in MD_IMAGE.finditer(line)]
        for match in BARE_IMAGE_PATH.finditer(line):
            if any(s <= match.start() < e for s, e in link_spans):
                continue
            raw = self._unescape_path(match.group(0))
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = self.note_path.parent / path
            if not path.is_file():
                continue
            link = self._link_for(path)
            rest = line[: match.start()] + line[match.end():]
            template = re.fullmatch(r"(\s*)!\[([^\]]*)\]\(image\.png\)\s*", rest)
            if template:
                desc = template.group(2)
                if desc in ("", "Description"):
                    desc = path.stem
                new_line = f"{template.group(1)}![{desc}]({link})"
                desc_col = len(template.group(1)) + 2
            else:
                desc = path.stem
                new_line = f"{line[: match.start()]}![{desc}]({link}){line[match.end():]}"
                desc_col = match.start() + 2
            editor.replace(new_line, (row, 0), (row, len(line)))
            self._select_title(editor, row, desc_col, desc)
            return

    # ---------- Image drag & drop ----------

    def on_paste(self, event: events.Paste) -> None:
        """Safety net for a paste or drop that missed the focused editor."""
        editor = self._editor()
        if editor.has_focus:
            return  # NoteEditor has already handled the event
        if not self.handle_image_drop(editor, event.text):
            editor.insert(event.text)
        event.stop()

    def _link_for(self, path: Path) -> str:
        """Markdown link for an image: relative to the note if possible,
        always with forward slashes (on Windows too)."""
        path = path.resolve()
        try:
            link = str(path.relative_to(self.note_path.parent.resolve()))
        except ValueError:
            link = str(path)
        return link.replace(os.sep, "/") if os.sep != "/" else link

    @staticmethod
    def _unescape_path(text: str) -> str:
        """Remove backslash escapes from terminal drops, on Unix only:
        on Windows, backslashes separate path components."""
        if sys.platform == "win32":
            return text
        return re.sub(r"\\(.)", r"\1", text)

    def handle_image_drop(self, editor: TextArea, pasted: str) -> bool:
        """Turn a dropped image file path into a Markdown link.

        Returns False if the text is not a path to an image file, so that the
        regular paste takes over.
        """
        text = pasted.strip()
        if not text:
            return False
        candidate = self._unescape_path(text.splitlines()[0].strip().strip("'\""))
        path = Path(candidate).expanduser()
        if path.suffix.lower() not in IMAGE_EXTS or not path.is_file():
            return False
        link = self._link_for(path)
        row = editor.cursor_location[0]
        line = editor.document.get_line(row)
        match = IMAGE_LINK.match(line)
        if match:
            desc = match.group(2)
            if desc in ("", "Description"):
                desc = path.stem
            editor.replace(f"{match.group(1)}![{desc}]({link})", (row, 0), (row, len(line)))
            self._select_title(editor, row, len(match.group(1)) + 2, desc)
        else:
            row, col = editor.cursor_location
            editor.insert(f"![{path.stem}]({link})")
            self._select_title(editor, row, col + 2, path.stem)
        return True

    @staticmethod
    def _select_title(editor: TextArea, row: int, col: int, title: str) -> None:
        """Select the image title so that it can be overwritten right away."""
        editor.selection = Selection((row, col), (row, col + len(title)))

    def action_quit_save(self) -> None:
        if self.dirty:
            self._save()
        self.exit()

    def _update_title(self) -> None:
        marker = " ●" if self.dirty else ""
        self.title = f"note – {self.note_path.name}{marker}"


def resolve_note_path(arg: str) -> Path:
    path = Path(arg).expanduser()
    if not path.suffix:
        path = path.with_suffix(".md")
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    return path


def default_note() -> str:
    """notes.md, or an existing Notizen.md (the default name before 0.2.0)."""
    if not Path("notes.md").exists() and Path("Notizen.md").exists():
        return "Notizen.md"
    return "notes.md"


def _version() -> str:
    try:
        return version("note-tui")
    except PackageNotFoundError:
        return "dev"


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="note",
        description="Markdown notes in the terminal with live preview and PDF export",
    )
    parser.add_argument(
        "file",
        nargs="?",
        help="note to open; .md is appended if missing, the file is created if needed "
        "(default: notes.md)",
    )
    parser.add_argument("--version", action="version", version=f"note {_version()}")
    args = parser.parse_args()
    NoteApp(resolve_note_path(args.file or default_note())).run()


if __name__ == "__main__":
    main()
