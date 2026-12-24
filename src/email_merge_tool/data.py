"""Loading recipient data and validating it before anything is sent."""

from __future__ import annotations

import codecs
import csv
import difflib
import functools
import io
import json
import logging
import numbers
import os
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time
from email import policy
from email.errors import NonASCIILocalPartDefect, ObsoleteHeaderDefect
from email.headerregistry import Address
from email.utils import getaddresses
from pathlib import Path
from typing import Any, Literal

from .errors import EmailMergeError

logger = logging.getLogger(__name__)

__all__ = [
    "Issue",
    "DataError",
    "load_recipients",
    "load_address_list",
    "normalize_address",
    "is_valid_address",
    "validate_recipients",
]

Record = dict[str, str]

# Pragmatic syntax check on the parsed address: a local part without spaces
# or quotes, and a domain made of hostname labels (letters and digits in any
# script, inner hyphens) with a non-numeric last label. This catches typos
# ("gmail,com", "ann@x.org|2024", "'ann@x.org'") but cannot tell whether a
# mailbox exists; only delivering to it can.
_LOCAL_PART = re.compile(r"[^\s@\"]+")
_DOMAIN_LABEL = re.compile(r"[^\W_](?:[^\W_]|-)*")

# Longer values are rejected before parsing: the stdlib address parser recurses
# on nested comments and is slow on long quote runs. Real addresses with a
# display name are far shorter.
_MAX_ADDRESS_LENGTH = 512
_MAX_HEADER_LENGTH = 4096

# One field of a CSV row that is an address on its own.
_LONE_ADDRESS = re.compile(r"<?[^\s@,;<>\"]+@[^\s@,;<>\"]+\.[^\s@,;<>\"]+>?")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")

_ADDRESS_LIST_SUFFIXES = {".txt", ".csv", ".tsv", ".json", ".jsonl", ".xlsx", ".xlsm"}


class DataError(EmailMergeError, ValueError):
    """Raised when recipient data cannot be loaded or fails validation.

    ``issues`` holds the errors, and ``warnings`` what else validation found.
    """

    def __init__(self, message: str, issues: Sequence[Issue] = (), warnings: Sequence[Issue] = ()) -> None:
        super().__init__(message)
        self.issues = list(issues)
        self.warnings = list(warnings)


@dataclass(frozen=True)
class Issue:
    """A problem found during validation.

    Attributes:
        row: 1-based data row (header excluded), or ``None`` for dataset-level issues.
        severity: ``"error"`` blocks sending; ``"warning"`` is reported only.
        message: Human-readable description.
        where: What the issue is about when it is not a data row, e.g.
            ``"send log"``; defaults to ``"data"``.
        line: The line of the data file (or row of the spreadsheet) where the
            row starts, when it is known.
    """

    row: int | None
    severity: Literal["error", "warning"]
    message: str
    where: str | None = None
    line: int | None = field(default=None, compare=False)

    def __str__(self) -> str:
        where = f"row {self.row}" if self.row is not None else (self.where or "data")
        if self.row is not None and self.line is not None:
            where += f" (line {self.line})"
        return f"{self.severity}: {where}: {self.message}"


class _Records(list[Record]):
    """Loaded records, with where they came from.

    Attributes:
        folder: The folder of the file they were read from, or None.
        lines: The line (or spreadsheet row) of each record in that file.
        notes: What a reader of the file should know, such as a guessed encoding.
    """

    def __init__(self, records: Iterable[Record] = ()) -> None:
        super().__init__(records)
        self.folder: Path | None = None
        self.lines: list[int] = []
        self.notes: list[str] = []


def _is_missing(value: object) -> bool:
    """None, NaN, or a pandas missing-value marker (``pd.NA``, ``pd.NaT``)."""
    if value is None or type(value).__name__ in {"NAType", "NaTType"}:
        return True
    return isinstance(value, numbers.Real) and bool(value != value)  # NaN, e.g. an empty pandas cell


def _stringify(value: object, where: str) -> str:
    if _is_missing(value):
        return ""
    if isinstance(value, (dict, list, tuple, set, frozenset)) or type(value).__name__ == "ndarray":
        raise DataError(f"{where}: nested values are not supported ({type(value).__name__})")
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            raise DataError(f"{where}: the bytes are not UTF-8 text; decode them first") from None
    return str(value)


def _whole_columns(rows: list[dict[object, object]]) -> None:
    """Undo what a DataFrame does to a column, in place.

    A whole-number column with a missing cell is held as floats (``7.0``),
    and a date column as midnight timestamps; both are written back as
    ``7`` and ``2026-03-01``. Every value of the column must allow it.
    """
    for name in rows[0] if rows else ():
        values = [row.get(name) for row in rows]
        present = [v for v in values if not _is_missing(v)]
        if not present:
            continue
        if len(present) < len(values) and all(isinstance(v, float) and v.is_integer() for v in present):
            for row in rows:
                if not _is_missing(row.get(name)):
                    row[name] = int(row[name])  # type: ignore[call-overload]
        elif all(isinstance(v, datetime) and v.time() == time() for v in present):
            for row in rows:
                value = row.get(name)
                if isinstance(value, datetime) and not _is_missing(value):
                    row[name] = value.date()


