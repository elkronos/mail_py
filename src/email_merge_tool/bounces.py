"""Reading bounce messages (delivery status notifications, RFC 3464) into a suppression list."""

from __future__ import annotations

import mailbox
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from email import message_from_bytes
from email.message import Message
from pathlib import Path

from .data import DataError, is_valid_address, normalize_address
from .transport import _bounced

__all__ = ["Bounce", "read_bounces"]

_REPLY = re.compile(r"\s*([45]\d\d)(?:[ -]+|$)")
_STATUS = re.compile(r"[245]\.\d{1,3}\.\d{1,3}")


@dataclass(frozen=True)
class Bounce:
    """One recipient a bounce message reports on.

    Attributes:
        address: The recipient's normalized address.
        permanent: Whether the mailbox was refused for good (an unknown user,
            a disabled mailbox), by the rule for the send log's ``bounced``
            status. A full mailbox, a spam refusal or a delay is not.
        action: What the server reports: ``"failed"``, ``"delayed"``,
            ``"delivered"``, ``"relayed"`` or ``"expanded"``.
        status: The enhanced status code, such as ``"5.1.1"``, or ``""``.
        detail: The receiving server's reply, on one line.
        message_id: The ``Message-ID`` of the message that bounced, or None.
        source: The file the bounce was read from.
    """

    address: str
    permanent: bool
    action: str
    status: str
    detail: str
    message_id: str | None
    source: str


def read_bounces(source: str | Path | Iterable[str | Path]) -> list[Bounce]:
    """Read the bounce messages in mail files.

    Only standard bounce messages (RFC 3464) are read; other mail, such as
    replies and out-of-office notes, is passed over. Anyone can send a forged
    bounce, so compare the addresses with those you mailed before you rely on
    them, as ``email-merge bounces --log`` does.

    Args:
        source: An ``.eml`` file, an mbox file, or a folder, or a list of
            them. A folder is searched with its subfolders for ``.eml`` files
            and for the messages of a Maildir (``cur`` and ``new``).

    Returns:
        A :class:`Bounce` for each recipient each message reports on.

    Raises:
        DataError: a path does not exist or cannot be read.
    """
    paths = [source] if isinstance(source, (str, Path)) else source
    found: list[Bounce] = []
    for path in map(Path, paths):
        for label, message in _messages(path):
            found += _bounces_in(message, label)
    return found


def _messages(path: Path) -> Iterator[tuple[str, Message]]:
    try:
        if path.is_dir():
            for file in sorted(path.rglob("*")):
                if file.is_file() and (file.suffix.lower() == ".eml" or file.parent.name in ("cur", "new")):
                    yield str(file), message_from_bytes(file.read_bytes())
            return
        with path.open("rb") as handle:
            is_mbox = handle.read(5) == b"From "
        if not is_mbox:
            yield str(path), message_from_bytes(path.read_bytes())
            return
        box = mailbox.mbox(path, create=False)
        try:
            for number, message in enumerate(box, start=1):
                yield f"{path}, message {number}", message
        finally:
            box.close()
    except FileNotFoundError:
        raise DataError(f"mail file or folder not found: {path}") from None
    except OSError as exc:
        raise DataError(f"{path} cannot be read: {exc.strerror or exc}") from exc


def _bounces_in(message: Message, source: str) -> list[Bounce]:
    """The recipients of every delivery report in ``message``; messages attached to it are not searched."""
    if not message.is_multipart() or message.get_content_maintype() != "multipart":
        return []
    parts = [part for part in message.get_payload() if isinstance(part, Message)]
    found: list[Bounce] = []
    for part in parts:
        if part.get_content_type() in ("message/delivery-status", "message/global-delivery-status"):
            blocks = part.get_payload()
            original = _original_id(parts)
            for block in blocks if isinstance(blocks, list) else []:
                if isinstance(block, Message):
                    bounce = _recipient(block, original, source)
                    if bounce is not None:
                        found.append(bounce)
        else:
            found += _bounces_in(part, source)
    return found


def _recipient(block: Message, message_id: str | None, source: str) -> Bounce | None:
    """One per-recipient block; None for the block about the whole message or one without a usable address."""
    # The original recipient is the address the message was sent to; the final one can be a forwarding target.
    for name in ("Original-Recipient", "Final-Recipient"):
        _, _, address = str(block.get(name, "")).rpartition(";")
        address = address.strip().strip("<>")
        if is_valid_address(address):
            break
    else:
        return None
    action = str(block.get("Action", "")).strip().lower()
    status = _STATUS.search(str(block.get("Status", "")))
    code = status.group() if status else ""
    _, _, reply = str(block.get("Diagnostic-Code", "")).partition(";")
    detail = " ".join(reply.split())
    match = _REPLY.match(detail)
    text = detail[match.end() :] if match else detail
    if code and not code.endswith(".0.0") and not _STATUS.match(text):
        text = f"{code} {text}"
    number = int(match.group(1)) if match else 550 if code.startswith("5") else None
    permanent = action == "failed" and _bounced(number, text)
    return Bounce(normalize_address(address), permanent, action, code, detail, message_id, source)


def _original_id(parts: list[Message]) -> str | None:
    for part in parts:
        kind, payload = part.get_content_type(), part.get_payload()
        value = None
        if kind == "message/rfc822" and isinstance(payload, list) and payload and isinstance(payload[0], Message):
            value = payload[0].get("Message-ID")
        elif kind == "text/rfc822-headers":
            data = part.get_payload(decode=True)
            value = message_from_bytes(data).get("Message-ID") if isinstance(data, bytes) else None
        if value:
            return str(value).strip()
    return None
