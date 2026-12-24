"""CSV cells that spreadsheet programs open as text.

Excel, LibreOffice and Google Sheets run a cell that starts with ``=``,
``+``, ``-`` or ``@`` as a formula, and some treat a leading TAB or CR the
same way. Recipient data can hold such text (``=1+1@example.org`` is a valid
address), so files meant for a spreadsheet put ``'`` before it, which the
programs hide and read as "this is text". A cell that already starts with
``'`` gets a second one, so :func:`unguard` gives back exactly what
:func:`guard` was given.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from ._files import write_private

_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "'")


def guard(value: object) -> str:
    """The cell text for ``value``: ``""`` for None, else its text, after ``'`` if it starts with = + - @ TAB CR '."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_TRIGGERS) else text


def unguard(text: str) -> str:
    """The value :func:`guard` was given: ``text`` without one leading ``'``."""
    return text[1:] if text.startswith("'") else text


def write_table(path: str | Path, columns: Sequence[str], rows: Iterable[Mapping[str, object]]) -> None:
    """Write rows as CSV in UTF-8 with the mark that makes Excel read it as such."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(columns)
    writer.writerows([guard(row.get(name)) for name in columns] for row in rows)
    write_private(Path(path), buffer.getvalue().encode("utf-8-sig"))
