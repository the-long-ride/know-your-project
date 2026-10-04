import asyncio
from collections.abc import Iterable
from io import BytesIO
from typing import Any

from openpyxl import load_workbook  # type: ignore[import-untyped]

from know_your_project.extraction.converters import DocumentConversionError


def _is_blank(value: object) -> bool:
    return value is None or not str(value).strip()


def _cell(value: object) -> str:
    if value is None:
        return ""
    # Pipes would split the cell and newlines would end the table row.
    return str(value).replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _row(cells: Iterable[object], width: int) -> str:
    padded = [_cell(value) for value in cells][:width]
    padded += [""] * (width - len(padded))
    return "| " + " | ".join(padded) + " |"


class SpreadsheetConverter:
    suffixes = (".xlsx",)

    def __init__(self, *, max_rows_per_sheet: int) -> None:
        self._max_rows = max_rows_per_sheet

    async def convert(self, data: bytes, name: str) -> str:
        try:
            return await asyncio.to_thread(self._convert, data)
        except Exception as error:  # openpyxl and zipfile raise many unrelated types
            raise DocumentConversionError(f"Cannot read spreadsheet {name!r}: {error}") from error

    def _convert(self, data: bytes) -> str:
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
        try:
            return "\n\n".join(self._sheet(sheet) for sheet in workbook.worksheets)
        finally:
            workbook.close()

    def _sheet(self, sheet: Any) -> str:
        heading = f"## {sheet.title}"
        # Fully blank rows (often just styled cells) carry nothing, so they are skipped.
        rows = (row for row in sheet.iter_rows(values_only=True) if not all(map(_is_blank, row)))
        header = next(rows, None)
        if header is None:
            return f"{heading}\n\n(empty sheet)"
        body: list[tuple[object, ...]] = []
        hidden = 0
        for row in rows:
            if len(body) < self._max_rows:
                body.append(row)
            else:
                hidden += 1
        # Trailing all-blank columns are layout padding, not content.
        width = max(
            index + 1
            for row in (header, *body)
            for index, value in enumerate(row)
            if not _is_blank(value)
        )
        lines = [_row(header, width), "| " + " | ".join(["---"] * width) + " |"]
        lines += [_row(row, width) for row in body]
        if hidden:
            lines.append(f"\n({hidden} more rows not shown)")
        return f"{heading}\n\n" + "\n".join(lines)