def _without_invisible(text: str) -> str:
    """Remove zero-width spaces, BOMs and other invisible format characters."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _clean(records: Iterable[Mapping[object, object]], source: str, *, fill: bool = True) -> _Records:
    """Records with text keys and values, and with ``fill`` the same columns in every one."""
    cleaned = _Records()
    columns: dict[str, None] = {}
    for index, record in enumerate(records, start=1):
        if not isinstance(record, Mapping):
            raise DataError(f"{source}: row {index} is a {type(record).__name__}, expected an object/dict")
        row: Record = {}
        for key, value in record.items():
            name = str(key).strip()
            if name in row:
                raise DataError(f"{source}: row {index} has two columns named {name!r} once spaces are removed")
            row[name] = _stringify(value, f"{source}: row {index}, field {key!r}")
        columns.update(dict.fromkeys(row))
        cleaned.append(row)
    if fill:
        for position, row in enumerate(cleaned):
            if len(row) < len(columns):
                cleaned[position] = {name: row.get(name, "") for name in columns}
    return cleaned


_KINDS = {".csv": "csv", ".tsv": "csv", ".json": "json", ".xlsx": "xlsx", ".xlsm": "xlsx"}
_FORMATS = ("csv", "json", "xlsx")
_DELIMITERS = {"tab": "\t", "\\t": "\t"}


def load_recipients(
    source: object,
    *,
    encoding: str | None = None,
    format: str | None = None,
    delimiter: str | None = None,
    sheet: str | None = None,
) -> list[Record]:
    """Load recipients as a list of ``{column: str}`` dicts.

    Accepts a path to a ``.csv``, ``.tsv``, ``.json`` or ``.xlsx`` file, the
    contents of such a file as bytes or an open file (text or binary, such as
    an upload from a web form), a list (or other iterable) of dicts, or a
    pandas or polars ``DataFrame``. All values are converted to strings,
    missing values become ``""``, column names are stripped of whitespace,
    and every record gets every column. Every CSV source gets the same strict
    checks as a CSV file.

    Args:
        source: Where the recipients are.
        encoding: Encoding of files, bytes and binary files. By default UTF-8
            (with or without a byte-order mark) or UTF-16 with one, and for a
            CSV file that is neither, Windows-1252, which older Excel exports
            use, with a warning.
        format: ``"csv"``, ``"json"`` or ``"xlsx"``. For a path it replaces
            the file name's suffix, so ``report.txt`` loads with
            ``format="csv"``. For bytes and open files the default comes from
            the file's name when it has one of the suffixes above, and
            otherwise from the content.
        delimiter: What separates CSV fields: one character, or ``"tab"``. By
            default the one of comma, semicolon and tab that splits the
            header row into the most columns.
        sheet: Name of the sheet to read from an Excel workbook (default: the
            first). Reading workbooks needs the ``xlsx`` extra: ``pip install
            "email-merge-tool[xlsx]"``.

    Raises:
        DataError: the source cannot be read or is not valid.
    """
    records = _load_records(source, encoding=encoding, format=format, delimiter=delimiter, sheet=sheet)
    for note in records.notes:
        logger.warning("%s", note)
    return records


def _load_records(
    source: object,
    *,
    encoding: str | None = None,
    format: str | None = None,
    delimiter: str | None = None,
    sheet: str | None = None,
    fill: bool = True,
) -> _Records:
    """:func:`load_recipients` without the logging; ``fill=False`` leaves missing JSON keys missing."""
    if format is not None and format not in _FORMATS:
        raise DataError(f"format must be 'csv', 'json' or 'xlsx', not {format!r}")
    if delimiter is not None:
        delimiter = _DELIMITERS.get(delimiter.lower(), delimiter)
        if len(delimiter) != 1 or delimiter in '"\r\n':
            raise DataError(f"delimiter (--delimiter) must be one character or 'tab', not {delimiter!r}")
    if encoding is not None:
        try:
            codecs.lookup(encoding)
        except LookupError:
            raise DataError(f"unknown encoding {encoding!r}; examples: utf-8, cp1252, latin-1, utf-16") from None
    if isinstance(source, _Records):
        return source
    options = _ReadOptions(encoding, format, delimiter, sheet, fill)
    if isinstance(source, str) and ("\n" in source or "\r" in source):
        raise DataError("recipients look like CSV text, not a file name; pass io.StringIO(text) or the bytes")
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        records = _load_file(path, options)
        records.folder = path.absolute().parent
        return records
    if isinstance(source, (bytes, bytearray, memoryview)):
        return _uploaded(_load_data(bytes(source), "uploaded data", options))
    if hasattr(source, "read"):  # an open file; before the iterable case, since files iterate as lines
        label = str(getattr(source, "name", "") or "uploaded data")
        data = source.read()
        if not data:
            raise DataError(
                f"{label} is empty; an open file can be read only once, so to use it twice load it with "
                "load_recipients and pass the list"
            )
        if isinstance(data, (bytes, bytearray, memoryview)):
            return _uploaded(_load_data(bytes(data), label, options))
        if not isinstance(data, str):
            raise DataError(f"{label}: reading it gave {type(data).__name__}, not text or bytes")
        return _uploaded(_load_text(data, label, options))
    if _is_frame(source):
        return _load_frame(source, fill)
    if isinstance(source, Iterable) and not isinstance(source, Mapping):
        return _clean(source, "data", fill=fill)
    raise DataError(
        "recipients must be a CSV/JSON path, its contents as bytes or an open file, a list of dicts, or a pandas "
        "DataFrame"
    )


def _uploaded(records: _Records) -> _Records:
    records.folder = Path.cwd()  # attachment paths in an upload stay in the working directory
    return records


@dataclass(frozen=True)
class _ReadOptions:
    encoding: str | None
    format: str | None
    delimiter: str | None
    sheet: str | None
    fill: bool


def _load_frame(frame: Any, fill: bool) -> _Records:
    names = [n for n in frame.columns]
    if any(isinstance(n, tuple) for n in names):
        raise DataError(
            "the DataFrame has several levels of column names (a MultiIndex); flatten them first, e.g. "
            "df.columns = ['_'.join(map(str, c)) for c in df.columns]"
        )
    repeated = sorted({str(n) for n in names if names.count(n) > 1})
    if repeated:
        raise DataError(f"the DataFrame has duplicate column name(s): {', '.join(repeated)}")
    if hasattr(frame, "to_dicts"):  # polars, whose whole-number columns can hold missing values
        return _clean(frame.to_dicts(), "DataFrame", fill=fill)
    rows = [dict(row) for row in frame.to_dict(orient="records")]
    _whole_columns(rows)
    return _clean(rows, "DataFrame", fill=fill)


def _load_file(path: Path, options: _ReadOptions) -> _Records:
    suffix = path.suffix.lower()
    if options.format is None and suffix not in _KINDS:
        hint = "save it as .xlsx" if suffix in (".xls", ".ods", ".numbers") else "use .csv, .xlsx or .json"
        raise DataError(f"{path}: unsupported file type {suffix!r}; {hint}, or pass format='csv' or format='json'")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise DataError(f"recipient file not found: {path}") from None
    except OSError as exc:
        raise DataError(f"{path} cannot be read: {exc.strerror or exc}") from exc
    return _load_data(data, str(path), options)


def _kind(label: str, options: _ReadOptions) -> str | None:
    return options.format or _KINDS.get(Path(label).suffix.lower())


def _load_data(data: bytes, label: str, options: _ReadOptions) -> _Records:
    kind = _kind(label, options)
    if kind == "xlsx" or (kind is None and data.startswith(b"PK\x03\x04")):
        from ._xlsx import read_workbook

        return read_workbook(data, label, options.sheet)
    text, note = _decode(data, label, options.encoding, guess=kind != "json")
    records = _load_text(text, label, options)
    if note:
        records.notes.insert(0, note)
    return records


def _decode(data: bytes, label: str, encoding: str | None, *, guess: bool) -> tuple[str, str]:
    """The text of a data file, and a note when its encoding was guessed."""
    if encoding is None and data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Excel's "Unicode Text"
        encoding = "utf-16"
    try:
        return data.decode(encoding or "utf-8-sig"), ""
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
    if encoding is None and guess:
        try:
            note = (
                f"{label} is not UTF-8 (line {line}), so it was read as Windows-1252, which older Excel exports use; "
                "check accented letters in the preview, or name the encoding (--encoding, encoding=)"
            )
            return data.decode("cp1252"), note
        except UnicodeDecodeError:
            pass
    raise DataError(
        f"{label} is not valid {encoding or 'UTF-8'} (line {line}); re-save it as UTF-8, or name its encoding "
        "(--encoding, encoding=)"
    )


def _load_text(text: str, label: str, options: _ReadOptions) -> _Records:
    """Records from the text of a CSV or JSON file, by format, else the label's suffix, else a leading ``[``."""
    text = text.removeprefix("\ufeff")
    if (_kind(label, options) or ("json" if text.lstrip().startswith("[") else "csv")) == "csv":
        return _read_csv(text, label, options.delimiter)
    try:  # numbers stay as written: 1.10 is not 1.1, and an id of 20 digits keeps them all
        data = json.loads(text, parse_int=str, parse_float=str, object_pairs_hook=_json_object)
    except json.JSONDecodeError as exc:
        raise DataError(f"{label}: invalid JSON at line {exc.lineno}: {exc.msg}") from None
    except _RepeatedKeyError as exc:
        raise DataError(f"{label}: an object has the key {exc.args[0]!r} twice") from None
    if not isinstance(data, list):
        raise DataError(f"{label}: expected a JSON array of objects at the top level")
    return _clean(data, label, fill=options.fill)


