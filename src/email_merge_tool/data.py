"""Loading recipient data and validating it before anything is sent."""

from __future__ import annotations

import codecs
import csv
import difflib
import io
import json
import os
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from email import policy
from email.errors import NonASCIILocalPartDefect, ObsoleteHeaderDefect
from email.headerregistry import Address
from email.utils import getaddresses
from pathlib import Path

from .errors import EmailMergeError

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

_ADDRESS_LIST_SUFFIXES = {".txt", ".csv", ".json", ".jsonl"}


class DataError(EmailMergeError, ValueError):
    """Raised when recipient data cannot be loaded or fails validation."""

    def __init__(self, message: str, issues: Sequence[Issue] = ()) -> None:
        super().__init__(message)
        self.issues = list(issues)


@dataclass(frozen=True)
class Issue:
    """A problem found during validation.

    Attributes:
        row: 1-based data row (header excluded), or ``None`` for dataset-level issues.
        severity: ``"error"`` blocks sending; ``"warning"`` is reported only.
        message: Human-readable description.
        where: What the issue is about when it is not a data row, e.g.
            ``"send log"``; defaults to ``"data"``.
    """

    row: int | None
    severity: str
    message: str
    where: str | None = None

    def __str__(self) -> str:
        where = f"row {self.row}" if self.row is not None else (self.where or "data")
        return f"{self.severity}: {where}: {self.message}"


def _is_missing(value: object) -> bool:
    """None, NaN, or a pandas missing-value marker (``pd.NA``, ``pd.NaT``)."""
    if value is None:
        return True
    if isinstance(value, float):
        return value != value  # NaN, e.g. an empty pandas cell
    return type(value).__name__ in {"NAType", "NaTType"}


def _stringify(value: object, where: str) -> str:
    if _is_missing(value):
        return ""
    if isinstance(value, (dict, list)):
        raise DataError(f"{where}: nested values are not supported ({type(value).__name__})")
    return str(value)


