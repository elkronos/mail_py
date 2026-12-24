"""Turning a rendered template into a standards-compliant MIME message."""

from __future__ import annotations

import base64
import copy
import io
import quopri
import re
import secrets
import unicodedata
import urllib.parse
from collections.abc import Sequence
from datetime import datetime, timezone
from email.errors import MessageError
from email.generator import BytesGenerator
from email.headerregistry import BaseHeader, HeaderRegistry
from email.message import EmailMessage, Message
from email.policy import EmailPolicy, Policy
from email.policy import default as _default_policy
from email.utils import format_datetime, formataddr, getaddresses
from pathlib import Path
from typing import Any

from .data import _parse_mailbox
from .templates import ADDRESS_HEADERS, RenderedMessage

__all__ = [
    "POLICY",
    "attachment_name",
    "attachment_type",
    "build_message",
    "message_id",
    "needs_smtputf8",
    "stamp_date",
    "wire_bytes",
]

# RFC 5322 section 2.1.1: a header line, name included, may not exceed 998 characters.
_MAX_LINE = 998

# RFC 2045 section 6.7: quoted-printable lines are at most 76 characters, and
# RFC 2047 section 2: so are header lines that hold encoded words.
_LINE_LENGTH = 76

#: The policy messages are built with: the standard ``email.policy.default``
#: with 76-character lines, so quoted-printable and base64 bodies and folded
#: headers meet RFC 2045 and RFC 2047 on every Python version.
POLICY = _default_policy.clone(max_line_length=_LINE_LENGTH)

# A line break inside a folded header that is not followed by folding
# whitespace, which would end the header or start a new one. Python 3.13
# refuses to write these; older versions write them.
_NEWLINE_WITHOUT_FWSP = re.compile(rb"\r\n[^ \t]|\r[^ \n\t]|\n[^ \t]")

# One RFC 2369 URI in angle brackets: printable ASCII other than < and >.
_UNSUBSCRIBE_URI = re.compile(r"\s*(<[!-;=?-~]+>)\s*(?:,|$)")


class _Verbatim:
    """Mixin for a header written exactly as given, folded only between its tokens.

    The email package RFC 2047-encodes an unstructured value whose words do
    not fit on a line, so a long List-Unsubscribe URL would reach mail clients
    as ``=?utf-8?q?...?=``, which none of them can use. Headers built with
    this mixin are ASCII, written as given, and folded only at the spaces
    between tokens, so unfolding restores the value.
    """

    name: str
    _tokens: tuple[str, ...]

    def fold(self, *, policy: Policy) -> str:
        limit = policy.max_line_length or _MAX_LINE
        lines = [f"{self.name}: {self._tokens[0]}"]
        for token in self._tokens[1:]:
            if len(lines[-1]) + 1 + len(token) <= limit:
                lines[-1] += " " + token
            else:
                lines.append(" " + token)
        return policy.linesep.join(lines) + policy.linesep


_REGISTRY = HeaderRegistry()
_VERBATIM_CLASSES: dict[str, type[BaseHeader]] = {}


def _verbatim_header(name: str, tokens: Sequence[str], *, decoded: str | None = None) -> BaseHeader:
    """A header object for ``name`` whose value is ``tokens`` joined by spaces.

    ``decoded`` is the text the tokens encode. When given, the object is
    parsed from it, so ``str(header)`` and an address header's ``addresses``
    hold the real text: the parsers of Python 3.10 and 3.11 split a word when
    they decode encoded words in a display name.
    """
    value = " ".join(tokens)
    if not tokens or not value.isascii() or any(len(name) + 2 + len(token) > _MAX_LINE for token in tokens):
        raise ValueError(f"{name} must be ASCII, with no part longer than {_MAX_LINE - len(name) - 2} characters")
    cls = _VERBATIM_CLASSES.get(name.lower())
    if cls is None:
        # The registry's class derives from the stdlib header class and
        # BaseHeader; listing those bases directly keeps the header picklable.
        bases = _REGISTRY[name].__bases__
        cls = _VERBATIM_CLASSES[name.lower()] = type(f"_Verbatim{bases[0].__name__}", (_Verbatim, *bases), {})
    header = cls(name, value if decoded is None else decoded)
    header._tokens = tuple(tokens)  # type: ignore[attr-defined]
    return header