class _RepeatedKeyError(Exception):
    pass


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _RepeatedKeyError(key)
        result[key] = value
    return result


def _header_names(cells: Sequence[str], label: str) -> list[str]:
    """Column names from a header row; DataError for one that is empty or repeated."""
    header = [cell.strip() for cell in cells]
    if not any(header):
        raise DataError(f"{label}: the file is empty")
    duplicates = sorted({h for h in header if h and header.count(h) > 1})
    if duplicates:
        raise DataError(f"{label}: duplicate column name(s): {', '.join(duplicates)}")
    if "" in header:
        raise DataError(f"{label}: a column has an empty name (column {header.index('') + 1})")
    return header


def _guess_delimiter(text: str) -> str:
    """The one of comma, semicolon and tab that splits the first line into the most fields; a comma on a tie."""
    lines = text.lstrip("\r\n").splitlines()
    counts = {}
    for delimiter in ",;\t":
        try:
            counts[delimiter] = len(next(csv.reader(lines[:1], delimiter=delimiter), []))
        except csv.Error:
            counts[delimiter] = 0
    return max(counts, key=lambda d: counts[d])


def _read_csv(text: str, path: str, delimiter: str | None = None) -> _Records:
    # strict=True turns an unbalanced quote into an error. Without it, the csv
    # module reads every following line into one cell, so later recipients
    # vanish and their rows are mailed to the person whose cell was opened.
    before = 0
    named = re.match(r"sep=(.)(?:\r\n|\r|\n)", text)  # Excel's own way to name the delimiter
    if named:
        text, before = text[named.end() :], 1
        delimiter = delimiter or named.group(1)
    delimiter = delimiter or _guess_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True, delimiter=delimiter)
    try:
        raw_header = next(reader)
    except StopIteration:
        raise DataError(f"{path}: the CSV file is empty") from None
    except csv.Error as exc:
        raise DataError(f"{path}: the header row cannot be read ({exc}); check it for a stray double quote") from None
    if any("\n" in h or "\r" in h for h in raw_header):
        raise DataError(f"{path}: a column name spans several lines; check the header row for a stray double quote")
    header = _header_names(raw_header, path)
    # Files written as "email, name" put a space after each comma; then a
    # space after a comma inside a cell is no sign of prose.
    spaced = any(h.startswith(" ") for h in raw_header[1:])
    rows = _Records()
    while True:
        start = reader.line_num + 1 + before  # after any blank lines skipped below
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            hint = (
                "text follows a closing double quote, such as a space before the comma"
                if "expected after" in str(exc)
                else "check that line for an unbalanced double quote"
            )
            raise DataError(f"{path}: the record starting on line {start} cannot be read ({exc}); {hint}") from None
        if not any(c.strip() for c in cells):
            continue  # blank line, or a row of empty cells
        number = len(rows) + 1  # the row number validation reports
        if len(cells) > len(header):  # usually an unquoted comma
            raise DataError(f"{path}: row {number} (line {start}) has more fields than the header (unquoted comma?)")
        cells += [""] * (len(header) - len(cells))
        for name, value in zip(header, cells, strict=True):
            if ("\n" in value or "\r" in value) and any(
                _looks_like_row(line, spaced, delimiter) for line in _LINE_BREAK.split(value)
            ):
                raise DataError(
                    f"{path}: row {number} (line {start}), column {name!r} holds several lines, and one of them "
                    "looks like another recipient's row; check the quotes around that cell"
                )
        rows.append(dict(zip(header, cells, strict=True)))
        rows.lines.append(start)
    return rows


