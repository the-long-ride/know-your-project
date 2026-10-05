import asyncio
import zipfile
from collections.abc import Iterable, Iterator
from io import BytesIO
from typing import Any

from openpyxl import load_workbook  # type: ignore[import-untyped]

from know_your_project.extraction.converters import DocumentConversionError
from know_your_project.extraction.converters.suffixes import SPREADSHEET_SUFFIXES

# Untrusted sheets can declare a huge dimension (one stray cell at XFD1048576), and openpyxl
# then pads every row out to it. Bound the scan so a conversion cannot run away; to_thread
# work cannot be cancelled once started.
_MAX_SCAN_ROWS = 10_000
_MAX_COLUMNS = 100
_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024


def _is_blank(value: object) -> bool:
    return value is None or not str(value).strip()


def _with_formula(cached: object, formula: object) -> object:
    # No cached result and a formula there: show the formula rather than a blank cell.
    if cached is None and isinstance(formula, str) and formula.startswith("="):
        return formula
    return cached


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
    suffixes = SPREADSHEET_SUFFIXES

    def __init__(
        self, *, max_rows_per_sheet: int, max_unpacked_bytes: int = _MAX_UNCOMPRESSED_BYTES
    ) -> None:
        self._max_rows = max_rows_per_sheet
        self._max_unpacked_bytes = max_unpacked_bytes

    async def convert(self, data: bytes, name: str) -> str:
        try:
            return await asyncio.to_thread(self._convert, data)
        except Exception as error:  # openpyxl and zipfile raise many unrelated types
            raise DocumentConversionError(f"Cannot read spreadsheet {name!r}: {error}") from error

    def _convert(self, data: bytes) -> str:
        # The size limit on the download is on the compressed file; a zip bomb is small
        # until it is read.
        with zipfile.ZipFile(BytesIO(data)) as archive:
            if sum(info.file_size for info in archive.infolist()) > self._max_unpacked_bytes:
                raise DocumentConversionError("Spreadsheet is too large once unpacked")
        # Cached results, and the formulas for cells that have none: a workbook written
        # by a library, not by Excel, has formulas that were never calculated.
        cached = load_workbook(BytesIO(data), read_only=True, data_only=True)
        formulas = load_workbook(BytesIO(data), read_only=True, data_only=False)
        try:
            # Hidden sheets are often lookup tables or leftovers the author never meant
            # to publish.
            names = [sheet.title for sheet in cached.worksheets if sheet.sheet_state == "visible"]
            if not names:
                return "(no visible sheets)"
            return "\n\n".join(self._sheet(cached[name], formulas[name]) for name in names)
        finally:
            cached.close()
            formulas.close()

    def _sheet(self, sheet: Any, formula_sheet: Any) -> str:
        heading = f"## {sheet.title}"
        scanned = 0

        def rows() -> Iterator[tuple[object, ...]]:
            nonlocal scanned
            limits = {"max_row": _MAX_SCAN_ROWS, "max_col": _MAX_COLUMNS, "values_only": True}
            pairs = zip(sheet.iter_rows(**limits), formula_sheet.iter_rows(**limits), strict=False)
            # Fully blank rows (often just styled cells) carry nothing, so they are skipped.
            for cached_row, formula_row in pairs:
                scanned += 1
                row = tuple(_with_formula(value, formula) for value, formula in zip(
                    cached_row, formula_row, strict=False
                ))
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