# Attachment types by file extension, so a file gets the same type on every
# machine and Python version. Other extensions are application/octet-stream:
# the standard library's table changes between Python releases (.js, .yaml and
# fonts among others), and the system's mime.types between machines.
_ATTACHMENT_TYPES = {
    ".7z": "application/x-7z-compressed",
    ".aac": "audio/aac",
    ".ai": "application/postscript",
    ".avi": "video/x-msvideo",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".css": "text/css",
    ".csv": "text/csv",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    # message/rfc822 may not be base64-encoded (RFC 2046 section 5.2.1), and
    # rewriting the attached message to 7bit would change it.
    ".eml": "application/octet-stream",
    ".eps": "application/postscript",
    ".epub": "application/epub+zip",
    ".flac": "audio/flac",
    ".gif": "image/gif",
    ".gz": "application/gzip",
    ".heic": "image/heic",
    ".htm": "text/html",
    ".html": "text/html",
    ".ics": "text/calendar",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript",
    ".json": "application/json",
    ".m4a": "audio/mp4",
    ".markdown": "text/markdown",
    ".md": "text/markdown",
    ".mjs": "text/javascript",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".otf": "font/otf",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ps": "application/postscript",
    ".rar": "application/vnd.rar",
    ".rtf": "application/rtf",
    ".svg": "image/svg+xml",
    ".tar": "application/x-tar",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".toml": "application/toml",
    ".tsv": "text/tab-separated-values",
    ".ttf": "font/ttf",
    ".txt": "text/plain",
    ".vtt": "text/vtt",
    ".wav": "audio/wav",
    ".webm": "video/webm",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".zip": "application/zip",
}

# RFC 2231 attribute characters that need no percent-encoding.
_ATTR_CHARS = "!#$&+-.^_`|~"


def attachment_name(path: str | Path) -> str:
    """The file name an attachment is sent under.

    It is the file's own name with control characters, quotes, backslashes and
    slashes replaced by ``_``, so a name cannot break the header it is written
    in or point into a directory when the recipient saves it.
    """
    name = Path(path).name
    return "".join("_" if unicodedata.category(c) in ("Cc", "Cf") or c in '"\\/' else c for c in name)


def attachment_type(name: str) -> str:
    """The MIME type an attachment named ``name`` is sent as.

    It comes from the tool's own table of extensions, so it is the same on
    every machine and Python version; other extensions are
    ``application/octet-stream``.
    """
    return _ATTACHMENT_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def _copied_part(part: Message) -> Message:
    """A part with its own headers that shares the encoded content, a string that is never changed in place."""
    copied = copy.copy(part)
    del copied["X-Unused"]  # deleting any name gives the copy its own header list
    return copied


def _attach(msg: EmailMessage, data: bytes, name: str) -> None:
    """Attach ``data`` as ``name``, with plain parameters when the name allows.

    The standard library writes a long or non-ASCII file name only in RFC 2231
    pieces (``filename*0*=``), which older clients show as "part1". An ASCII
    name is written as a plain quoted ``filename=`` and ``name=``. Any other
    name is a single ``filename*=utf-8''...`` (RFC 2231) plus an RFC 2047
    ``name=`` on the Content-Type, which is what Thunderbird sends. A name too
    long for one 76-character line is written in RFC 2231 pieces of whole
    characters (``filename*0*=``, ``filename*1*=``), and its ``name=`` is folded
    between encoded words.
    """
    ctype = attachment_type(name)
    maintype, subtype = ctype.split("/", 1)
    msg.add_attachment(data, maintype=maintype, subtype=subtype)
    *_, part = msg.iter_parts()
    params = [f"{ctype};"]
    if maintype == "text":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            params.append('charset="utf-8";')
    if name.isascii() and name.isprintable() and "=?" not in name:
        params.append(f'name="{name}"')
        filenames = [f'filename="{name}"']
    else:
        # 42 bytes are 56 base64 characters, so even ' name="=?utf-8?b?...?="'
        # fits a 76-character line. Each word is a token, folded inside the
        # quotes; decoders drop the whitespace between encoded words.
        words = []
        encoded = name.encode("utf-8")
        position = 0
        while position < len(encoded):
            end = min(position + 42, len(encoded))
            while end < len(encoded) and encoded[end] & 0xC0 == 0x80:  # not inside a character
                end -= 1
            words.append(f"=?utf-8?b?{base64.b64encode(encoded[position:end]).decode('ascii')}?=")
            position = end
        words[0] = 'name="' + words[0]
        words[-1] += '"'
        params.extend(words)
        filenames = _rfc2231_filename(name)
    part.replace_header("Content-Type", _verbatim_header("Content-Type", params))
    part.replace_header("Content-Disposition", _verbatim_header("Content-Disposition", ["attachment;", *filenames]))