def _looks_like_row(line: str, spaced: bool, delimiter: str) -> bool:
    """Whether one line inside a CSV cell looks like a CSV row with an address.

    That is the sign of a stray double quote that swallowed the rows after it.
    A spreadsheet row has no space after its delimiters and has an address as one
    whole field; prose such as "Cc: a@x.org, b@x.org" has spaces after them.
    """
    if delimiter not in line or "@" not in line:
        return False
    fields = next(csv.reader([line], delimiter=delimiter))
    if len(fields) < 2 or (not spaced and any(f.startswith(" ") for f in fields[1:])):
        return False
    return any("@" in f and _LONE_ADDRESS.fullmatch(f.strip()) for f in fields)


def load_address_list(source: object, *, to_field: str = "email", statuses: Collection[str] | None = None) -> set[str]:
    """Load a set of normalized addresses, e.g. people who already responded.

    ``source`` may be:

    * a ``.txt`` file with one address per line (blank lines, ``#`` comment
      lines and trailing `` # comments`` are ignored, as are trailing commas
      and semicolons left by spreadsheet exports);
    * a ``.csv``, ``.xlsx`` or ``.json`` file, or a pandas ``DataFrame``, with a
      ``to_field`` column, or a column named like it in other letter case,
      or a single column;
    * a ``.jsonl`` send log: the addresses it records with one of
      ``statuses`` (``"sent"``, ``"uncertain"``, ``"failed"``,
      ``"bounced"``), by default ``sent`` and ``uncertain``, the addresses
      resume skips. A message whose outcome was never logged counts as
      ``uncertain``;
    * a list (or other iterable) of any of these: file paths, DataFrames,
      lists, addresses and records (dicts) with a ``to_field`` key. A path
      given as a string that ends in ``.txt``, ``.csv``, ``.json`` or
      ``.jsonl``, or names an existing file, is always read as a file.

    Every entry must be one valid address (send log entries are taken as
    logged, as resume takes them). An entry that is not (for example
    ``"ann@x.org, responded"``) raises :class:`DataError` naming its line,
    because a suppression entry that matches nobody silently suppresses nobody.
    """
    reader = _AddressReader(to_field, statuses)
    for label, item in _address_sources(source, "address list"):
        reader.read(label, item)
    return reader.keys()


@dataclass(frozen=True)
class _Items:
    """Addresses and records given directly in a list, with their 1-based positions in it."""

    items: tuple[tuple[int, object], ...]


def _is_frame(value: object) -> bool:
    return hasattr(value, "to_dict") and hasattr(value, "columns")  # pandas.DataFrame


def _names_file(text: str) -> bool:
    """Whether a string in an address list is a file: it has a data-file suffix or names an existing path."""
    value = text.strip()
    return Path(value).suffix.lower() in _ADDRESS_LIST_SUFFIXES or os.path.exists(value)


