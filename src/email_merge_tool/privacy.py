"""Pseudonyms for logs and assignment tables that are shared, and the erasure of one person's records."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ._files import replace_private, write_private
from ._spreadsheet import write_table
from .data import DataError, normalize_address
from .experiment import read_assignments
from .sendlog import SendLog

__all__ = ["pseudonym", "pseudonymize_file", "erase_person"]

#: What stands in for an erased address inside other people's records.
ERASED = "erased@erased.invalid"

_MIN_KEY = 16
_ADDRESS = re.compile(r"[^\s<>\"(),;:\[\]]+@[^\s<>\"(),;:\[\]]+")


def pseudonym(address: str, key: bytes) -> str:
    """The pseudonym of an address: a keyed hash (HMAC-SHA256) as an address in ``pseudonym.invalid``.

    Spellings that :func:`normalize_address` treats as one address get one
    pseudonym, so files made with the same key can be joined. Without the key
    nobody can check whether a given address is behind a pseudonym, which
    a plain hash allows.

    Args:
        address: The address.
        key: At least 16 random bytes, such as ``secrets.token_bytes(32)``.
            Keep it apart from the files, and delete it when the link
            to the addresses should end.

    Raises:
        ValueError: the key is shorter than 16 bytes.
    """
    return f"p{_keyed(normalize_address(address), key)}@pseudonym.invalid"


def _keyed(text: str, key: bytes) -> str:
    if len(key) < _MIN_KEY:
        raise ValueError(f"the key needs at least {_MIN_KEY} bytes, e.g. secrets.token_bytes(32)")
    return hmac.new(key, text.encode("utf-8", "backslashreplace"), hashlib.sha256).hexdigest()[:32]


def pseudonymize_file(source: str | Path, target: str | Path, key: bytes) -> None:
    """Write a copy of a send log (``.jsonl``) or an assignment table (``.csv``) with pseudonyms for addresses.

    Every address in the file is replaced, those inside server replies too.
    In a log, the hashes of rows and of the data file are replaced by keyed
    ones, because someone who has the data could match them. Other columns
    of a table and participant ids are copied, so check that they identify
    nobody. The copy of a log works with :func:`read_log` and ``email-merge
    report``; it cannot resume a mailing.

    Args:
        source: The log or table.
        target: The file to write; it must not exist yet.
        key: See :func:`pseudonym`.

    Raises:
        DataError: the source cannot be read.
        FileExistsError: ``target`` exists.
        ValueError: the key is shorter than 16 bytes.
    """
    source, target = Path(source), Path(target)
    _keyed("", key)
    if target.exists():
        raise FileExistsError(f"{target} exists; choose a new file")

    def hide(match: str) -> str:
        return pseudonym(match, key)

    if source.suffix.lower() == ".csv":
        rows = read_assignments(source)
        hidden = [
            {name: hide(cell) if name == "address" and cell else _in_text(cell, hide) for name, cell in row.items()}
            for row in rows
        ]
        write_table(target, list(rows[0]) if rows else ["address", "variant"], hidden)
        return
    lines = []
    for number, line in enumerate(_text_lines(source), 1):
        record = _record(line)
        if record is None:
            if line.strip():
                raise DataError(f"{source}, line {number} is damaged; repair the log with a resumed run, or remove it")
            continue
        clean = _hide_record(record, hide, key)
        lines.append(json.dumps(clean, ensure_ascii=False) + "\n")
    write_private(target, "".join(lines).encode("utf-8", "backslashreplace"))


def erase_person(path: str | Path, who: str) -> int:
    """Remove one person's records from a send log (``.jsonl``) or an assignment table (``.csv``).

    Records addressed to the person are removed. Where another person's
    record names them, as in a ``Cc`` or a server reply, the address becomes
    ``erased@erased.invalid``. The file is replaced only once the new one is
    complete.

    A resumed mailing no longer knows that the person was sent a message, so
    remove them from your recipient file first.

    Args:
        path: The log or table.
        who: The address, or the participant id as it is in the file.

    Returns:
        The number of records removed or changed.

    Raises:
        DataError: the file cannot be read, or another run is using the log.
    """
    path = Path(path)
    if not who.strip():
        raise ValueError("who must be an address or a participant id")
    if not path.is_file():
        raise DataError(f"file not found: {path}")
    if path.suffix.lower() == ".csv":
        return _erase_from_table(path, who)
    log = SendLog(path)
    try:
        log.lock()
        kept, changed = _without_person(_text_lines(path), who)
        if sys.platform == "win32":  # an open file cannot be replaced there
            log.close()
        if changed:
            with replace_private(path) as handle:
                handle.write("".join(kept))
    finally:
        log.close()
    return changed


def _without_person(lines: list[str], who: str) -> tuple[list[str], int]:
    key = normalize_address(who)

    def erase(match: str) -> str:
        return ERASED if normalize_address(match) == key else match

    kept, changed = [], 0
    for line in lines:
        record = _record(line)
        if record is None:  # a damaged line: nothing in it can be edited safely
            keep = who.casefold() not in line.casefold()
            clean = line
        else:
            keep = normalize_address(str(record.get("to") or "")) != key and record.get("id") != who
            edited = _map_text(record, lambda text: _in_text(text, erase))
            clean = line if edited == record else json.dumps(edited, ensure_ascii=False) + "\n"
        changed += not keep or clean != line
        if keep:
            kept.append(clean)
    return kept, changed


def _erase_from_table(path: Path, who: str) -> int:
    rows = read_assignments(path)  # checks that this is such a table
    key = normalize_address(who)
    gone = [normalize_address(row.get("address", "")) == key or row.get("id") == who for row in rows]
    if not any(gone):
        return 0
    text = path.read_bytes().decode("utf-8")
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    header, *cells = [row for row in csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline="")) if row]
    with replace_private(path) as handle:
        handle.write(mark)
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(row for row, out in zip(cells, gone, strict=True) if not out)
    return sum(gone)


def _text_lines(path: Path) -> list[str]:
    try:
        text = path.read_bytes().decode("utf-8", "backslashreplace")
    except OSError as exc:
        raise DataError(f"{path} cannot be read: {exc}") from None
    return io.StringIO(text, newline="\n").readlines()


def _record(line: str) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _hide_record(record: dict[str, Any], hide: Callable[[str], str], key: bytes) -> dict[str, Any]:
    known = [
        record.get("to"),
        *_listed(record.get("cc")),
        *_listed(record.get("bcc")),
        *_listed(record.get("accepted")),
    ]
    addresses = sorted({a for a in known if isinstance(a, str) and a}, key=len, reverse=True)

    def clean(text: str) -> str:
        for address in addresses:  # as written, so a quoted local part is replaced whole
            text = text.replace(address, hide(address))
        return _in_text(text, lambda match: match if match.endswith("@pseudonym.invalid") else hide(match))

    result: dict[str, Any] = _map_text(record, clean)
    if isinstance(record.get("row_key"), str):
        result["row_key"] = _keyed(record["row_key"], key)[:16]
    for name in ("data", "exclude"):
        if isinstance(record.get(name), dict) and isinstance(record[name].get("sha256"), str):
            result[name]["sha256"] = _keyed(record[name]["sha256"], key)
    return result


def _listed(value: object) -> list[object]:
    return value if isinstance(value, list) else [value]


def _map_text(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_map_text(item, change) for item in value]
    if isinstance(value, dict):
        return {change(name): _map_text(item, change) for name, item in value.items()}
    return value


def _in_text(text: str, change: Callable[[str], str]) -> str:
    def replaced(match: re.Match[str]) -> str:
        found = match.group()
        bare = found.lstrip("'").rstrip("'.!?")
        start = found.index(bare)
        return found[:start] + change(bare) + found[start + len(bare) :]

    return _ADDRESS.sub(replaced, text)