def _embed(html_part: Message, path: Path, cid: str) -> None:
    """Add an image to the HTML part, which becomes ``multipart/related`` (RFC 2387)."""
    ctype = attachment_type(path.name)
    if not ctype.startswith("image/"):
        raise ValueError(f"the image {path.name!r} has no image file extension, such as .png or .jpg")
    assert isinstance(html_part, EmailMessage)
    html_part.add_related(path.read_bytes(), *ctype.split("/", 1), cid=f"<{cid}>", disposition="inline")
    *_, image = html_part.iter_parts()
    ascii_name = "".join(c if c.isascii() and (c.isalnum() or c in "._-") else "_" for c in path.name)
    image.replace_header(
        "Content-Disposition", _verbatim_header("Content-Disposition", ["inline;", f'filename="{ascii_name[-60:]}"'])
    )


def _rfc2231_filename(name: str) -> list[str]:
    """The ``filename*`` parameter for a non-ASCII ``name``, as header tokens.

    It is one ``filename*=utf-8''...`` token when that fits a 76-character
    continuation line, and otherwise RFC 2231 pieces (``filename*0*=utf-8''...;``,
    ``filename*1*=...``) of at most 50 characters, each holding whole characters.
    """
    single = "filename*=utf-8''" + urllib.parse.quote(name, safe=_ATTR_CHARS)
    if 1 + len(single) <= _LINE_LENGTH:
        return [single]
    pieces = [""]
    for char in name:
        quoted = urllib.parse.quote(char, safe=_ATTR_CHARS)
        if pieces[-1] and len(pieces[-1]) + len(quoted) > 50:
            pieces.append("")
        pieces[-1] += quoted
    tokens = [f"filename*{i}*={piece};" for i, piece in enumerate(pieces)]
    tokens[0] = tokens[0].replace("*=", "*=utf-8''", 1)
    tokens[-1] = tokens[-1].removesuffix(";")
    return tokens