def _address_sources(value: object, loose: str) -> list[tuple[str, object]]:
    """Split an address list argument into its sources, as ``(label, source)`` pairs.

    A path is one source, labelled as given; so is a DataFrame, and so is
    each path, DataFrame or nested list inside a list ("DataFrame 3", "list
    2", by position). The other items of a list (addresses, records, missing
    values) form one source labelled ``loose``, placed where the first of
    them stands.
    """
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        return [(str(value), Path(value))]
    if _is_frame(value):
        return [("DataFrame", value)]
    if isinstance(value, (bytes, Mapping)) or not isinstance(value, Iterable):
        raise DataError("an address list must be a file path, a DataFrame, or a list of addresses")
    sources: list[tuple[str, object]] = []
    items: list[tuple[int, object]] = []
    at = 0
    for number, item in enumerate(value, start=1):
        if isinstance(item, Path):
            sources.append((str(item), item))
        elif isinstance(item, str) and _names_file(item):
            sources.append((item.strip(), Path(item.strip())))
        elif _is_frame(item):
            sources.append((f"DataFrame {number}", item))
        elif isinstance(item, Iterable) and not isinstance(item, (str, bytes, Mapping)):
            sources.append((f"list {number}", item))
        else:
            if not items:
                at = len(sources)
            items.append((number, item))
    if items:
        sources.insert(at, (loose, _Items(tuple(items))))
    return sources


def _load_address_source(
    label: str,
    source: object,
    *,
    to_field: str,
    statuses: Collection[str] | None = None,
    option: str = "to_field=",
) -> tuple[set[str], list[str]]:
    """The normalized addresses of one source from :func:`_address_sources`, and notes on how it was read.

    A note says which column a ``.csv``/``.json`` file or DataFrame was read
    from when it is not ``to_field``. ``option`` is how a message names the
    setting for the column.

    Raises:
        DataError: the source cannot be read, or an entry is not one valid address.
    """
    reader = _AddressReader(to_field, statuses, option)
    reader.read(label, source)
    return reader.keys(), reader.notes


@dataclass
class _AddressReader:
    """Reads address list sources: entries to validate, and addresses taken from send logs as logged."""

    to_field: str
    statuses: Collection[str] | None = None  # for send logs; None means sent and uncertain
    option: str = "to_field="
    entries: list[tuple[str, str]] = field(default_factory=list)
    logged: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)

    def keys(self) -> set[str]:
        return _address_keys(self.entries) | self.logged

    def read(self, label: str, source: object) -> None:
        if isinstance(source, Path):
            self._read_file(label, source)
        elif _is_frame(source):
            self._read_records(label, _load_records(source, fill=False))
        elif not isinstance(source, _Items):  # a list inside the list
            for inner, item in _address_sources(source, label):
                self.read(inner, item)
        else:
            self._read_items(label, source)

    def _read_file(self, label: str, path: Path) -> None:
        if not path.is_file():
            raise DataError(f"address list not found: {label}")
        suffix = path.suffix.lower()
        if suffix == ".jsonl":
            from .sendlog import _log_addresses  # sendlog imports this module

            self.logged |= _log_addresses(path, self.statuses)
        elif suffix == ".txt":
            for number, line in enumerate(_read_text(path).split("\n"), start=1):
                value = _without_invisible(line).strip()
                if not value or value.startswith("#"):
                    continue
                value = re.sub(r"\s+#.*$", "", value).rstrip(",;\t ")
                if value:
                    self.entries.append((f"{label}, line {number}", value))
        elif suffix in _KINDS:
            records = _load_records(path, fill=False)
            self.notes += records.notes
            self._read_records(label, records)
        else:
            raise DataError(
                f"{label}: unsupported address list type {suffix!r}; use .txt, .csv, .xlsx, .json or a .jsonl send log"
            )

    def _read_records(self, label: str, records: list[Record]) -> None:
        column = _address_column(records, self.to_field, label, self.option)
        if column != self.to_field:
            self.notes.append(f"{label}: addresses read from column {column!r}")
        _collect_records(records, column, label, self.entries)

    def _read_items(self, label: str, items: _Items) -> None:
        for number, item in items.items:
            where = f"{label}, item {number}"
            if isinstance(item, Mapping):
                if self.to_field not in item:
                    raise DataError(f"{where}: no {self.to_field!r} key")
                value = _stringify(item[self.to_field], where).strip()
            elif _is_missing(item):
                continue
            elif isinstance(item, bytes):
                try:
                    value = item.decode("utf-8").strip()
                except UnicodeDecodeError:
                    raise DataError(f"{where} is not UTF-8 text") from None
            else:
                value = str(item).strip()
            if value:
                self.entries.append((where, value))


def _address_column(records: Sequence[Mapping[str, str]], to_field: str, label: str, option: str) -> str:
    """The column of an address list file that holds the addresses.

    ``to_field`` when the first record has it; else the one column whose
    name matches it ignoring case and surrounding spaces; else the only
    column. Otherwise DataError lists the columns.
    """
    if not records or to_field in records[0]:
        return to_field
    columns = list(dict.fromkeys(name for record in records for name in record))
    folded = [c for c in columns if c.strip().casefold() == to_field.strip().casefold()]
    if len(folded) == 1:
        return folded[0]
    if len(columns) == 1:
        return columns[0]
    close = difflib.get_close_matches(to_field, columns, n=1) or [c for c in columns if "mail" in c.casefold()][:1]
    hint = f" (did you mean {close[0]!r}?)" if close else ""
    shown = ", ".join(columns[:20]) + (f" and {len(columns) - 20} more" if len(columns) > 20 else "")
    raise DataError(f"{label}: no {to_field!r} column{hint}; name the address column with {option}. Columns: {shown}")


