"""Reading recipients from an Excel workbook, with openpyxl (the ``xlsx`` extra)."""

from __future__ import annotations

import importlib
import io
import re
from datetime import datetime, time
from typing import Any

from .data import DataError, _header_names, _Records


def read_workbook(data: bytes, label: str, sheet: str | None) -> _Records:
    """The rows of one sheet, below its first row that is not empty.

    Values are written as Excel shows them where that matters: whole numbers
    without ``.0``, zeros in front when the cell's format adds them, and
    dates as ``2026-03-01``.
    """
    try:
        openpyxl = importlib.import_module("openpyxl")
    except ImportError:
        raise DataError(
            f'{label}: reading Excel files needs the xlsx extra: pip install "email-merge-tool[xlsx]"; '
            "or save the sheet as CSV UTF-8"
        ) from None
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    except Exception as exc:  # noqa: BLE001 - it raises zipfile, XML, key and value errors on files it cannot read
        reason = "it is password-protected or in the old .xls format" if data.startswith(b"\xd0\xcf\x11\xe0") else exc
        raise DataError(f"{label} cannot be read as an Excel workbook: {reason}") from None
    names = [page.title for page in book.worksheets]
    if not names:
        raise DataError(f"{label}: the workbook has no sheet of cells")
    if sheet is not None and sheet not in names:
        raise DataError(f"{label}: no sheet {sheet!r}; the sheets are {', '.join(names)}")
    page = book[sheet or names[0]]
    records = _Records()
    if sheet is None and len(names) > 1:
        records.notes.append(
            f"{label}: read from the first sheet, {names[0]!r}; name another with --sheet (sheet=): "
            + ", ".join(names[1:])
        )
    rows = [
        (number, [_text(cell, f"{label}: cell {cell.coordinate}") for cell in row])
        for number, row in enumerate(page.iter_rows(), start=page.min_row)
        if any(cell.value is not None for cell in row)
    ]
    rows = [(number, cells) for number, cells in rows if any(cell.strip() for cell in cells)]
    if not rows:
        raise DataError(f"{label}: sheet {page.title!r} is empty")
    width = max(at for _, cells in rows for at, cell in enumerate(cells, start=1) if cell.strip())
    header = _header_names(rows[0][1][:width], label)
    hidden = 0
    for number, cells in rows[1:]:
        records.append(dict(zip(header, cells[:width], strict=True)))
        records.lines.append(number)
        hidden += number in page.row_dimensions and bool(page.row_dimensions[number].hidden)
    if hidden:
        records.notes.append(
            f"{label}: {hidden} hidden row(s), such as those a filter hides, are included; delete them or use "
            "--where (where=) to leave them out"
        )
    return records


def _text(cell: Any, where: str) -> str:
    value = cell.value
    if value is None:
        return ""
    if cell.data_type == "e":
        raise DataError(f"{where} holds the error {value}; correct the formula")
    if isinstance(value, bool):
        return str(value).upper()
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(" ", "seconds")
    if isinstance(value, (int, float)):
        text = str(int(value)) if value == int(value) and abs(value) < 1e15 else format(value, ".15g")
        zeros = re.fullmatch(r"0+", cell.number_format or "")  # a format such as 00000 for postal codes
        return text.zfill(len(zeros.group())) if zeros and text.isdigit() else text
    return str(value)