def _encoded_words(text: str, room: int) -> list[str]:
    """``text`` as RFC 2047 base64 encoded words, each holding whole characters.

    The first word fits in ``room`` characters and the others in 75, a
    continuation line after its leading space. Whitespace between encoded
    words is not part of the text (RFC 2047 section 6.2), so folding between
    them keeps every space of ``text``.
    """
    words: list[str] = []
    chunk = b""
    for char in text:
        data = char.encode("utf-8")
        if chunk and 12 + 4 * -(-(len(chunk) + len(data)) // 3) > room:  # =?utf-8?b?...?= around the base64
            words.append(f"=?utf-8?b?{base64.b64encode(chunk).decode('ascii')}?=")
            chunk, room = b"", _LINE_LENGTH - 1
        chunk += data
    words.append(f"=?utf-8?b?{base64.b64encode(chunk).decode('ascii')}?=")
    return words


def _encoded_subject(subject: str) -> BaseHeader:
    """A non-ASCII Subject as RFC 2047 base64 encoded words, folded between words.

    Python 3.10 to 3.12 drop a space when they fold a long subject that mixes
    ASCII words with encoded ones (emoji, accented names), and recipients see
    "openZoë". Encoding the whole subject here gives the same bytes on every
    version, and every line stays within 76 characters.
    """
    return _verbatim_header("Subject", _encoded_words(subject, _LINE_LENGTH - len("Subject: ")))


def _address_header(name: str, value: str) -> str | BaseHeader:
    """The value to store for an address header such as ``From`` or ``Cc``.

    A non-ASCII display name is written as RFC 2047 encoded words by the tool,
    the way :func:`_encoded_subject` writes a subject, because Python 3.10 to
    3.12 drop the space between two words when they fold one. The other
    mailboxes keep their usual form. A value whose display names are all ASCII,
    one with a group, and one with a non-ASCII address (written as UTF-8 for
    SMTPUTF8) are left to the email package.
    """
    header = POLICY.header_factory(name, value)
    addresses = getattr(header, "addresses", ())
    groups = getattr(header, "groups", ())
    if (
        not addresses
        or any(group.display_name is not None for group in groups)
        or all(address.display_name.isascii() for address in addresses)
        or not all(address.addr_spec.isascii() for address in addresses)
    ):
        return value
    tokens: list[str] = []
    for address in addresses:
        if address.display_name.isascii():
            tokens += re.split(r"(?<! ) ", formataddr((address.display_name, address.addr_spec)))
        else:
            room = _LINE_LENGTH - (len(name) + 2 if not tokens else 1)
            tokens += [*_encoded_words(address.display_name, room), f"<{address.addr_spec}>"]
        tokens[-1] += ","
    tokens[-1] = tokens[-1].removesuffix(",")
    return _verbatim_header(name, tokens, decoded=value)


def _transfer_encoding(text: str) -> str:
    """The Content-Transfer-Encoding for a UTF-8 text part.

    ASCII text is 7bit when no line exceeds 76 characters and quoted-printable
    otherwise, never base64: filters such as rspamd penalize base64 text that
    did not need it. Other text is quoted-printable or base64, whichever is
    shorter. Bodies are never 8bit, so they need no 8BITMIME and survive relays
    that convert 8-bit mail (which breaks DKIM signatures).
    """
    data = text.encode("utf-8")
    if data.isascii():
        short = all(len(line) <= _LINE_LENGTH for line in data.splitlines())
        return "7bit" if short and b"\0" not in data else "quoted-printable"
    return "quoted-printable" if len(quopri.encodestring(data)) <= len(base64.encodebytes(data)) else "base64"


def _extra_header(name: str, value: str) -> str | BaseHeader:
    """The value to store for a provider or list header such as ``Feedback-ID``.

    An ASCII value is written as given, folded only at its spaces, because
    providers read these headers as plain tokens and the email package would
    RFC 2047-encode a long one. A fold goes before the first space of a run,
    so the run survives unfolding. Other values are RFC 2047 encoded words
    written by the tool, as for a non-ASCII subject.
    """
    if any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError(f"the {name} header contains a control character: {value!r}")
    if value.isascii():
        return _verbatim_header(name, re.split(r"(?<! ) ", value.strip()))
    if name.lower().startswith("list-"):
        return _list_header(name, value.strip())
    return _verbatim_header(name, _encoded_words(value.strip(), _LINE_LENGTH - len(name) - 2))


def _list_header(name: str, value: str) -> BaseHeader:
    """A non-ASCII ``List-`` header: its text as encoded words, and each ``<id>`` or ``<URI>`` as written.

    Mail clients read the part in angle brackets (RFC 2369, RFC 2919), which
    may not be inside an encoded word.
    """
    tokens: list[str] = []
    for part in re.findall(r"<[^<>]*>,?|[^<>]+|[<>]", value):
        if part.startswith("<") and len(part) > 1:
            if not part.isascii():
                raise ValueError(f"the {name} header needs ASCII between < and >, got {part!r}")
            tokens.append(part)
        elif part.strip():
            room = _LINE_LENGTH - (len(name) + 2 if not tokens else 1)
            tokens += [part.strip()] if part.isascii() else _encoded_words(part.strip(), room)
    return _verbatim_header(name, tokens, decoded=value)


def _unsubscribe_uris(value: str) -> list[str]:
    """Split a List-Unsubscribe value into its ``<URI>`` parts, or raise ValueError.

    Each URI must be an ``https:`` or ``http:`` URL with a host, or a
    ``mailto:`` address, which are the kinds mail clients act on.
    """
    if "\r" in value or "\n" in value:
        raise ValueError("List-Unsubscribe value contains a line break")
    if not value.isascii():
        raise ValueError(f"List-Unsubscribe must be ASCII; percent-encode other characters in the URI: {value!r}")
    uris: list[str] = []
    position = 0
    while position < len(value):
        match = _UNSUBSCRIBE_URI.match(value, position)
        if match is None:
            raise ValueError(
                f"List-Unsubscribe must be one or more <URI> separated by commas, without spaces: {value!r}"
            )
        uris.append(match.group(1))
        position = match.end()
    if not uris:
        raise ValueError("List-Unsubscribe is empty")
    for uri in uris:
        try:
            parts = urllib.parse.urlsplit(uri[1:-1])
            host = parts.hostname
        except ValueError:
            raise ValueError(f"List-Unsubscribe URI {uri} is not a valid URL") from None
        scheme = parts.scheme.lower()
        if scheme in ("https", "http") and not host:
            raise ValueError(f"List-Unsubscribe URI {uri} has no host name")
        if scheme == "mailto" and "@" not in parts.path:
            raise ValueError(f"List-Unsubscribe URI {uri} has no address after mailto:")
        if scheme not in ("https", "http", "mailto"):
            raise ValueError(f"List-Unsubscribe URIs must start with https:, http: or mailto:, got {uri}")
    return uris


def build_message(
    rendered: RenderedMessage,
    *,
    sender: str,
    list_unsubscribe: str | None = None,
    one_click_unsubscribe: bool = False,
    attachments: Sequence[str | Path] = (),
) -> EmailMessage:
    """Build an :class:`email.message.EmailMessage` ready to send.

    The message always has ``Date`` and ``Message-ID`` headers (RFC 5322),
    a plain-text part, and, when the template has HTML, a
    ``multipart/alternative`` HTML part, which holds the template's local
    images (``multipart/related``). It uses :data:`POLICY`. Text parts
    are UTF-8 in ``7bit``, quoted-printable or base64 (never ``8bit``). A
    non-ASCII subject, display name or other header value is written as RFC
    2047 encoded words by the tool, so those headers have the same bytes on
    every Python version; a message whose addresses need SMTPUTF8 has its
    address headers written as UTF-8 instead.

    Args:
        rendered: Output of :meth:`Template.render`.
        sender: From address, e.g. ``"Study Team <team@example.org>"``. A
            ``From`` header in the template overrides it. The ``From`` used
            must be exactly one valid address; its domain is also the domain
            of the ``Message-ID``.
        list_unsubscribe: Already-rendered value for the ``List-Unsubscribe``
            header (RFC 2369), e.g. ``"<https://example.org/u?id=42>"``: one
            or more ASCII URIs in angle brackets, separated by commas, each
            an ``https:`` or ``http:`` URL with a host or a ``mailto:``
            address. It is written as given (never RFC 2047-encoded), folded
            only between URIs, and may be up to 980 characters long.
        one_click_unsubscribe: Also add ``List-Unsubscribe-Post:
            List-Unsubscribe=One-Click`` (RFC 8058). Only valid when
            ``list_unsubscribe`` contains an ``https:`` URL, and it only works
            if your provider DKIM-signs the message.
        attachments: Files to attach. The MIME type comes from the file
            extension (see :func:`attachment_type`), and text files that are
            valid UTF-8 are labelled ``charset="utf-8"``.

    Raises:
        ValueError: the ``From`` is empty or not exactly one valid address,
            the ``List-Unsubscribe`` value is malformed, or another header
            cannot be built.
        OSError: an attachment cannot be read.
    """
    return _build_message(
        rendered,
        sender=sender,
        list_unsubscribe=list_unsubscribe,
        one_click_unsubscribe=one_click_unsubscribe,
        attachments=attachments,
        parts={},
    )


def _build_message(
    rendered: RenderedMessage,
    *,
    sender: str,
    list_unsubscribe: str | None,
    one_click_unsubscribe: bool,
    attachments: Sequence[str | Path],
    parts: dict[Path, Message],
) -> EmailMessage:
    """:func:`build_message` with ``parts``, the attachments built so far, so messages share their encoded files."""
    msg = EmailMessage(policy=POLICY)
    from_value = rendered.headers.get("From") or sender
    mailbox, reason = _parse_mailbox(from_value)
    if not from_value.strip():
        raise ValueError("no From address: the template's From is empty here and no sender was given")
    if mailbox is None:
        raise ValueError(f"From must be exactly one valid address, got {from_value!r} ({reason})")
    msg["From"] = _address_header("From", from_value)
    on_behalf = rendered.headers.get("Sender", "")
    if on_behalf:
        if _parse_mailbox(on_behalf)[0] is None:
            raise ValueError(
                f"Sender must be exactly one valid address, got {on_behalf!r} ({_parse_mailbox(on_behalf)[1]})"
            )
        msg["Sender"] = _address_header("Sender", on_behalf)
    msg["To"] = _address_header("To", rendered.to)
    for name in ("Cc", "Bcc", "Reply-To"):
        if rendered.headers.get(name):
            msg[name] = _address_header(name, rendered.headers[name])
    subject = rendered.subject
    # Text that looks like an encoded word is encoded too, so it is shown as written.
    msg["Subject"] = subject if subject.isascii() and "=?" not in subject else _encoded_subject(subject)
    msg["Date"] = format_datetime(_now())
    msg["Message-ID"] = message_id(mailbox.domain)
    if list_unsubscribe:
        uris = _unsubscribe_uris(list_unsubscribe)
        if len("List-Unsubscribe: ") + len(", ".join(uris)) > _MAX_LINE:
            raise ValueError(f"List-Unsubscribe is longer than the {_MAX_LINE - 18} characters a header line allows")
        msg["List-Unsubscribe"] = _verbatim_header("List-Unsubscribe", [u + "," for u in uris[:-1]] + uris[-1:])
        if one_click_unsubscribe:
            if not any(urllib.parse.urlsplit(u[1:-1]).scheme.lower() == "https" for u in uris):
                raise ValueError("one-click unsubscribe (RFC 8058) requires an <https://...> List-Unsubscribe URI")
            msg["List-Unsubscribe-Post"] = _verbatim_header("List-Unsubscribe-Post", ["List-Unsubscribe=One-Click"])
    elif one_click_unsubscribe:
        raise ValueError("one_click_unsubscribe requires list_unsubscribe")
    for name, value in rendered.headers.items():
        if name not in ADDRESS_HEADERS and value.strip():
            msg[name] = _extra_header(name, value)
    msg.set_content(rendered.text, cte=_transfer_encoding(rendered.text))
    if rendered.html is not None:
        msg.add_alternative(rendered.html, subtype="html", cte=_transfer_encoding(rendered.html))
        for cid, path in rendered.images.items():
            *_, html_part = msg.iter_parts()
            _embed(html_part, path, cid)
    for item in attachments:
        part = parts.get(Path(item))
        if part is None:
            _attach(msg, Path(item).read_bytes(), attachment_name(item))
            *_, part = msg.iter_parts()
            parts[Path(item)] = _copied_part(part)
        else:
            if msg.get_content_type() != "multipart/mixed":
                msg.make_mixed()
            msg.attach(_copied_part(part))  # type: ignore[arg-type]
    return msg


def _now() -> datetime:
    return datetime.now(timezone.utc)


def stamp_date(message: Message) -> None:
    """Set the ``Date`` header to the current time in UTC (``+0000``).

    ``mail_merge`` calls this right before handing each message to the
    transport, so the date is the send time even late in a long, rate-limited
    run; SpamAssassin scores a ``Date`` three or more hours old as suspicious.
    The header keeps its place among the others.
    """
    value = format_datetime(_now())
    if "Date" in message:
        message.replace_header("Date", value)
    else:
        message["Date"] = value


def _test_copy(message: EmailMessage, address: str) -> EmailMessage:
    """``message`` as a test for ``address``: no other recipient, and ``[TEST]`` before the subject."""
    copied = copy.copy(message)  # deleting or adding a header leaves the original's list alone
    subject = f"[TEST] {message['Subject']}"
    changed: dict[str, Any] = {
        "To": _address_header("To", address),
        "Subject": subject if subject.isascii() and "=?" not in subject else _encoded_subject(subject),
        "Message-ID": message_id(str(message["Message-ID"]).strip("<>").rpartition("@")[2]),
    }
    dropped = {"to", "cc", "bcc", "subject", "message-id", "list-unsubscribe", "list-unsubscribe-post"}
    for name in dropped:
        del copied[name]
    for name, value in changed.items():
        copied[name] = value
    stamp_date(copied)
    return copied


def message_id(domain: str) -> str:
    """A new ``Message-ID`` in ``domain``: 128 random bits, with the domain in ASCII (IDNA).

    The standard library's ``make_msgid`` puts the process ID in the ID and
    falls back to the machine's host name; this uses neither.

    Raises:
        ValueError: the domain cannot be converted to ASCII.
    """
    try:
        ascii_domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError(f"the domain {domain!r} cannot be converted to ASCII (IDNA)") from None
    return f"<{secrets.token_hex(16)}@{ascii_domain.lower()}>"


def needs_smtputf8(message: Message) -> bool:
    """Whether an envelope address of ``message`` has non-ASCII characters.

    The envelope addresses are the ones smtplib takes from the headers:
    ``Sender`` (or ``From``), ``To``, ``Cc`` and ``Bcc``. Such a message can
    only be sent to a server that offers SMTPUTF8 (RFC 6531), and its headers
    are written as UTF-8 (RFC 6532) instead of RFC 2047 encoded words.
    """
    origin = "Sender" if "Sender" in message else "From"
    fields = [str(message[name]) for name in (origin, "To", "Cc", "Bcc") if message[name] is not None]
    return not all(address.isascii() for _, address in getaddresses(fields))


def wire_bytes(message: Message, *, keep_bcc: bool = False, utf8: bool | None = None, seven_bit: bool = False) -> bytes:
    """Serialize ``message`` as it is sent over SMTP.

    The result has CRLF line endings and no ``Bcc`` header, and body lines
    starting with "From " are left unchanged (smtplib's ``send_message``
    writes them as ">From "). Preflight, the SMTP transport and the dry run's
    ``.eml`` files all use this function, so validation checks the bytes that
    are sent, and the dry run's ``.eml`` bytes with ``Bcc`` included.

    Args:
        message: The message.
        keep_bcc: Keep the ``Bcc`` header, for a preview.
        utf8: Write headers as UTF-8 (RFC 6532), for a server that offers
            SMTPUTF8. ``None`` writes UTF-8 when :func:`needs_smtputf8` is
            true and ASCII otherwise.
        seven_bit: Re-encode 8-bit text parts as base64 or quoted-printable,
            for a server that does not offer 8BITMIME.

    Raises:
        email.errors.MessageError: a header folds into a line that does not
            start with whitespace, which would cut the header block short or
            add a header. Python 3.13 and later refuse to write these; this
            check applies on every version.
        Exception: anything else the standard library raises for a header it
            cannot write, such as ``UnicodeEncodeError``.
    """
    flat = copy.copy(message)  # deleting a header gives the copy its own header list
    if not keep_bcc:
        del flat["Bcc"]
        del flat["Resent-Bcc"]
    if utf8 is None:
        utf8 = isinstance(message.policy, EmailPolicy) and needs_smtputf8(message)
    overrides: dict[str, Any] = {"linesep": "\r\n"}
    if utf8:
        overrides["utf8"] = True
    if seven_bit:
        overrides["cte_type"] = "7bit"
    policy = message.policy.clone(**overrides)
    for part in flat.walk():
        for name, value in part.raw_items():
            folded = policy.fold_binary(name, value).removesuffix(b"\r\n")
            if _NEWLINE_WITHOUT_FWSP.search(folded):
                raise MessageError(f"{name}: the header folds into a line that does not start with a space: {folded!r}")
    buffer = io.BytesIO()
    BytesGenerator(buffer, mangle_from_=False, policy=policy).flatten(flat)
    return buffer.getvalue()