def _address_keys(entries: Sequence[tuple[str, str]]) -> set[str]:
    """The normalized addresses of address list entries; DataError naming every entry that is not one."""
    keys: set[str] = set()
    problems: list[str] = []
    for where, value in entries:
        # Invisible characters copied along with an address are dropped here.
        # A recipient cell containing one fails validation instead, because
        # the message would be addressed with the character in it.
        address, reason = _parse_mailbox(_without_invisible(value))
        if address is None:
            problems.append(f"{where}: {value!r} is not a single valid address ({reason})")
        else:
            keys.add(address.addr_spec.lower())
    if problems:
        shown = problems[:20] + ([f"... and {len(problems) - 20} more"] if len(problems) > 20 else [])
        head = "1 address list entry matches" if len(problems) == 1 else f"{len(problems)} address list entries match"
        raise DataError(f"{head} nobody:\n  " + "\n  ".join(shown))
    return keys


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Notepad "Unicode", PowerShell 5 ">"
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DataError(f"{path} is not valid UTF-8; re-save it as UTF-8") from None


def _collect_records(records: list[Record], to_field: str, label: str, entries: list[tuple[str, str]]) -> None:
    for number, record in enumerate(records, start=1):
        if to_field not in record:  # a JSON record can lack keys that others have
            suffix = _column_hint(to_field, record)
            where = f"{label}: no {to_field!r} column" if number == 1 else f"{label}, row {number}: no {to_field!r} key"
            raise DataError(where + suffix)
        value = record[to_field].strip()
        if value:
            entries.append((f"{label}, row {number}", value))


@functools.lru_cache(maxsize=1 << 16)  # each address is looked up about eight times in a run
def _parse_mailbox(value: str) -> tuple[Address | None, str]:
    """Parse one mailbox exactly as the ``To`` header of an outgoing message is parsed.

    Returns the address and ``""``, or ``None`` and the reason it was rejected.
    Validation, de-duplication, exclusion and resume all use this one parser,
    so the key computed for a value is always the mailbox the message reaches.
    """
    text = value.strip()
    if not text:
        return None, "empty"
    if len(text) > _MAX_ADDRESS_LENGTH:
        return None, f"longer than {_MAX_ADDRESS_LENGTH} characters"
    if "\r" in text or "\n" in text:
        return None, "contains a line break"
    if "@" not in text:
        return None, "no @ sign"
    invisible = next((ch for ch in text if unicodedata.category(ch) == "Cf"), None)
    if invisible is not None:
        return None, f"contains an invisible character (U+{ord(invisible):04X})"
    control = _control_character(text)
    if control is not None:
        return None, f"contains a control character (U+{ord(control):04X})"
    try:
        header = policy.default.header_factory("To", text)
        groups, defects = header.groups, header.defects
        header.fold(policy=policy.default)  # smtplib writes it this way; deep comment nesting fails here
    except Exception:  # noqa: BLE001 - the stdlib parser raises AttributeError, RecursionError and others on odd input
        return None, "cannot be parsed"
    if any(isinstance(d, NonASCIILocalPartDefect) for d in defects):
        return None, "non-ASCII characters before the @ need SMTPUTF8, which is not supported"
    # An unquoted period in a display name ("Dr. Ann Smith <ann@x.org>") is
    # obsolete syntax that the email package quotes on output; the mailbox is
    # unaffected. Every other defect means the header would not say what the
    # cell says.
    if any(not isinstance(d, ObsoleteHeaderDefect) for d in defects):
        return None, "unexpected text or punctuation around the address"
    if len(groups) != 1 or len(groups[0].addresses) != 1:
        return None, "more than one address"
    if groups[0].display_name is not None:
        return None, "group syntax ('name: address;')"
    address = groups[0].addresses[0]
    problem = _address_problem(address)
    if problem:
        return None, problem
    try:
        delivered = [addr for _, addr in getaddresses([str(header)])]
    except Exception:  # noqa: BLE001
        return None, "cannot be parsed"
    if delivered != [address.addr_spec]:  # smtplib derives the envelope this way
        return None, "the delivery address would differ from the written address"
    return address, ""


def _control_character(text: str) -> str | None:
    """The first control character (C0 other than TAB, DEL, C1) or line separator in ``text``."""
    return next((ch for ch in text if unicodedata.category(ch) in ("Cc", "Zl", "Zp") and ch != "\t"), None)


