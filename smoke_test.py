"""Smoke test: start the app, check the preview, simulate typing and saving."""

import asyncio
from pathlib import Path

from textual.widgets import Markdown, TextArea

from note_tui import NoteApp


async def check_image_ratio(note: Path) -> None:
    """The image keeps its aspect ratio in narrow and wide windows."""
    from textual_image._terminal import get_cell_size

    cell = get_cell_size()
    for columns in (70, 95, 132, 200):
        app = NoteApp(note)
        async with app.run_test(size=(columns, 45)) as pilot:
            await pilot.pause(1.0)
            size = app.query(".note-image").first().size
            ratio = (size.width * cell.width) / (size.height * cell.height)
            assert abs(ratio - 960 / 600) < 0.15, f"image distorted at {columns} columns: {ratio:.2f}"
            assert size.height <= 18, f"image too high at {columns} columns: {size.height}"


async def main() -> None:
    note = Path(__file__).parent / "examples" / "example.md"
    await check_image_ratio(note)
    app = NoteApp(note)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause(1.0)

        md_widgets = app.query(Markdown)
        assert md_widgets, "preview contains no Markdown widgets"

        images = [w for w in app.query("#preview *") if "note-image" in w.classes]
        assert images, "preview contains no image widget"
        assert app.query(".image-caption"), "image caption missing in the preview"

        # Same gray hierarchy in the preview as in the PDF
        from textual.widgets._markdown import MarkdownH1, MarkdownH2
        assert app.query(MarkdownH1).first().styles.color.hex.lower() == "#262626"
        assert app.query(MarkdownH2).first().styles.color.hex.lower() == "#404040"

        editor = app.query_one("#editor", TextArea)
        editor.insert("\n\nNew test paragraph.\n")
        await pilot.pause(1.0)
        assert app.dirty, "editor change was not marked as dirty"

        app.action_insert_table()
        header_row = editor.cursor_location[0]
        assert editor.document.get_line(header_row).startswith("|"), "table skeleton missing"
        await pilot.pause(1.0)

        app.action_toggle_preview()
        assert app.query_one("#preview").has_class("hidden")
        app.action_toggle_preview()
        assert not app.query_one("#preview").can_focus, "preview must not take focus"

        from textual.widgets import Footer
        footer = app.query_one(Footer)
        assert footer.styles.scrollbar_size_horizontal == 0, "footer scrollbar would hide the shortcuts"

        # Grow and shrink tables: put the cursor into the inserted table
        editor.move_cursor((header_row + 2, 2))
        before_lines = editor.document.line_count
        app.action_add_table_row()
        assert editor.document.line_count == before_lines + 1, "row was not added"

        header_before = editor.document.get_line(header_row).count("|")
        editor.move_cursor((header_row + 2, 2))
        app.action_add_table_column()
        assert editor.document.get_line(header_row).count("|") == header_before + 1, "column was not added"
        app.action_remove_table_column()
        assert editor.document.get_line(header_row).count("|") == header_before, "column was not removed"
        rows_before = editor.document.line_count
        app.action_remove_table_row()
        assert editor.document.line_count == rows_before - 1, "row was not removed"

        # Outside a table: warning only, no change
        editor.move_cursor((0, 0))
        text_before = editor.text
        app.action_add_table_row()
        assert editor.text == text_before, "action outside the table changed the text"

        # Image drop via paste event: a path on a template line becomes a link
        img = (Path(__file__).parent / "examples" / "diagram.png").resolve()
        escaped = str(img).replace(" ", "\\ ")
        editor.load_text("![Description](image.png)")
        assert app.handle_image_drop(editor, escaped), "image path was not recognized as a drop"
        row = editor.cursor_location[0]
        line = editor.document.get_line(row)
        assert line == "![diagram](diagram.png)", f"unexpected line: {line!r}"

        # Not an image path: the regular paste stays in charge
        assert not app.handle_image_drop(editor, "just some text")

        # Drop that arrives as keyboard input: auto-link on the cursor line
        editor.load_text("Note on this: " + escaped)
        editor.move_cursor((0, 5))
        app._auto_link_images(editor)
        line = editor.document.get_line(0)
        assert line == "Note on this: ![diagram](diagram.png)", f"unexpected: {line!r}"
        assert editor.selected_text == "diagram", "title is not selected after auto-link"

        # ... and on a template line it replaces the placeholder completely
        editor.load_text("![Description](image.png)" + escaped)
        editor.move_cursor((0, 0))
        app._auto_link_images(editor)
        line = editor.document.get_line(0)
        assert line == "![diagram](diagram.png)", f"unexpected: {line!r}"

        # Direct linking (file dialog): separate line below the text
        editor.load_text("Text before")
        editor.move_cursor((0, 11))
        app._insert_image_link(editor, img)
        line = editor.document.get_line(1)
        assert line == "![diagram](diagram.png)", f"unexpected: {line!r}"

        # Live auto-format: an untidy table gets aligned
        editor.load_text("| Column 1 | Hello |Hello   |\n|----------|---|---|\n|  | test | test |")
        editor.move_cursor((2, 3))
        app._format_table(editor)
        lines2 = editor.text.splitlines()
        assert lines2[0] == "| Column 1 | Hello | Hello |", lines2[0]
        assert lines2[1] == "|----------|-------|-------|", lines2[1]
        assert lines2[2] == "|          | test  | test  |", lines2[2]
        assert editor.cursor_location == (2, 2), editor.cursor_location

        # Undo/redo with Ctrl+Z / Ctrl+Y
        editor.load_text("abc")
        editor.move_cursor((0, 3))
        await pilot.press("x")
        assert editor.text == "abcx"
        await pilot.press("ctrl+z")
        assert editor.text == "abc", "Ctrl+Z did not undo"
        await pilot.press("ctrl+y")
        assert editor.text == "abcx", "Ctrl+Y did not redo"

        # Extra blank lines become visible spacing
        editor.load_text("one\n\n\n\ntwo")
        await pilot.pause(1.2)
        spacers = list(app.query(".spacer"))
        assert spacers, "no spacer for extra blank lines in the preview"
        assert int(spacers[0].styles.height.value) == 2, spacers[0].styles.height
        md_out = app._md_for_export("one\n\n\n\ntwo")
        assert "<br><br>" in md_out, f"blank lines not kept in the export: {md_out!r}"

        # A table right below text must still become a table in the PDF export
        import markdown as md_lib
        html = md_lib.markdown(
            app._md_for_export("hello test\n| wtf |  |\n|-----|-----|\n| a |  |\nafterwards"),
            extensions=["tables", "fenced_code"],
        )
        assert "<table>" in html, f"table not recognized: {html!r}"
        assert "afterwards" in html and "|" not in html.replace("<table>", ""), html

        # Bullets in tables: "- " at the start of a cell becomes "• "
        editor.load_text("| a | b |\n|---|---|\n| - Test | x |")
        editor.move_cursor((2, 3))
        app._format_table(editor)
        assert "• Test" in editor.document.get_line(2), editor.document.get_line(2)

        # A "- " just typed (cursor behind it) survives the auto-format
        editor.load_text("| a | b |\n|---|---|\n| -  | x |")
        editor.move_cursor((2, 4))
        app._format_table(editor)
        line = editor.document.get_line(2)
        _, col2 = editor.cursor_location
        assert line[col2 - 2:col2] == "• ", (line, col2)

        # PDF export (only if a Chromium browser is available)
        from note_tui import find_chrome
        if find_chrome():
            editor.load_text(note.read_text(encoding="utf-8"))
            await app._export_pdf(open_after=False)
            pdf = note.with_suffix(".pdf")
            assert pdf.is_file() and pdf.stat().st_size > 1000, "PDF was not created"
            data = pdf.read_bytes()
            pages = data.count(b"/Type /Page") - data.count(b"/Type /Pages")
            assert pages == 1, f"the example note should fit on one PDF page, has {pages}"
            pdf.unlink()

        # Save & quit must not crash the worker
        editor.load_text(note.read_text(encoding="utf-8"))
        assert app.dirty
        app.action_quit_save()
        await pilot.pause(0.3)

    print("OK: editor, preview, table shortcuts, auto-format and image drop work")


asyncio.run(main())
