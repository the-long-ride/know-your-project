import asyncio
from collections.abc import Iterable, Iterator
from io import BytesIO
from typing import Any

from openpyxl import load_workbook  # type: ignore[import-untyped]

from know_your_project.extraction.converters import DocumentConversionError

# Untrusted sheets can declare a huge dimension (one stray cell at XFD1048576), and openpyxl
# then pads every row out to it. Bound the scan so a conversion cannot run away; to_thread
# work cannot be cancelled once started.
_MAX_SCAN_ROWS = 10_000
_MAX_COLUMNS = 100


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
        scanned = 0

        def rows() -> Iterator[tuple[object, ...]]:
            nonlocal scanned
            # Fully blank rows (often just styled cells) carry nothing, so they are skipped.
            for row in sheet.iter_rows(
                max_row=_MAX_SCAN_ROWS, max_col=_MAX_COLUMNS, values_only=True
            ):
                scanned += 1
                if not all(map(_is_blank, row)):
                    yield row

        source = rows()
        header = next(source, None)
        if header is None:
            return f"{heading}\n\n(empty sheet)"
        body: list[tuple[object, ...]] = []
        hidden = 0
        for row in source:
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
        if scanned >= _MAX_SCAN_ROWS:
            # The scan stopped early, so there is no exact count of what was left out.
            lines.append("\n(more rows not shown)")
        elif hidden:
            lines.append(f"\n({hidden} more rows not shown)")
        return f"{heading}\n\n" + "\n".join(lines)