def _address_problem(address: Address) -> str:
    """What is wrong with a parsed address, or ``""`` if nothing is."""
    local, domain = address.username, address.domain
    if not local or not _LOCAL_PART.fullmatch(local):
        return "not of the form name@domain.tld"
    if not local.isascii():  # newer Pythons no longer flag this as a defect
        return "non-ASCII characters before the @ need SMTPUTF8, which is not supported"
    if local[0] in "'`" or local[-1] in "'`":  # e.g. Excel's text prefix: 'ann@x.org
        return "a quote mark starts or ends the part before the @"
    if len(local) > 64:
        return "the part before the @ is longer than 64 characters"
    if len(domain) > 255 or len(address.addr_spec) > 254:  # RFC 5321: a path of 256 with its angle brackets
        return "longer than the 254 characters an address may have"
    labels = domain.split(".")
    if (
        len(labels) < 2
        or labels[-1].isdigit()
        or not all(_DOMAIN_LABEL.fullmatch(label) and not label.endswith("-") for label in labels)
    ):
        return "the part after the @ is not a domain name like example.org"
    if any(len(label if label.isascii() else "xn--" + label.encode("punycode").decode()) > 63 for label in labels):
        return "a part of the domain is longer than 63 characters"
    return ""


def _valid_address_list(value: str) -> bool:
    """Whether a header value like "A <a@x.org>, b@y.org" is a clean list of valid addresses.

    The value is parsed as the message header will hold it, each parsed address
    must pass the same rules as a recipient address, and the delivery addresses
    smtplib derives from the header must be exactly those addresses.
    """
    return _parse_address_list(value) is not None


def _parse_address_list(value: str) -> list[Address] | None:
    """The addresses of a header value that :func:`_valid_address_list` accepts, or None."""
    if not value.strip() or len(value) > _MAX_HEADER_LENGTH or "\r" in value or "\n" in value:
        return None
    if any(unicodedata.category(ch) == "Cf" for ch in value) or _control_character(value) is not None:
        return None
    try:
        header = policy.default.header_factory("To", value)
        groups, defects = header.groups, header.defects
        addresses = [a for g in groups for a in g.addresses]
        delivered = [addr for _, addr in getaddresses([str(header)])]
        header.fold(policy=policy.default)
    except Exception:  # noqa: BLE001 - the stdlib parser raises several types on odd input
        return None
    if any(not isinstance(d, ObsoleteHeaderDefect) for d in defects):
        return None
    if not addresses or any(g.display_name is not None for g in groups):
        return None
    if any(_address_problem(a) for a in addresses):
        return None
    return addresses if delivered == [a.addr_spec for a in addresses] else None


def _split_address_list(value: str) -> tuple[list[str], bool, bool]:
    """The entries of an address header value, split at ``,`` and ``;`` outside quotes, comments, ``<>`` and ``[]``.

    Also says whether a ``;`` and a ``:`` occur outside them: an Outlook-style
    separator, and the mark of group syntax.
    """
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quoted = angle = bracket = escaped = semicolon = colon = False
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\" and (quoted or depth):
            escaped = True
        elif quoted:
            quoted = char != '"'
        elif depth:
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif char == '"':
            quoted = True
        elif char == "(":
            depth = 1
        elif angle:
            angle = char != ">"
        elif bracket:
            bracket = char != "]"
        elif char == "<":
            angle = True
        elif char == "[":
            bracket = True
        elif char in ",;":
            semicolon |= char == ";"
            parts.append("".join(current).strip())
            current = []
            continue
        elif char == ":":
            colon = True
        current.append(char)
    parts.append("".join(current).strip())
    return parts, semicolon, colon


def _address_list_value(value: str) -> tuple[str | None, str]:
    """An address header value written as a comma-separated list, or None and what is wrong with it.

    Outlook-style ``;`` separators and empty entries (``a@x.org,``) are
    accepted when every entry is a valid address, and the value is then
    rewritten with ``, `` between the entries; any other valid value is
    returned unchanged.
    """
    parts, semicolon, colon = _split_address_list(value)
    if colon:
        return None, "group syntax ('Team: a@example.org;') is not supported; list the addresses separated by commas"
    entries = [part for part in parts if part]
    if not entries:
        return None, "it holds no address"
    for entry in entries:
        address, reason = _parse_mailbox(entry)
        if address is None:
            hint = "; separate addresses with commas" if semicolon else ""
            return None, f"{entry!r} is not a valid address ({reason}){hint}"
    result = value if not semicolon and len(entries) == len(parts) else ", ".join(entries)
    if _parse_address_list(result) is None:
        return None, "it is not a list of valid addresses separated by commas"
    return result, ""


def normalize_address(value: str) -> str:
    """Canonical form used for de-duplication, exclusion and resume.

    Strips a display name (``"Ann <ann@x.org>"`` -> ``ann@x.org``) and
    lower-cases. The RFC allows case-sensitive local parts, but essentially no
    provider uses them, and treating ``Ann@x.org`` and ``ann@x.org`` as
    different people is the more dangerous mistake (a duplicate send).

    For a valid address the result is the mailbox the message is delivered
    to. An invalid value is returned stripped and lower-cased; it never
    matches a valid address, and validation stops it from being sent.
    """
    address, _ = _parse_mailbox(value)
    if address is None:
        return value.strip().lower()
    return address.addr_spec.lower()


def is_valid_address(value: str) -> bool:
    """Syntax check for one address, optionally with a display name.

    The value is parsed the way the outgoing ``To`` header is, and is valid
    only if that finds exactly one mailbox with a dotted domain and nothing
    else: no trailing text, no group syntax, no second address.

    This is deliberately a *syntax* check only. It does not look up DNS or
    probe the mailbox; bounces are the only reliable signal of deliverability.
    """
    return _parse_mailbox(value)[0] is not None


