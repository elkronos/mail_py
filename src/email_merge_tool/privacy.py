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
from .data import DataError, is_valid_address, normalize_address
from .experiment import read_assignments
from .sendlog import SendLog, _glued, _salvage, _scan

__all__ = ["pseudonym", "pseudonymize_file", "erase_person"]

#: What stands in for an erased address inside other people's records.
ERASED = "erased@erased.invalid"

_MIN_KEY = 16
_ADDRESS = re.compile(r"[^\s<>\"(),;:\[\]\0]+(?:@|%40)[^\s<>\"(),;:\[\]\0]+")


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
    if not _scan(path).log_records:  # before locking, which repairs the end of a log
        raise DataError(f"{path}: not an email-merge send log or assignment table; nothing was changed")
    log = SendLog(path)
    try:
        log.lock()
        kept, changed = _without_person(_text_lines(path), who)
        if sys.platform == "win32":  # an open file cannot be replaced there, by anyone
            log.close()
        if changed:
            with replace_private(path) as handle:
                handle.write("".join(kept))
    finally:
        log.close()
    return changed


def _without_person(lines: list[str], who: str) -> tuple[list[str], int]:
    """The lines without the person's records, and how many were removed or changed."""
    # A damaged line may be the only record that somebody else was sent the
    # message, so it goes only when the record resume reads from it is theirs.
    pieces: list[tuple[str, dict[str, Any] | None, bool]] = []  # (text, record, whether it is damaged)
    for line in lines:
        record = _record(line)
        if record is not None or not line.strip():
            pieces.append((line, record, False))
            continue
        piece, after = _glued(line) or (line, None)
        found = _salvage(piece)
        pieces.append((piece.rstrip("\n") + "\n", found if isinstance(found, dict) else None, True))
        if after is not None:
            pieces.append((json.dumps(after, ensure_ascii=False) + "\n", after, False))

    records = [record for _, record, _ in pieces if record is not None]
    theirs = [r for r in records if r.get("id") == who]
    messages = {r["message_id"] for r in theirs if r.get("message_id")}
    named = {_to(r) for r in theirs} - {""}
    named -= {_to(r) for r in records if r.get("id") not in (None, who)}  # an address two participants share
    if is_valid_address(who):
        named.add(normalize_address(who))

    kept, changed = [], 0
    for text, record, damaged in pieces:
        if record is not None and (
            record.get("id") == who or _to(record) in named or record.get("message_id") in messages
        ):
            changed += 1
            continue
        clean = text
        if damaged or record is None:
            clean = _erase_mentions(text, named)
        else:
            edited = _map_text(record, lambda value: _erase_mentions(value, named))
            if edited != record:
                clean = json.dumps(edited, ensure_ascii=False) + "\n"
        changed += clean != text
        kept.append(clean)
    return kept, changed


def _to(record: dict[str, Any]) -> str:
    return normalize_address(str(record.get("to") or ""))


def _erase_mentions(text: str, addresses: set[str]) -> str:
    for address in addresses:
        text = _replace_address(text, address, ERASED)
    return text


def _replace_address(text: str, address: str, new: str) -> str:
    """Replace an address in free text, but not as a part of a longer one.

    Its percent-encoded form (``ann%40example.org``) and its form in a bounce
    address (``bounces+ann=example.org@...``) are replaced too.
    """
    local, _, domain = address.rpartition("@")
    if not local:
        return text
    end = re.escape(domain) + r"(?![\w-]|\.\w)"
    start = r"(?:(?<![\w.+-])|(?<=%[0-9A-Fa-f]{2}))" + re.escape(local)
    text = re.sub(f"{start}(@|%40){end}", lambda m: new.replace("@", m.group(1)), text, flags=re.IGNORECASE)
    return re.sub(rf"(?<![\w.]){re.escape(local)}={end}", new.replace("@", "="), text, flags=re.IGNORECASE)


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
    names = ("to", "cc", "bcc", "accepted")
    known = [value for name in names for value in _listed(record.get(name)) if isinstance(value, str)]
    addresses = sorted({normalize_address(value) for value in known} - {""}, key=len, reverse=True)

    def clean(text: str) -> str:
        if text in known:
            return hide(text)
        for number, address in enumerate(addresses):
            text = _replace_address(text, address, f"\0{number}\0@\0")
        text = _in_text(text, hide)
        for number, address in enumerate(addresses):  # last, so no pseudonym is taken for an address
            local, _, domain = hide(address).partition("@")
            for sign in ("@", "%40", "="):
                text = re.sub(f"\0{number}\0{sign}\0", f"{local}{sign}{domain}", text)
        return text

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
