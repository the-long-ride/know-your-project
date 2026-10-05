import asyncio
from io import BytesIO

import pytest
from openpyxl import Workbook

from know_your_project.extraction.converters import DocumentConversionError
from know_your_project.extraction.converters.spreadsheet import SpreadsheetConverter


def _xlsx(workbook: Workbook) -> bytes:
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def test_sheets_render_as_markdown_tables() -> None:
    workbook = Workbook()
    budget = workbook.active
    assert budget is not None
    budget.title = "Budget"
    budget.append(["Item", "Cost"])
    budget.append(["Rent", 1000])
    budget.append(["Power", 250])
    workbook.create_sheet("Notes").append(["Topic"])

    text = await SpreadsheetConverter(max_rows_per_sheet=100).convert(_xlsx(workbook), "b.xlsx")

    assert "## Budget" in text
    assert "| Item | Cost |" in text
    assert "| Rent | 1000 |" in text
    assert "| Power | 250 |" in text
    assert "## Notes" in text


async def test_rows_beyond_cap_are_noted() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Id"])
    for index in range(5):
        sheet.append([f"row{index}"])

    text = await SpreadsheetConverter(max_rows_per_sheet=2).convert(_xlsx(workbook), "b.xlsx")

    assert "| row0 |" in text
    assert "| row1 |" in text
    assert "| row2 |" not in text
    assert text.count("| row") == 2
    assert "(3 more rows not shown)" in text


async def test_uncalculated_formula_shows_the_formula_and_empty_cells_stay_blank() -> None:
    # A workbook written by a library has no cached results, so without the formula
    # such a cell would read as blank.
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["A", "B", "C"])
    sheet.append([1, None, "=A1*2"])

    text = await SpreadsheetConverter(max_rows_per_sheet=10).convert(_xlsx(workbook), "b.xlsx")

    assert "None" not in text
    assert "| 1 |  | =A1*2 |" in text


async def test_hidden_sheets_are_left_out() -> None:
    workbook = Workbook()
    shown = workbook.active
    assert shown is not None
    shown.title = "Public"
    shown.append(["Topic"])
    secret = workbook.create_sheet("Lookup")
    secret.append(["Internal"])
    secret.sheet_state = "hidden"

    text = await SpreadsheetConverter(max_rows_per_sheet=10).convert(_xlsx(workbook), "b.xlsx")

    assert "## Public" in text
    assert "Lookup" not in text
    assert "Internal" not in text


async def test_workbook_that_unpacks_too_large_is_rejected() -> None:
    workbook = Workbook()
    workbook.active.append(["x"])  # type: ignore[union-attr]
    converter = SpreadsheetConverter(max_rows_per_sheet=10, max_unpacked_bytes=10)

    with pytest.raises(DocumentConversionError, match="too large"):
        await converter.convert(_xlsx(workbook), "b.xlsx")


async def test_empty_sheet_is_noted() -> None:
    workbook = Workbook()

    text = await SpreadsheetConverter(max_rows_per_sheet=10).convert(_xlsx(workbook), "b.xlsx")

    assert "(empty sheet)" in text


async def test_pipe_and_newline_in_cells_are_escaped() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Value"])
    sheet.append(["a|b\nc"])

    text = await SpreadsheetConverter(max_rows_per_sheet=10).convert(_xlsx(workbook), "b.xlsx")

    assert "a\\|b c" in text


async def test_corrupt_workbook_raises_conversion_error() -> None:
    with pytest.raises(DocumentConversionError):
        await SpreadsheetConverter(max_rows_per_sheet=10).convert(b"not a zip", "b.xlsx")


async def test_far_away_cell_does_not_make_scan_unbounded() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Item", "Cost"])
    for index in range(5):
        sheet.append([f"row{index}", index])
    # A stray cell in the far corner makes the declared dimension huge.
    sheet["XFD1048576"] = "x"

    text = await asyncio.wait_for(
        SpreadsheetConverter(max_rows_per_sheet=2).convert(_xlsx(workbook), "b.xlsx"),
        timeout=30,
    )

    assert "| Item | Cost |" in text
    assert "| row0 | 0 |" in text
    assert "| row1 | 1 |" in text
    assert "| row2 |" not in text
    assert "more rows not shown" in text