def validate_recipients(
    records: Sequence[Mapping[str, str]],
    fields: Iterable[str],
    *,
    to_field: str = "email",
    allow_duplicates: bool = False,
    optional_fields: Iterable[str] = (),
) -> list[Issue]:
    """Check every record before sending anything.

    Checks performed:

    * the address column exists, and every address is present and well-formed;
    * no address appears twice (unless ``allow_duplicates``), since a duplicate
      row almost always means a person would be emailed twice;
    * every placeholder used by the template(s) is a column in the data, with a
      "did you mean" suggestion for near misses such as ``First_Name``;
    * empty values for placeholders are reported as warnings (the message
      would render with a blank, e.g. "Dear ,"), except for
      ``optional_fields``: those whose every placeholder has a fallback, as
      in ``{first_name|there}``.
    """
    issues = _column_issues(records, fields, to_field)
    if any(i.severity == "error" for i in issues):
        return issues
    return issues + _row_issues(
        records, fields, to_field=to_field, allow_duplicates=allow_duplicates, optional_fields=optional_fields
    )


def _column_hint(name: str, columns: Iterable[str]) -> str:
    """``; did you mean 'Email'?`` for the column nearest to ``name``, or the list of columns."""
    names = sorted(columns)
    plain: dict[str, str] = {}
    for column in names:
        plain.setdefault(_plain(column), column)
    close = difflib.get_close_matches(_plain(name), plain, n=1)
    if close:
        return f"; did you mean {plain[close[0]]!r}?"
    more = f" and {len(names) - 20} more" if len(names) > 20 else ""
    return f"; the columns are {', '.join(names[:20])}{more}" if names else ""


def _plain(name: str) -> str:
    """A column name without case, spaces, punctuation and invisible characters, for finding a near miss."""
    return re.sub(r"[\W_]+", "", _without_invisible(name)).casefold()


def _column_issues(records: Sequence[Mapping[str, str]], fields: Iterable[str], to_field: str) -> list[Issue]:
    """Dataset-level checks of :func:`validate_recipients`: rows present, the address column and every placeholder."""
    if not records:
        return [Issue(None, "error", "no recipients to send to")]
    issues: list[Issue] = []
    columns = set().union(*(r.keys() for r in records))
    if to_field not in columns:
        issues.append(Issue(None, "error", f"address column {to_field!r} not found{_column_hint(to_field, columns)}"))
    for missing in sorted(set(fields) - columns):
        hint = _column_hint(missing, columns)
        issues.append(Issue(None, "error", f"template uses {{{missing}}} but there is no such column{hint}"))
    return issues


def _row_issues(
    records: Sequence[Mapping[str, str]],
    fields: Iterable[str],
    numbers: Sequence[int] | None = None,
    *,
    to_field: str,
    allow_duplicates: bool,
    optional_fields: Iterable[str] = (),
    skipped: Sequence[str | None] | None = None,
) -> list[Issue]:
    """Row checks of :func:`validate_recipients`, reported with the data row ``numbers`` (1, 2, ... by default).

    ``skipped`` gives each record's reason for not being sent this run, or
    None. Such a row is still checked for a duplicate address, the same as
    every other row, so leaving one row out cannot hide that a person has
    two; an empty or invalid address there is a warning, and nothing else
    is checked.
    """
    issues: list[Issue] = []
    seen: dict[str, int] = {}
    needed = set(fields) - set(optional_fields)
    for index, record in enumerate(records):
        row = numbers[index] if numbers is not None else index + 1
        reason = skipped[index] if skipped is not None else None
        address = (record.get(to_field) or "").strip()
        parsed, why = _parse_mailbox(address)
        if parsed is None:
            problem = f"invalid email address {address!r} ({why})" if address else f"empty {to_field!r}"
            if reason is None:
                issues.append(Issue(row, "error", problem))
            else:
                issues.append(Issue(row, "warning", f"{problem}; not sent this run ({reason})"))
            continue
        key = parsed.addr_spec.lower()
        if key in seen and not allow_duplicates:
            issues.append(Issue(row, "error", f"duplicate address {address!r} (first seen in row {seen[key]})"))
        seen.setdefault(key, row)
        if reason is None:
            for name in sorted(needed):
                if not (record.get(name) or "").strip():
                    issues.append(Issue(row, "warning", f"empty value for {{{name}}}"))
    return issues


def _parse_where(expr: str) -> tuple[str, bool, str]:
    """``(column, negate, value)`` of a ``COLUMN=VALUE`` or ``COLUMN!=VALUE`` condition, split at its first operator.

    Raises:
        ValueError: no operator, or no column name.
    """
    equals = expr.find("=")
    negate = equals > 0 and expr[equals - 1] == "!"
    column = expr[: equals - 1 if negate else equals].strip()
    if equals == -1 or not column:
        raise ValueError(f"where (--where) needs COLUMN=VALUE or COLUMN!=VALUE, got {expr!r}")
    return column, negate, expr[equals + 1 :].strip()


def _where_keeps(record: Mapping[str, str], column: str, negate: bool, value: str) -> bool:
    """Whether a record passes one condition: its cell equals ``value``, ignoring case and surrounding spaces."""
    equal = (record.get(column) or "").strip().casefold() == value.casefold()
    return equal != negate