def _without_invisible(text: str) -> str:
    """Remove zero-width spaces, BOMs and other invisible format characters."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _clean(records: Iterable[Mapping[object, object]], source: str) -> list[Record]:
    cleaned: list[Record] = []
    for index, record in enumerate(records, start=1):
        if not isinstance(record, Mapping):
            raise DataError(f"{source}: row {index} is a {type(record).__name__}, expected an object/dict")
        cleaned.append(
            {str(k).strip(): _stringify(v, f"{source}: row {index}, field {k!r}") for k, v in record.items()}
        )
    return cleaned


def load_recipients(source: object, *, encoding: str = "utf-8-sig", format: str | None = None) -> list[Record]:
    """Load recipients as a list of ``{column: str}`` dicts.

    Accepts a path to a ``.csv`` or ``.json`` file, the contents of such a
    file as bytes or an open file (text or binary, such as an upload from a
    web form), a list (or other iterable) of dicts, or a pandas
    ``DataFrame``. All values are converted to strings, missing values become
    ``""``, and column names are stripped of whitespace. Every CSV source gets
    the same strict checks as a CSV file.

    The default encoding ``utf-8-sig`` also reads UTF-8 files saved by Excel,
    which begin with a byte-order mark that would otherwise corrupt the first
    column name.

    Args:
        source: Where the recipients are.
        encoding: Encoding of files, bytes and binary files.
        format: ``"csv"`` or ``"json"``. For a path it replaces the file
            name's suffix, so ``report.txt`` loads with ``format="csv"``. For
            bytes and open files the default comes from the file's name when
            it ends in ``.csv`` or ``.json``, and otherwise from the content:
            JSON when it starts with ``[``, CSV otherwise.

    Raises:
        DataError: the source cannot be read or is not valid CSV or JSON.
    """
    if format is not None and format not in ("csv", "json"):
        raise DataError(f"format must be 'csv' or 'json', not {format!r}")
    if isinstance(source, str) and ("\n" in source or "\r" in source):
        raise DataError("recipients look like CSV text, not a file name; pass io.StringIO(text) or the bytes")
    if isinstance(source, (str, Path)):
        return _load_file(Path(source), encoding, format)
    if isinstance(source, (bytes, bytearray, memoryview)):
        return _load_text(_decode(bytes(source), encoding, "uploaded data"), format, "uploaded data")
    if hasattr(source, "read"):  # an open file; before the iterable case, since files iterate as lines
        label = str(getattr(source, "name", "") or "uploaded data")
        data = source.read()
        if not data:
            raise DataError(
                f"{label} is empty; an open file can be read only once, so to use it twice load it with "
                "load_recipients and pass the list"
            )
        if isinstance(data, (bytes, bytearray, memoryview)):
            data = _decode(bytes(data), encoding, label)
        if not isinstance(data, str):
            raise DataError(f"{label}: reading it gave {type(data).__name__}, not text or bytes")
        return _load_text(data, format, label)
    if hasattr(source, "to_dict") and hasattr(source, "columns"):  # pandas.DataFrame
        return _clean(source.to_dict(orient="records"), "DataFrame")
    if isinstance(source, Iterable) and not isinstance(source, Mapping):
        return _clean(source, "data")
    raise DataError(
        "recipients must be a CSV/JSON path, its contents as bytes or an open file, a list of dicts, or a pandas "
        "DataFrame"
    )


def _decode(data: bytes, encoding: str, label: str) -> str:
    try:
        return data.decode(encoding)
    except UnicodeDecodeError:
        raise DataError(f"{label} is not valid {encoding}; re-save as UTF-8 or pass encoding=") from None


def _load_text(text: str, fmt: str | None, label: str) -> list[Record]:
    """Records from the text of a CSV or JSON file.

    ``fmt`` is ``"csv"``, ``"json"`` or None: then the suffix of ``label``
    decides, and otherwise the text, which is JSON when it starts with ``[``.
    """
    text = text.removeprefix("\ufeff")
    if fmt is None:
        fmt = {".csv": "csv", ".json": "json"}.get(Path(label).suffix.lower())
    if fmt is None:
        fmt = "json" if text.lstrip().startswith("[") else "csv"
    if fmt == "json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DataError(f"{label}: invalid JSON at line {exc.lineno}: {exc.msg}") from None
        if not isinstance(data, list):
            raise DataError(f"{label}: expected a JSON array of objects at the top level")
        return _clean(data, label)
    return _read_csv(io.StringIO(text, newline=""), label)


def _load_file(path: Path, encoding: str, fmt: str | None = None) -> list[Record]:
    suffix = path.suffix.lower()
    kind = fmt or {".csv": "csv", ".json": "json"}.get(suffix)
    if kind is None:
        raise DataError(
            f"{path}: unsupported file type {suffix!r}; use .csv or .json, or pass format='csv' or format='json'"
        )
    try:
        with path.open(encoding=encoding, newline="") as handle:
            if kind == "json":
                data = json.load(handle)
                if not isinstance(data, list):
                    raise DataError(f"{path}: expected a JSON array of objects at the top level")
                return _clean(data, str(path))
            return _read_csv(handle, path)
    except FileNotFoundError:
        raise DataError(f"recipient file not found: {path}") from None
    except UnicodeDecodeError as exc:
        raise DataError(f"{path} is not valid {encoding}; re-save as UTF-8 or pass encoding=") from exc
    except json.JSONDecodeError as exc:
        raise DataError(f"{path}: invalid JSON at line {exc.lineno}: {exc.msg}") from None


def _read_csv(handle: Iterable[str], path: str | Path) -> list[Record]:
    # strict=True turns an unbalanced quote into an error. Without it, the csv
    # module reads every following line into one cell, so later recipients
    # vanish and their rows are mailed to the person whose cell was opened.
    reader = csv.reader(handle, strict=True)
    try:
        raw_header = next(reader)
    except StopIteration:
        raise DataError(f"{path}: the CSV file is empty") from None
    except csv.Error as exc:
        raise DataError(f"{path}: the header row cannot be read ({exc}); check it for a stray double quote") from None
    if any("\n" in h or "\r" in h for h in raw_header):
        raise DataError(f"{path}: a column name spans several lines; check the header row for a stray double quote")
    header = [h.strip() for h in raw_header]
    if not any(header):
        raise DataError(f"{path}: the CSV file is empty")
    duplicates = sorted({h for h in header if header.count(h) > 1})
    if duplicates:
        raise DataError(f"{path}: duplicate column name(s): {', '.join(duplicates)}")
    if "" in header:
        raise DataError(f"{path}: a column has an empty name")
    # Files written as "email, name" put a space after each comma; then a
    # space after a comma inside a cell is no sign of prose.
    spaced = any(h.startswith(" ") for h in raw_header[1:])
    rows: list[Record] = []
    while True:
        start = reader.line_num + 1  # after any blank lines skipped below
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
                _looks_like_row(line, spaced) for line in _LINE_BREAK.split(value)
            ):
                raise DataError(
                    f"{path}: row {number} (line {start}), column {name!r} holds several lines, and one of them "
                    "looks like another recipient's row; check the quotes around that cell"
                )
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def _looks_like_row(line: str, spaced: bool) -> bool:
    """Whether one line inside a CSV cell looks like a CSV row with an address.

    That is the sign of a stray double quote that swallowed the rows after it.
    A spreadsheet row has no space after its commas and has an address as one
    whole field; prose such as "Cc: a@x.org, b@x.org" has spaces after them.
    """
    if "," not in line or "@" not in line:
        return False
    fields = next(csv.reader([line]))
    if len(fields) < 2 or (not spaced and any(f.startswith(" ") for f in fields[1:])):
        return False
    return any("@" in f and _LONE_ADDRESS.fullmatch(f.strip()) for f in fields)


def load_address_list(source: object, *, to_field: str = "email", statuses: Collection[str] | None = None) -> set[str]:
    """Load a set of normalized addresses, e.g. people who already responded.

    ``source`` may be:

    * a ``.txt`` file with one address per line (blank lines, ``#`` comment
      lines and trailing `` # comments`` are ignored, as are trailing commas
      and semicolons left by spreadsheet exports);
    * a ``.csv``/``.json`` file, or a pandas ``DataFrame``, with a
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
            self._read_records(label, load_recipients(source))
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
        elif suffix in {".csv", ".json"}:
            self._read_records(label, load_recipients(path))
        else:
            raise DataError(
                f"{label}: unsupported address list type {suffix!r}; use .txt, .csv, .json or a .jsonl send log"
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
            hint = difflib.get_close_matches(to_field, record.keys(), n=1)
            suffix = f"; did you mean {hint[0]!r}?" if hint else ""
            where = f"{label}: no {to_field!r} column" if number == 1 else f"{label}, row {number}: no {to_field!r} key"
            raise DataError(where + suffix)
        value = record[to_field].strip()
        if value:
            entries.append((f"{label}, row {number}", value))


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
    labels = domain.split(".")
    if (
        len(labels) < 2
        or labels[-1].isdigit()
        or not all(_DOMAIN_LABEL.fullmatch(label) and not label.endswith("-") for label in labels)
    ):
        return "the part after the @ is not a domain name like example.org"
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


def _column_issues(records: Sequence[Mapping[str, str]], fields: Iterable[str], to_field: str) -> list[Issue]:
    """Dataset-level checks of :func:`validate_recipients`: rows present, the address column and every placeholder."""
    if not records:
        return [Issue(None, "error", "no recipients to send to")]
    issues: list[Issue] = []
    columns = set().union(*(r.keys() for r in records))
    if to_field not in columns:
        hint = difflib.get_close_matches(to_field, columns, n=1)
        suffix = f"; did you mean {hint[0]!r}?" if hint else ""
        issues.append(Issue(None, "error", f"address column {to_field!r} not found{suffix}"))
    for missing in sorted(set(fields) - columns):
        hint = difflib.get_close_matches(missing, columns, n=1)
        suffix = f"; did you mean {hint[0]!r}?" if hint else ""
        issues.append(Issue(None, "error", f"template uses {{{missing}}} but there is no such column{suffix}"))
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
