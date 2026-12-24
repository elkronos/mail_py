"""An append-only JSON Lines log of every send attempt.

The log is both an audit trail (who received which variant, when, and with
what Message-ID) and the mechanism behind ``resume``: recipients with a
``"sent"`` or ``"uncertain"`` entry are skipped on the next run, so re-running
after a crash or a provider's daily limit does not email them again.
Addresses with a ``"bounced"`` entry, which the server refused for good, are
skipped too unless the run asks to retry them. A run refuses to reuse a log
that already records sent messages unless it resumes.

With a send log and resume, and one run per log at a time (a run holds a
lock on its log while it sends), nobody in ``To`` is sent the same mailing
twice by this tool. Each message is recorded on disk as being sent (a
``"sending"`` record, ``fsync``-ed) before it goes out, and its outcome
follows once the server answers, so after a crash, a kill or a power loss
resume treats a message without an outcome as ``"uncertain"`` and skips it.
A message is also logged ``"uncertain"`` when the connection drops after its
data was sent, because the server may have accepted it. The limits: an
uncertain message may not have arrived; the ``Cc`` and ``Bcc`` of a row whose
``To`` failed get the message again when resume retries the row (the preview
warns); and runs without a log or with another log file, and one person on
two addresses, are not covered.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import re
import sys
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from ._files import fsync, fsync_dir, make_private_dir, open_private
from .data import DataError, is_valid_address, normalize_address
from .transport import _bounced

__all__ = ["SendLog", "read_log", "sent_addresses", "bounced_addresses"]

logger = logging.getLogger(__name__)

_WINDOWS_LOCK_OFFSET = 2**31 - 2


class SendLog:
    """Append records to a JSON Lines file (one JSON object per line).

    A new log is created readable by its owner only (mode 0o600 on POSIX), in
    a new directory with mode 0o700, and a log path that is a symbolic link
    is refused with OSError. Opening the log writes nothing; :meth:`lock`
    repairs a last line that a crash cut short.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        make_private_dir(self.path.parent)
        created = not os.path.lexists(self.path)
        self._fd: int | None = open_private(self.path, os.O_WRONLY | os.O_APPEND)
        self._windows_lock = False
        if created:  # so the new file's name survives a power loss too
            fsync_dir(self.path.parent)

    def _fileno(self) -> int:
        if self._fd is None:
            raise ValueError(f"send log {self.path} is closed")
        return self._fd

    def lock(self) -> None:
        """Lock the log file against other runs until it is closed, then repair a torn last line.

        A last line that a crash cut short is removed. When it names a
        recipient, an ``uncertain`` record for that address takes its place,
        since the message may have gone out. A torn line that names nobody is
        removed only when the log shows it was written by a version that
        records each message before sending it.

        Raises:
            DataError: another run holds the lock, or the torn last line may
                be the only record of a sent message (a log written by an
                earlier version); the file is then left unchanged.
        """
        fd = self._fileno()
        try:
            if sys.platform == "win32":
                import msvcrt

                # Windows locks are mandatory, so lock one byte far past the
                # end of the file, which no read or write of the log touches.
                position = os.lseek(fd, 0, os.SEEK_CUR)
                os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    self._windows_lock = True
                finally:
                    os.lseek(fd, position, os.SEEK_SET)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DataError(
                f"send log {self.path} is in use by another run{_holder(self.path)}; wait for it to finish"
            ) from None
        if sys.platform != "win32":  # there an open file cannot be replaced
            opened = os.fstat(fd)
            try:
                current = os.stat(self.path)
            except FileNotFoundError:
                current = None
            if current is None or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise DataError(f"send log {self.path} was replaced or deleted while this run started; run it again")
        self._repair_tail()

    def _repair_tail(self) -> None:
        """Remove a last line without its newline (see :meth:`lock`), keeping the address it names."""
        fd = self._fileno()
        data = self.path.read_bytes()
        if not data or data.endswith(b"\n"):
            return
        start = data.rfind(b"\n") + 1
        fragment = data[start:]
        number = data.count(b"\n") + 1
        try:
            _parse(fragment, first=start == 0)
        except ValueError:
            pass
        else:  # a whole line that lost only its newline
            _write_all(fd, b"\n")
            fsync(fd)
            return
        text = _decode(fragment, first=start == 0)
        if not text.strip():  # spaces, as an editor leaves them
            _write_all(fd, b"\n")
            fsync(fd)
            return
        found = _salvage(text)
        if found is None and not _written_with_sending_records(data[:start]):
            raise DataError(_damaged(self.path, number, "cut short", text))
        os.ftruncate(fd, start)
        if isinstance(found, dict):
            try:
                self.write(**{k: v for k, v in found.items() if k != "timestamp"})
            except BaseException:  # the fragment may be the only record of this message, so keep it
                _write_all(fd, fragment)
                fsync(fd)
                raise
            logger.warning(
                "removed an incomplete last line from %s; it names %s, now logged as uncertain", self.path, found["to"]
            )
        else:
            fsync(fd)
            logger.warning("removed an incomplete last line from %s: %r", self.path, text[:80])

    def write(self, **fields: Any) -> None:
        """Append one record, with a ``timestamp``, and ``fsync`` it before returning.

        The line is UTF-8; a lone surrogate (from an undecodable file name,
        for example) is written as its ``\\udcxx`` escape, which reads back
        as the same text. If the write fails part-way, the file is cut back
        to where it was, so no partial line is left.

        Raises:
            OSError: the record could not be written in full.
        """
        record = {"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8", "backslashreplace")
        fd = self._fileno()
        size = os.fstat(fd).st_size
        try:
            _write_all(fd, line)
            fsync(fd)
        except BaseException:
            try:
                os.ftruncate(fd, size)
            except OSError:
                pass
            raise

    def close(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        if sys.platform == "win32" and self._windows_lock:
            import msvcrt

            os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass  # closing the file releases it too
            self._windows_lock = False
        os.close(fd)

    def __enter__(self) -> SendLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def read_log(path: str | Path, *, all_records: bool = False) -> Iterator[dict[str, Any]]:
    """Yield the message records in a send log, one per recipient and attempt.

    Lines that are not JSON objects are skipped. A last line that a crash cut
    short is skipped too, or, when it names a recipient, read as an
    ``uncertain`` record for that address (the message may have gone out).

    Args:
        path: The log file; a missing file has no records.
        all_records: Also yield the records that are not about one message:
            ``run`` (a run's settings), ``sending`` (written before each
            message goes out) and ``run_end``.

    Raises:
        DataError: a damaged line that may record a sent message but names
            no address that can be read.
    """
    for _, record, _ in _lines(Path(path)):
        if record is not None and (all_records or record.get("type", "message") == "message"):
            yield record


#: Log statuses that mean the recipient may already have the message.
DELIVERED_STATUSES = frozenset({"sent", "uncertain"})

#: Log statuses that mean the server refused the recipient's mailbox for good
#: (an unknown user or a disabled mailbox). Nobody received the message, so
#: these are not delivered; resume skips them unless asked to retry them.
BOUNCED_STATUSES = frozenset({"bounced"})


def sent_addresses(path: str | Path) -> set[str]:
    """Normalized addresses with a ``"sent"`` or ``"uncertain"`` record in the log.

    An address whose ``sending`` record has no outcome after it (the run
    stopped while sending it) counts too, as ``uncertain``.
    """
    return set(_scan(path).delivered)


def delivered_records(path: str | Path) -> dict[str, dict[str, Any]]:
    """The latest ``sent`` or ``uncertain`` record of each normalized address in the log.

    A ``sending`` record without an outcome counts as ``uncertain``.
    Experiments use it to check that a resumed run gives everyone the
    variant the log records for them.
    """
    return _scan(path).latest_delivered


def bounced_addresses(path: str | Path) -> set[str]:
    """Normalized addresses with a ``"bounced"`` record in the log: mailboxes the server refused for good.

    Each record is checked again with the current rule, so a refusal an
    earlier version logged as ``"bounced"`` and that is no longer a bounce
    (such as Microsoft's ``5.1.90`` daily limit) counts as ``"failed"``.
    """
    return _scan(path).bounced


def _still_bounced(record: dict[str, Any]) -> bool:
    """Whether a ``bounced`` record is a bounce by the current rule (:func:`transport._bounced`)."""
    code = record.get("smtp_code")
    text = f"{record.get('enhanced_status') or ''} {record.get('detail') or ''}".strip()
    return _bounced(code if isinstance(code, int) else None, text)


def _logged_keys(value: str) -> set[str]:
    if is_valid_address(value):
        return {normalize_address(value)}
    # Version 0.2.0 accepted some values that are now invalid, such as
    # "ann@x.org extra". Those messages went to the addresses smtplib took from
    # the To header, so those count as sent.
    try:
        header = policy.default.header_factory("To", value)
        delivered = {addr.lower() for _, addr in getaddresses([str(header)]) if addr}
    except Exception:  # noqa: BLE001 - the stdlib parser raises several types on odd input
        delivered = set()
    return delivered | {normalize_address(value)}


#: The detail of an ``uncertain`` record made from a line a crash cut short.
RECOVERED = "recovered from a line cut short by a crash; the message may have been sent"

# Record kinds that name no recipient (run, run_end), or that are written
# before a message goes out (sending): a damaged one is dropped.
_NO_OUTCOME = re.compile(r'"type":\s*"(sending|run|run_end)"')
_TO = re.compile(r'"to":\s*"((?:[^"\\]|\\.)*)"')
_TIMESTAMP = re.compile(r'"timestamp":\s*"((?:[^"\\]|\\.)*)"')
_DROP = "drop"


def _decode(raw: bytes, *, first: bool = False, errors: str = "replace") -> str:
    if first and raw.startswith(codecs.BOM_UTF8):  # written by an editor that adds one
        raw = raw[len(codecs.BOM_UTF8) :]
    return raw.decode("utf-8", errors)


def _parse(raw: bytes, *, first: bool = False) -> Any:
    """The JSON value on one line.

    Raises:
        ValueError: the line is not UTF-8 (UnicodeDecodeError) or not JSON (JSONDecodeError).
    """
    return json.loads(_decode(raw, first=first, errors="strict"))


def _salvage(text: str) -> dict[str, Any] | str | None:
    """What a damaged line still says.

    :data:`_DROP` for a piece of a ``sending``, ``run`` or ``run_end`` record,
    an ``uncertain`` record for the address of any other record whose ``to``
    can be read (its message may have been sent), or None.
    """
    if _NO_OUTCOME.search(text):
        return _DROP
    match = _TO.search(text)
    if match is None:
        return None
    try:
        to = json.loads(f'"{match.group(1)}"')
    except ValueError:
        return None
    if not isinstance(to, str) or not to.strip():
        return None
    record: dict[str, Any] = {"to": to, "status": "uncertain", "detail": RECOVERED}
    stamp = _TIMESTAMP.search(text)
    if stamp is not None:
        record = {"timestamp": stamp.group(1), **record}
    return record


def _glued(text: str) -> tuple[str, dict[str, Any]] | None:
    """A record written onto a line a crash cut short (version 0.2.0), and the piece before it."""
    decoder = json.JSONDecoder()
    position = text.find('{"', 1)
    while position != -1:
        try:
            value, end = decoder.raw_decode(text, position)
        except ValueError:
            pass
        else:
            if isinstance(value, dict) and not text[end:].strip():
                return text[:position], value
        position = text.find('{"', position + 1)
    return None


def _damaged(path: Path, number: int, reason: str, text: str) -> str:
    return (
        f"{path} line {number} is damaged ({reason}): {text[:80]!r}. It may record a message that was sent; "
        "check who was sent the message around that line (the records before and after it) and add them to "
        "an exclusion list before you remove the line"
    )


def _written_with_sending_records(data: bytes) -> bool:
    """Whether the last complete record in ``data`` shows a log that writes ``sending`` records.

    Such a log records every message before it goes out, so a torn line in
    it that names nobody holds nothing resume needs.
    """
    for raw in reversed(data.split(b"\n")):
        if not raw.strip():
            continue
        try:
            record = _parse(raw)
        except ValueError:
            return False
        return isinstance(record, dict) and (record.get("type") in ("sending", "run") or "run_id" in record)
    return False


def _lines(path: Path) -> Iterator[tuple[int, dict[str, Any] | None, bool]]:
    """Each line of a log as (line number, record, damaged).

    Blank lines are skipped, and a UTF-8 byte order mark on the first line
    is ignored. The record is None for a line that is JSON but not an
    object. A damaged line (not UTF-8, or not JSON) gives what
    :func:`_salvage` finds in it: an ``uncertain`` record for the address it
    names, with damaged True; a piece of a ``sending`` or run record is left
    out. A record written onto a torn line (version 0.2.0) is read on its
    own, and the piece before it is treated as a damaged line.

    Raises:
        DataError: a damaged line that names no address and may be the only
            record of a sent message.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return
    lines = data.split(b"\n")
    torn = not data.endswith(b"\n")
    for index, raw in enumerate(lines):
        number, first = index + 1, index == 0
        if not _decode(raw, first=first).strip():
            continue
        try:
            value = _parse(raw, first=first)
        except ValueError as exc:
            reason = "not UTF-8" if isinstance(exc, UnicodeDecodeError) else "not a complete JSON record"
        else:
            yield number, value if isinstance(value, dict) else None, False
            continue
        text = _decode(raw, first=first)
        last = torn and index == len(lines) - 1
        glued = None if last else _glued(text)
        piece, after = glued if glued is not None else (text, None)
        found = _salvage(piece)
        if isinstance(found, dict):
            yield number, found, True
        elif found is None:
            if not last:
                raise DataError(_damaged(path, number, reason, text))
            if not _written_with_sending_records(b"\n".join(lines[:index])):
                raise DataError(_damaged(path, number, "cut short", text))
        if after is not None:
            yield number, after, False


@dataclass
class _LogState:
    """What a send log records, from one pass over it (:func:`_scan`)."""

    #: Normalized address -> the row keys of its ``sent``/``uncertain``
    #: records (None for a record without ``row_key``), orphans included.
    delivered: dict[str, set[str | None]] = field(default_factory=dict)
    #: Addresses with a ``bounced`` record that is a bounce by the current rule.
    bounced: set[str] = field(default_factory=set)
    #: ``bounced`` records that are no longer bounces (they count as ``failed``).
    stale_bounces: int = 0
    #: ``sending`` records without a later outcome of the same ``message_id``.
    orphans: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Addresses in ``delivered`` only because of an orphan ``sending`` record.
    orphaned: set[str] = field(default_factory=set)
    #: The last ``run`` header, and whether its ``run_end`` followed.
    last_run: dict[str, Any] | None = None
    last_run_ended: bool = False
    #: (timestamp, recipients) of each ``sent``/``uncertain``/orphan record with a readable timestamp.
    recent: list[tuple[datetime, int]] = field(default_factory=list)
    #: Lines that are JSON but not objects.
    ignored: int = 0
    #: (line number, address) of damaged lines read as ``uncertain``.
    damaged: list[tuple[int, str]] = field(default_factory=list)
    #: Address -> the ``accepted`` list of its latest ``failed`` or
    #: ``bounced`` record: the Cc and Bcc recipients who got that message.
    accepted_before: dict[str, list[str]] = field(default_factory=dict)
    #: Normalized address -> its latest ``sent``/``uncertain`` record (an
    #: orphan ``sending`` record counts, as ``uncertain``).
    latest_delivered: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Status -> normalized addresses with a record of that status: ``sent``,
    #: ``uncertain`` (orphans included), ``failed`` (stale bounces included),
    #: ``bounced``, ``skipped``, ``dry_run``.
    by_status: dict[str, set[str]] = field(default_factory=dict)
    #: Records that only a send log holds: ``run`` and ``run_end``, ``sending``
    #: records with a ``to``, and records with both ``to`` and ``status``.
    log_records: int = 0


def _scan(path: str | Path) -> _LogState:
    """Read a send log once and collect what resume, limits and reports need.

    Raises:
        DataError: see :func:`_lines`.
    """
    state = _LogState()
    for number, record, damaged in _lines(Path(path)):
        if record is None:
            state.ignored += 1
            continue
        kind = record.get("type", "message")
        if kind in ("run", "run_end", "sending") or "status" in record:
            state.log_records += bool(kind in ("run", "run_end") or record.get("to"))
        if kind == "run":
            state.last_run, state.last_run_ended = record, False
        elif kind == "run_end":
            if state.last_run is not None and record.get("run_id") == state.last_run.get("run_id"):
                state.last_run_ended = True
        elif kind == "sending":
            state.orphans[str(record.get("message_id") or f"line {number}")] = record
        elif kind == "message":
            state.orphans.pop(str(record.get("message_id")), None)
            if damaged:
                state.damaged.append((number, str(record["to"])))
            _count(state, record)
    for record in state.orphans.values():
        _count(state, dict(record, status="uncertain"), orphan=True)
    return state


def _count(state: _LogState, record: dict[str, Any], *, orphan: bool = False) -> None:
    to = record.get("to")
    if not to:
        return
    status = record.get("status")
    named = "failed" if status in BOUNCED_STATUSES and not _still_bounced(record) else status
    if isinstance(named, str):
        state.by_status.setdefault(named, set()).update(_logged_keys(str(to)))
    if status in DELIVERED_STATUSES:
        for key in _logged_keys(str(to)):
            if orphan and key not in state.delivered:
                state.orphaned.add(key)
            state.delivered.setdefault(key, set()).add(record.get("row_key"))
            state.latest_delivered[key] = record
        when = _timestamp(record.get("timestamp"))
        if when is not None:
            state.recent.append((when, _recipients(record)))
    elif status in BOUNCED_STATUSES:
        if _still_bounced(record):
            state.bounced |= _logged_keys(str(to))
        else:
            state.stale_bounces += 1
    if status in ("failed", *BOUNCED_STATUSES):
        accepted = record.get("accepted")
        for key in _logged_keys(str(to)):
            state.accepted_before[key] = [str(a) for a in accepted] if isinstance(accepted, list) else []


#: The statuses an exclusion list can take from a send log.
LOG_STATUSES = ("sent", "uncertain", "failed", "bounced")


def _log_addresses(path: str | Path, statuses: Collection[str] | None = None) -> set[str]:
    """Normalized addresses with a record of one of ``statuses`` in a send log, for an exclusion or include list.

    ``None`` means ``sent`` and ``uncertain``, which resume skips. A
    ``sending`` record without an outcome counts as ``uncertain``, and a
    ``bounced`` record that is no longer a bounce by the current rule as
    ``failed``. Addresses are taken as logged, the way resume reads them.

    Raises:
        DataError: the file holds records, and none of them is a send log's.
    """
    state = _scan(path)
    if not state.log_records and Path(path).read_bytes().strip():
        raise DataError(f"{path}: not an email-merge send log (no records with 'to' and 'status')")
    wanted = DELIVERED_STATUSES if statuses is None else statuses
    found: set[str] = set()
    for status in wanted:
        found |= state.by_status.get(status, set())
    return found


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _recipients(record: dict[str, Any]) -> int:
    """How many people a record's message went to: its To, Cc and Bcc addresses (1 for records without them)."""
    addresses = {normalize_address(str(record["to"]))}
    for name in ("cc", "bcc"):
        value = record.get(name)
        if isinstance(value, list):
            addresses |= {normalize_address(str(a)) for a in value if a}
    return len(addresses)


def _holder(path: Path) -> str:
    """`` (started TIME, process PID)`` for the run that holds a log, from its run header, or ``""``."""
    try:
        run = _scan(path)
    except (OSError, DataError):
        return ""
    if run.last_run is None or run.last_run_ended:
        return ""
    return f" (started {run.last_run.get('timestamp', '?')}, process {run.last_run.get('pid', '?')})"


#: The columns of a :func:`log_table` row.
REPORT_COLUMNS = (
    "address", "id", "status", "variant", "timestamp", "attempts", "detail", "smtp_code", "enhanced_status"
)  # fmt: skip


def log_table(path: str | Path) -> list[dict[str, Any]]:
    """Each person in a send log with their latest status, in the order first mailed.

    With ``allow_duplicates``, each row of an address has its own line. A message
    whose outcome was never logged is ``uncertain``, as for resume. A person
    who was sent the message stays ``sent`` (or ``uncertain``) when a later
    attempt failed.

    Raises:
        DataError: the log does not exist or cannot be read reliably.
    """
    if not Path(path).is_file():
        raise DataError(f"send log not found: {path}")
    table: dict[tuple[str, str], dict[str, Any]] = {}
    waiting: dict[str, tuple[tuple[str, str], dict[str, Any]]] = {}
    by_row = False  # only a run that allows an address on several rows needs them apart
    for record in read_log(path, all_records=True):
        kind = record.get("type", "message")
        if kind == "run":
            options = record.get("options")
            by_row = isinstance(options, dict) and bool(options.get("allow_duplicates"))
        if kind not in ("message", "sending") or not record.get("to"):
            continue
        key = (normalize_address(str(record["to"])), str(record.get("row_key") or "") if by_row else "")
        if kind == "sending":
            waiting[str(record.get("message_id"))] = key, record
            continue
        waiting.pop(str(record.get("message_id")), None)
        _enter(table, key, record, str(record.get("status")))
    for key, record in waiting.values():
        _enter(table, key, record, "uncertain")
    return list(table.values())


def _enter(
    table: dict[tuple[str, str], dict[str, Any]], key: tuple[str, str], record: dict[str, Any], status: str
) -> None:
    before = table.get(key)
    attempts = (before["attempts"] if before else 0) + 1
    if before is not None and before["status"] in DELIVERED_STATUSES and status not in DELIVERED_STATUSES:
        before["attempts"] = attempts
        return
    row = {name: record.get(name) for name in REPORT_COLUMNS}
    table[key] = {**row, "address": key[0], "status": status, "attempts": attempts}
