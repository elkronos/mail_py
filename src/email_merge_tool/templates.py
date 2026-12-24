"""Loading and rendering message templates.

Placeholder syntax
------------------
* ``{field}`` is replaced with the recipient's value for ``field``. Field names
  are Python-style identifiers (letters, digits, underscore; not starting with
  a digit) and are matched **exactly** (case-sensitive).
* ``{field|fallback}`` uses ``fallback`` when the value is empty or only
  whitespace. The fallback is plain text: no braces, line breaks or nested
  placeholders.
* ``{field!url}`` percent-encodes the value for use inside a link, so
  ``ann+news@x.org`` becomes ``ann%2Bnews%40x.org``. It combines with a
  fallback as ``{field!url|fallback}``. In a ``list_unsubscribe`` value every
  placeholder is encoded this way, except one right after ``<`` or
  ``<mailto:``, which holds the URL or the address itself.
* ``{field!raw}`` inserts the value into an HTML body without escaping it, as
  markup. It is for columns you wrote yourself, and only in text, not inside
  a tag. In text bodies, subjects and headers it is the same as ``{field}``.
* ``{{field}}`` produces a literal ``{field}`` in the output, and
  ``{{field|fallback}}`` a literal ``{field|fallback}``.
* Any other brace (for example CSS such as ``p { margin: 0 }``) is left alone,
  so HTML templates with inline styles work without escaping.

In HTML bodies placeholders fill text and attribute values only, never tag or
attribute names. Every substituted value is HTML-escaped, so a recipient whose
name is ``<script>`` cannot add markup, and checked for where it stands: a
value at the start of a link (``href="{url}"``) must be an ``http:``,
``https:``, ``mailto:`` or ``tel:`` URL, a value in an unquoted attribute may
not hold spaces, and a value in a style holds only letters, digits, spaces and
``# . , % -``. Header values (Subject, Reply-To, ...) are rejected if a
substituted value contains a line break, which blocks header injection, or
another control or bidirectional control character.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import html
import importlib
import itertools
import json
import re
import unicodedata
import urllib.parse
import warnings
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from html.parser import HTMLParser
from pathlib import Path
from types import MappingProxyType
from typing import IO, Any, Literal, NamedTuple

from .data import Issue, _parse_mailbox
from .errors import EmailMergeError

__all__ = [
    "ADDRESS_HEADERS",
    "ALLOWED_HEADERS",
    "EXTRA_HEADERS",
    "Template",
    "RenderedMessage",
    "TemplateError",
    "load_template",
    "parse_template",
    "html_to_text",
    "placeholders",
    "fill",
    "header_name",
    "template_sha256",
]

# {name}, {name|fallback}, and either with a conversion: {name!url},
# {name!raw|fallback}; the same in double braces is the literal text.
_PLACEHOLDER = re.compile(
    r"\{\{(?P<literal>[A-Za-z_]\w*(?:!(?:url|raw))?(?:\|[^{}\r\n]*)?)\}\}"
    r"|\{(?P<name>[A-Za-z_]\w*)(?:!(?P<conv>url|raw))?(?:\|(?P<fallback>[^{}\r\n]*))?\}"
)

# File name suffixes of HTML templates; any other file is plain text.
_HTML_SUFFIXES = frozenset({".html", ".htm", ".xhtml"})
_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})

# A web link in a template body, up to the first character that ends it in
# text or in an HTML attribute.
_LINK = re.compile(r"https?://[^\s\"'<>]*", re.IGNORECASE)

# Characters that change what a link means when a value is inserted raw:
# "+" reads as a space, "&" and "#" end a query parameter, "?" and "%" are
# syntax, and whitespace or quotes end the link early.
_URL_UNSAFE = re.compile(r"[\s\"#%&'+<>?]")

# Brace text that may be another tool's placeholder: {x}, {{x}}, { x }, {{ x }}.
_BRACES = re.compile(r"\{\{?[^{}\r\n]{1,80}\}\}?")

# Jinja statements and comments.
_JINJA = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.DOTALL)

# RFC 5322 specials: a display name holding one of these must be quoted
# (the rule email.utils.formataddr follows).
_SPECIALS = re.compile(r'[][\\()<>@,:;".]')

#: Address headers a template may set. Each value is checked as addresses.
ADDRESS_HEADERS = ("From", "Sender", "Reply-To", "Cc", "Bcc")

#: Other headers a template may set, for provider routing and list handling.
#: Any header whose name starts with ``X-`` is allowed too.
EXTRA_HEADERS = (
    "Feedback-ID",
    "List-Id",
    "List-Archive",
    "List-Help",
    "List-Owner",
    "List-Post",
    "List-Subscribe",
    "Auto-Submitted",
    "Precedence",
    "Organization",
    "Keywords",
    "Comments",
)

#: Headers a template file may set in its header block, besides ``X-`` headers.
ALLOWED_HEADERS = ("Subject", *ADDRESS_HEADERS, *EXTRA_HEADERS)
_ALLOWED_LOWER = {h.lower(): h for h in ALLOWED_HEADERS}

# Headers the tool writes itself, and what to use instead.
_OWNED_HEADERS = {
    "to": "To comes from the address column (to_field, --to-field)",
    "date": "the tool sets Date when each message is sent",
    "message-id": "the tool sets Message-ID",
    "mime-version": "the tool sets MIME-Version",
    "list-unsubscribe": "use list_unsubscribe= (--list-unsubscribe)",
    "list-unsubscribe-post": "use one_click_unsubscribe= (--one-click)",
    "return-path": "the receiving server sets Return-Path from the envelope sender",
}

# A header field name (RFC 5322 section 2.2): printable ASCII except the colon.
_FIELD_NAME = re.compile(r"[!-9;-~]+")

# Bidirectional embeddings, overrides and isolates. In a header they reorder
# the displayed text, for example to disguise a subject or a sender's name.
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


class TemplateError(EmailMergeError, ValueError):
    """Raised for malformed templates or values that cannot be rendered."""


def header_name(name: str) -> str:
    """The spelling a template uses for header ``name``, checked against what templates may set.

    Known headers get their usual capitalization; ``X-`` headers keep the
    given spelling.

    Raises:
        TemplateError: the header is one the tool writes itself (``To``,
            ``Date``, ``Content-*`` and others), or is neither a known header
            nor an ``X-`` header.
    """
    key = name.strip()
    lower = key.lower()
    if lower in _ALLOWED_LOWER:
        return _ALLOWED_LOWER[lower]
    if lower in _OWNED_HEADERS or lower.startswith("content-"):
        reason = _OWNED_HEADERS.get(lower, f"the tool sets the {key} header")
        raise TemplateError(f"a template cannot set {key!r}: {reason}")
    if lower.startswith("x-") and len(key) > 2 and _FIELD_NAME.fullmatch(key):
        return key
    hint = difflib.get_close_matches(key, ALLOWED_HEADERS, n=1)
    suggestion = f" (did you mean {hint[0]!r}?)" if hint else ""
    allowed = ", ".join(ALLOWED_HEADERS)
    raise TemplateError(f"unsupported header {key!r}{suggestion}; allowed: {allowed}, and any header starting with X-")


def _character_problem(value: str) -> str:
    """The first character of ``value`` a header may not contain, described, or ``""``."""
    for char in value:
        if char in "\r\n":
            return "a line break (possible header injection)"
        category = unicodedata.category(char)
        if category == "Cc" and char != "\t":
            return f"the control character U+{ord(char):04X}"
        if category in ("Zl", "Zp"):
            return f"the line or paragraph separator U+{ord(char):04X}"
        if char in _BIDI_CONTROLS:
            return f"the bidirectional control character U+{ord(char):04X}"
    return ""


def _check_header_value(name: str, value: str) -> None:
    """Refuse a header value that would not display as written.

    Line breaks (which could add headers), other control characters such as
    NUL, ESC and DEL, the C1 controls (U+0080 to U+009F), the Unicode line and
    paragraph separators and bidirectional overrides are refused. TAB is
    allowed. A value holding RFC 2047 encoded words (``=?utf-8?q?...?=``) is
    checked again as mail clients decode it.

    Raises:
        TemplateError: naming the header and the character.
    """
    problem = _character_problem(value)
    if not problem and "=?" in value:
        try:
            decoded = str(make_header(decode_header(value)))
        except Exception:  # noqa: BLE001 - malformed encoded words are left to the email package
            decoded = ""
        problem = _character_problem(decoded)
        if problem:
            problem += " once its encoded words are decoded"
    if problem:
        raise TemplateError(f"{name} header would contain {problem}")


def _is_header_name(name: str) -> bool:
    try:
        header_name(name)
    except TemplateError:
        return False
    return True


def placeholders(text: str | None) -> set[str]:
    """Names of the ``{field}`` placeholders in ``text`` (escaped ``{{x}}`` excluded).

    ``{field|fallback}``, ``{field!url}`` and ``{field!raw}`` count as ``field``.
    """
    if not text:
        return set()
    return {m["name"] for m in _PLACEHOLDER.finditer(text) if m["name"]}


def _without_fallback(text: str | None) -> set[str]:
    """Names used at least once in ``text`` without a ``|fallback``."""
    if not text:
        return set()
    return {m["name"] for m in _PLACEHOLDER.finditer(text) if m["name"] and m["fallback"] is None}


def fill(text: str, values: Mapping[str, object], *, escape_html: bool = False) -> str:
    """Replace ``{field}`` placeholders in ``text`` with ``values``.

    ``{field|fallback}`` is replaced with ``fallback`` when the value is
    empty, ``None`` or only whitespace, and ``{field!url}`` with the value
    percent-encoded (every character except letters, digits and ``_.-~``).
    With ``escape_html``, values and fallbacks are HTML-escaped, except those
    of ``{field!raw}``. Unlike :meth:`Template.render`, this does not check
    where in the HTML a value goes.

    Raises:
        TemplateError: if a placeholder has no entry in ``values``.
    """
    return _PLACEHOLDER.sub(lambda match: _substitute(match, values, escape_html=escape_html), text)


def _substitute(match: re.Match[str], values: Mapping[str, object], *, escape_html: bool, url: bool = False) -> str:
    """The text for one placeholder match; ``url`` percent-encodes it as ``!url`` does."""
    literal, name, fallback = match["literal"], match["name"], match["fallback"]
    if literal is not None:
        return "{" + literal + "}"
    if name not in values:
        raise TemplateError(f"no value for placeholder {{{name}}}")
    value = values[name]
    value = "" if value is None else str(value)
    if fallback is not None and not value.strip():
        value = fallback
    if url or match["conv"] == "url":
        value = urllib.parse.quote(value, safe="")
    return html.escape(value) if escape_html and match["conv"] != "raw" else value


def _fill_list_unsubscribe(text: str, values: Mapping[str, object]) -> str:
    """Fill a ``List-Unsubscribe`` value, percent-encoding the placeholders inside each URI.

    A placeholder right after ``<`` starts the URI, so it is taken to hold the
    URL itself (``<{unsubscribe_url}>``), and one right after ``<mailto:``
    holds the address (``<mailto:{unsubscribe_address}>``); both are inserted
    as they are. Every other placeholder is percent-encoded as ``{field!url}``
    is, so a value such as ``ann+news@x.org`` or ``1>, <mailto:evil@x.org>``
    cannot change the link or add one.

    Raises:
        TemplateError: if a placeholder has no entry in ``values``.
    """

    def repl(match: re.Match[str]) -> str:
        before = text[: match.start()]
        raw = before.endswith("<") or before.lower().endswith("<mailto:")
        return _substitute(match, values, escape_html=False, url=not raw)

    return _PLACEHOLDER.sub(repl, text)


def _address_entries(text: str) -> list[str]:
    """Split an address header template at the commas (or Outlook-style semicolons) between its entries.

    Separators inside ``"..."``, ``(...)`` and ``<...>`` do not split, and
    placeholders are taken as a whole, so their values cannot add an entry.
    """
    entries: list[str] = []
    start = depth = position = 0
    quoted = angle = False
    while position < len(text):
        match = _PLACEHOLDER.match(text, position)
        if match:
            position = match.end()
            continue
        char = text[position]
        if quoted or depth:
            if char == "\\":
                position += 1
            elif quoted and char == '"':
                quoted = False
            elif depth and char == "(":
                depth += 1
            elif depth and char == ")":
                depth -= 1
        elif char == '"':
            quoted = True
        elif char == "(":
            depth = 1
        elif char == "<":
            angle = True
        elif char == ">":
            angle = False
        elif char in ",;" and not angle:
            entries.append(text[start:position])
            start = position + 1
        position += 1
    entries.append(text[start:])
    return entries


def _fill_address_entry(entry: str, values: Mapping[str, object]) -> str:
    """Fill one address entry, quoting each value for where it stands.

    Inside ``"..."`` a value has ``\\`` and ``"`` escaped, inside a ``(...)``
    comment ``\\``, ``(`` and ``)``, and inside ``<...>`` it is inserted as it
    is. So it is in an address written without angle brackets, as in
    ``{netid}@example.org`` or ``{email} (name)``. Elsewhere it is part of the
    display name, and is quoted when it holds a character that has a meaning
    in an address, such as ``,`` or ``<``.
    """
    masked = _PLACEHOLDER.sub(lambda m: "x" * len(m.group()), entry)
    bare = [m.span() for m in re.finditer(r'[^\s<>()",;]+', masked) if "@" in m.group()]
    parts: list[str] = []
    depth = position = 0
    quoted = angle = False
    while position < len(entry):
        match = _PLACEHOLDER.match(entry, position)
        if match:
            value = _substitute(match, values, escape_html=False)
            if match["literal"] is None:
                if quoted:
                    value = re.sub(r'(["\\])', r"\\\1", value)
                elif depth:
                    value = re.sub(r"([()\\])", r"\\\1", value)
                elif any(start <= position < end for start, end in bare) or _is_bare_address(entry, match, value):
                    pass
                elif not angle and _SPECIALS.search(value):
                    value = '"' + re.sub(r'(["\\])', r"\\\1", value) + '"'
            parts.append(value)
            position = match.end()
            continue
        char = entry[position]
        parts.append(char)
        if (quoted or depth) and char == "\\" and position + 1 < len(entry):
            parts.append(entry[position + 1])
            position += 1
        elif quoted:
            quoted = char != '"'
        elif depth:
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif char == '"':
            quoted = True
        elif char == "(":
            depth = 1
        elif char in "<>":
            angle = char == "<"
        position += 1
    return "".join(parts)


def _is_bare_address(entry: str, match: re.Match[str], value: str) -> bool:
    """Whether ``value`` is an address and the rest of ``entry`` is only a ``(comment)``."""
    rest = entry[: match.start()] + entry[match.end() :]
    if re.sub(r"\([^()]*\)", "", rest).strip() or re.search(r"[\s<>]", value.strip()):
        return False
    return _parse_mailbox(value)[0] is not None


def _fill_addresses(text: str, values: Mapping[str, object], *, header: str = "the address header") -> str:
    """Fill an address header such as ``Cc: {advisor_name} <{advisor_email}>``.

    An entry that is one placeholder on its own (``{advisor}``) is filled as it
    is and may hold several addresses. In any other entry each value is quoted
    for where it stands (see :func:`_fill_address_entry`), and the entry must
    then be exactly one mailbox, so a value such as ``Lee, Ann`` or
    ``x@x.org>, <y@y.org`` cannot add a recipient. Entries that come out empty
    are left out.

    Raises:
        TemplateError: a placeholder has no value, or an entry does not give
            one address.
    """
    filled_entries: list[str] = []
    for entry in _address_entries(text):
        entry = entry.strip(" \t")
        whole = _PLACEHOLDER.fullmatch(entry)
        if whole is not None and whole["name"]:
            filled = _substitute(whole, values, escape_html=False)  # checked as an address list later
        else:
            filled = _fill_address_entry(entry, values).strip(" \t")
            mailbox, reason = _parse_mailbox(filled) if filled.strip() else (True, "")
            if mailbox is None:
                raise TemplateError(
                    f"invalid address in {header}: {entry!r} gives {filled!r}, which is not one address ({reason})"
                )
        if filled.strip():
            filled_entries.append(filled)
    return ", ".join(filled_entries)


def _fill_header(name: str, text: str, values: Mapping[str, object]) -> str:
    """Fill a header value: address headers with :func:`_fill_addresses`, others with :func:`fill`."""
    if name in ADDRESS_HEADERS:
        return _fill_addresses(text, values, header=name)
    return fill(text, values)


def _list_unsubscribe_size(text: str) -> int:
    """The number of ``<URI>`` entries in a ``list_unsubscribe`` template.

    Raises:
        TemplateError: the template is not ``<...>`` entries separated by
            commas, which no row could fix.
    """
    masked = _PLACEHOLDER.sub("x", text)
    if re.fullmatch(r"\s*<[^<>\s]+>(?:\s*,\s*<[^<>\s]+>)*\s*", masked) is None:
        hint = "" if masked.lstrip().startswith("<") else f"; write it in angle brackets: <{text.strip()}>"
        raise TemplateError(f"list_unsubscribe must be one or more <URI> separated by commas, without spaces{hint}")
    return masked.count("<")


def _column_key(text: str) -> str:
    """``text`` for a loose match with column names.

    It is NFKC-normalized, without invisible characters, with runs of spaces
    and ``-`` as ``_``, and casefolded.
    """
    text = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")
    return re.sub(r"[\s-]+", "_", text.strip()).casefold()


def _brace_issues(text: str | None, columns: Collection[str], where: str) -> list[Issue]:
    """Brace text in ``text`` that looks like another tool's placeholder syntax.

    ``{{first_name}}`` (a literal here, a placeholder in mailmerge and Jinja)
    gives a warning when ``first_name`` is a column. Other brace text whose
    name matches a column once spacing, case, hyphens and invisible
    characters are ignored, such as ``{ first_name }``, ``{First Name}`` or
    ``{first_name.title}``, gives an error, since it would be sent as written.
    The name ends at the first ``|``, ``.``, ``!`` or ``[``, never at ``:``,
    so CSS such as ``{ color: red }`` is not taken for a ``color`` column.
    Jinja ``{% ... %}`` and ``{# ... #}`` give one warning.
    """
    if not text:
        return []
    # A column usable as a placeholder wins over one that only looks alike.
    usable = sorted(columns, key=lambda column: (bool(re.fullmatch(r"[A-Za-z_]\w*", column)), column), reverse=True)
    keys: dict[str, str] = {}
    for name in usable:
        keys.setdefault(_column_key(name), name)
    issues: list[Issue] = []
    jinja = _JINJA.search(text)
    if jinja:
        note = f"{jinja.group()!r} is Jinja syntax, which this tool does not run; it is sent as written"
        issues.append(Issue(None, "warning", note, where=where))
    masked = _PLACEHOLDER.sub(lambda m: "\0" * len(m.group()) if m["name"] else m.group(), text)
    for match in _BRACES.finditer(masked):
        token = match.group()
        literal = _PLACEHOLDER.fullmatch(token)
        if literal is not None and literal["literal"]:
            if re.split(r"[!|]", literal["literal"], maxsplit=1)[0] in columns:
                note = f"{token} produces the literal text {token[1:-1]!r}; write {token[1:-1]} to insert the value"
                issues.append(Issue(None, "warning", note, where=where))
            continue
        column = keys.get(_column_key(re.split(r"[|.!\[]", token.strip("{}"), maxsplit=1)[0]))
        if column is None:
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", column):
            hint = f"did you mean {{{column}}}?"
        else:
            name = re.sub(r"\W+", "_", column).strip("_")
            hint = f"rename the column {column!r} to {name if re.match(r'[A-Za-z_]', name) else '_' + name} to use it"
        note = f"{token} is not a placeholder and would be sent as written; {hint}"
        issues.append(Issue(None, "error", note, where=where))
    return list(dict.fromkeys(issues))


def _link_fields(text: str | None) -> set[str]:
    """Placeholders inside a web link in ``text`` that are inserted without ``!url``."""
    if not text:
        return set()
    found: set[str] = set()
    for link in _LINK.finditer(text):
        found |= {m["name"] for m in _PLACEHOLDER.finditer(link.group()) if m["name"] and m["conv"] != "url"}
    return found


class _Context(NamedTuple):
    """Where a placeholder stands in an HTML body."""

    kind: str  # "text", "attr", "css" (a style), "script" or "tag" (inside a tag, outside any value)
    tag: str = ""  # the element, lower case; "" right after "<"
    attr: str = ""  # the attribute holding the placeholder, lower case
    quote: str | None = None  # the attribute value's quote character, None when unquoted
    at_start: bool = False  # only spaces come before it in the attribute value


_TEXT = _Context("text")

# Attributes whose value is a link a reader follows, and those that load a file.
_LINK_ATTRIBUTES = frozenset({"href", "action", "formaction", "cite", "longdesc", "xlink:href"})
_SOURCE_ATTRIBUTES = frozenset({"src", "background", "poster", "lowsrc", "dynsrc"})
_LINK_SCHEMES = ("http", "https", "mailto", "tel")
_SOURCE_SCHEMES = ("http", "https", "cid")

# One attribute of a start tag: its name, then a double-quoted, single-quoted or unquoted value.
_ATTRIBUTE = re.compile(r"""([^\s"'>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?""")

# What a filled unquoted attribute value may hold, and what a value inside a style may hold.
_UNQUOTED_VALUE = re.compile(r"[^\s\"'=<>`]+")
_STYLE_CHARACTER = re.compile(r"[^\w\s#.,%-]")

# Characters a browser removes from the ends of a URL, and those it removes everywhere in it.
_URL_PADDING = "".join(map(chr, range(0x21)))
_URL_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")


class _TagScanner(HTMLParser):
    """The start tags of an HTML body and the content of its ``<style>`` and ``<script>`` elements, by offset."""

    def __init__(self, markup: str) -> None:
        super().__init__(convert_charrefs=False)
        self._scan_lines = [0, *(match.end() for match in re.finditer("\n", markup))]
        self.scan_tags: list[tuple[int, int, str, str]] = []  # start, end, tag name, the tag as written
        self.scan_content: list[tuple[int, int, str]] = []  # start, end and tag of <style>/<script> content
        self.scan_open: tuple[str, int] | None = None  # an open <style> or <script>, and where its content starts

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._scan_lines[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        start = self._offset()
        written = self.get_starttag_text() or ""
        self.scan_tags.append((start, start + len(written), tag, written))
        if tag in ("style", "script") and self.scan_open is None:
            self.scan_open = (tag, start + len(written))

    def handle_endtag(self, tag: str) -> None:
        if self.scan_open is not None and tag == self.scan_open[0]:
            self.scan_content.append((self.scan_open[1], self._offset(), tag))
            self.scan_open = None


@functools.lru_cache(maxsize=128)
def _html_contexts(markup: str) -> Mapping[int, _Context]:
    """Where each placeholder of an HTML body stands, keyed by the offset of its match.

    Placeholders missing from the result, as for markup the parser cannot
    read, are in text.
    """
    scanner = _TagScanner(markup)
    try:
        scanner.feed(markup)
        scanner.close()
    except Exception:  # noqa: BLE001 - unreadable markup: every value is escaped as text
        return {}
    if scanner.scan_open is not None:
        scanner.scan_content.append((scanner.scan_open[1], len(markup), scanner.scan_open[0]))
    contexts: dict[int, _Context] = {}
    for match in _PLACEHOLDER.finditer(markup):
        if not match["name"]:
            continue
        position = match.start()
        context = _TEXT
        if markup.endswith(("<", "</"), 0, position):
            context = _Context("tag")
        for start, end, tag, written in scanner.scan_tags:
            if start <= position < end:
                context = _attribute_context(written, position - start, tag)
                break
        for start, end, tag in scanner.scan_content:
            if start <= position < end:
                context = _Context("css" if tag == "style" else "script", tag)
        contexts[position] = context
    return contexts


def _attribute_context(written: str, position: int, tag: str) -> _Context:
    """Where a placeholder at ``position`` in the start tag ``written`` stands."""
    name_end = re.match(r"<\s*[^\s/>]*", written)
    for attribute in _ATTRIBUTE.finditer(written, name_end.end() if name_end else 1):
        for group, quote in ((2, '"'), (3, "'"), (4, None)):
            start = attribute.start(group)
            if start != -1 and start <= position < attribute.end(group):
                name = attribute.group(1).lower()
                kind = "script" if name.startswith("on") else "css" if name == "style" else "attr"
                return _Context(kind, tag, name, quote, not written[start:position].strip())
    return _Context("tag", tag)


def _html_placeholders(markup: str) -> list[tuple[re.Match[str], _Context]]:
    """Each placeholder of an HTML body (literals left out) and where it stands."""
    contexts = _html_contexts(markup)
    return [(m, contexts.get(m.start(), _TEXT)) for m in _PLACEHOLDER.finditer(markup) if m["name"]]


def _check_html_placeholders(markup: str, label: str) -> None:
    """Refuse placeholders that no value could fill safely: inside a tag but outside values, or ``!raw`` there.

    Raises:
        TemplateError: naming the placeholder and the tag.
    """
    for match, context in _html_placeholders(markup):
        placeholder = match.group()
        if context.kind == "tag":
            where = (
                f"inside the <{context.tag}> tag but not in an attribute value"
                if context.tag
                else "right after '<', where a tag name goes"
            )
            raise TemplateError(
                f"{label}: {placeholder} is {where}; placeholders can fill text and attribute values only"
            )
        if match["conv"] == "raw" and context.kind != "text":
            where = f"the {context.attr}= attribute" if context.attr else f"a <{context.tag}> element"
            raise TemplateError(f"{label}: {placeholder} can only be used in text, not in {where}")


def _url_scheme(value: str) -> str:
    """The scheme a browser reads from a URL, in lower case, or ``""`` for a relative URL."""
    cleaned = re.sub(r"[\t\n\r]", "", value).strip(_URL_PADDING)
    match = _URL_SCHEME.match(cleaned)
    return match.group(1).lower() if match else ""


def _value_problem(match: re.Match[str], value: str, context: _Context) -> str:
    """Why ``value`` cannot fill the placeholder ``match`` where it stands in an HTML body, or ``""``."""
    placeholder = match.group()
    where = f"{context.attr}= of <{context.tag}>"
    if context.kind == "attr" and context.at_start and match["conv"] != "url" and value.strip():
        link = context.attr in _LINK_ATTRIBUTES
        schemes = _LINK_SCHEMES if link else _SOURCE_SCHEMES if context.attr in _SOURCE_ATTRIBUTES else ()
        if schemes and _url_scheme(value) not in schemes:
            named = ", ".join(f"{scheme}:" for scheme in schemes[:-1]) + f" or {schemes[-1]}:"
            return (
                f"{placeholder} is the {'link' if link else 'address'} in {where}, and {value!r} is not an {named} URL"
            )
    if context.kind == "css":
        bad = _STYLE_CHARACTER.search(value)
        if bad:
            return (
                f"{placeholder} is inside a style, and {value!r} contains {bad.group()!r}; only letters, digits, "
                "spaces and # . , % - are allowed there"
            )
    if context.kind in ("attr", "css") and context.attr and context.quote is None:
        filled = html.escape(value)
        if not _UNQUOTED_VALUE.fullmatch(filled):
            bad = re.search(r"[\s=<>`]", filled)
            reason = (
                "is empty"
                if bad is None
                else "contains a space"
                if bad.group() == " "
                else ("contains whitespace" if bad.group().isspace() else f"contains {bad.group()!r}")
            )
            return (
                f"{placeholder} fills the unquoted attribute {where}, and {value!r} {reason}; quote it in the "
                f'template: {context.attr}="{placeholder}"'
            )
    return ""


def _fill_html(markup: str, values: Mapping[str, object]) -> str:
    """Fill an HTML body: each value is HTML-escaped and checked for where it stands.

    ``{field!raw}`` values are inserted as they are (the template only allows
    them in text).

    Raises:
        TemplateError: a placeholder has no value, or a value is not allowed
            where it stands (see :func:`_value_problem`).
    """
    contexts = _html_contexts(markup)

    def repl(match: re.Match[str]) -> str:
        value = _substitute(match, values, escape_html=False)
        if match["literal"] is not None or match["conv"] == "raw":
            return value
        problem = _value_problem(match, value, contexts.get(match.start(), _TEXT))
        if problem:
            raise TemplateError(problem)
        return html.escape(value)

    return _PLACEHOLDER.sub(repl, markup)


def _html_value_issues(markup: str, where: str) -> list[Issue]:
    """Warnings about placeholders in unquoted attributes and in scripts."""
    notes = []
    for match, context in _html_placeholders(markup):
        placeholder = match.group()
        if context.kind in ("attr", "css") and context.quote is None:
            notes.append(
                f"{placeholder} fills the unquoted attribute {context.attr}= of <{context.tag}>, so a value with a "
                f'space fails its row; quote it: {context.attr}="{placeholder}"'
            )
        elif context.kind == "script":
            inside = f"the {context.attr}= attribute of <{context.tag}>" if context.attr else "a <script> element"
            notes.append(f"{placeholder} is in {inside}; mail clients do not run scripts, and many remove them")
    return [Issue(None, "warning", note, where=where) for note in dict.fromkeys(notes)]


@dataclass(frozen=True)
class RenderedMessage:
    """A template filled in for one recipient (not yet a MIME message)."""

    to: str
    subject: str
    text: str
    html: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    images: dict[str, Path] = field(default_factory=dict)  # Content-ID -> file shown by <img src="cid:...">


@dataclass(frozen=True, init=False)
class Template:
    """A message template: a subject, a plain-text and/or HTML body, and headers.

    At least one of ``text`` or ``html`` is required. When only ``html`` is
    given, a plain-text alternative is generated automatically, because
    multipart/alternative messages are more accessible (screen readers,
    text-only clients) and are treated better by spam filters than HTML-only
    mail.

    Pass every argument by keyword. Positional arguments still work but are
    deprecated and raise a :class:`DeprecationWarning`, because
    ``Template("Hi", "<p>x</p>")`` reads as an HTML body but is sent as text.

    A template is immutable and hashable: ``headers`` is a read-only mapping,
    so a header cannot be changed after it has been checked.

    Args:
        subject: Subject line; may contain placeholders.
        text: Plain-text body; may contain placeholders.
        html: HTML body; may contain placeholders in text and attribute
            values. Values are HTML-escaped and checked for where they stand
            (see the module documentation); ``{field!raw}`` inserts markup.
        headers: Headers other than Subject: :data:`ADDRESS_HEADERS`,
            :data:`EXTRA_HEADERS` such as ``Feedback-ID``, and any ``X-``
            header; may contain placeholders.
        name: Label used for this template in logs and experiment assignments.
        image_dir: Folder of the local images the HTML shows. An
            ``<img src="logo.png">`` is then sent inside the message
            (``cid:``), from a file in this folder or below it.
    """

    subject: str
    text: str | None = None
    html: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    name: str = "default"
    image_dir: Path | None = None

    def __init__(
        self,
        *args: Any,
        subject: str | None = None,
        text: str | None = None,
        html: str | None = None,
        headers: Mapping[str, str] | None = None,
        name: str = "default",
        image_dir: str | Path | None = None,
    ) -> None:
        if args:
            order = ("subject", "text", "html", "headers", "name")
            if len(args) > len(order):
                raise TypeError(f"Template takes at most {len(order)} arguments ({len(args)} given)")
            warnings.warn(
                "passing Template arguments by position is deprecated and will stop working in a later release; "
                "use keywords, e.g. Template(subject=..., text=..., html=...)",
                DeprecationWarning,
                stacklevel=2,
            )
            passed: dict[str, Any] = dict(zip(order, args, strict=False))
            keywords = {"subject": subject, "text": text, "html": html, "headers": headers}
            for key in passed:
                if keywords.get(key) is not None or (key == "name" and name != "default"):
                    raise TypeError(f"Template got multiple values for argument {key!r}")
            subject = passed.get("subject", subject)
            text = passed.get("text", text)
            html = passed.get("html", html)
            headers = passed.get("headers", headers)
            name = passed.get("name", name)
        if subject is None:
            raise TypeError("Template needs subject=")
        if text is None and html is None:
            raise TemplateError("a template needs a text body, an HTML body, or both")
        if not subject.strip():
            raise TemplateError(f"template {name!r} has an empty subject")
        if html is not None and text is not None and not text.strip():
            text = None  # generated from the HTML, instead of an empty text part
        if html is not None:
            _check_html_placeholders(html, f"template {name!r}")
        html_blank = html is not None and not _shows_content(html)
        if (text is None or not text.strip()) and (html is None or html_blank):
            raise TemplateError(f"template {name!r} has an empty body")
        if html_blank:
            raise TemplateError(
                f"template {name!r}: the HTML body shows no text or images; leave html out to send plain text only"
            )
        normalized: dict[str, str] = {}
        for key, value in (headers or {}).items():
            canonical = header_name(key)
            if canonical == "Subject":
                raise TemplateError("give the subject as subject=, not as a header")
            if canonical.lower() in {k.lower() for k in normalized}:
                raise TemplateError(f"template {name!r} sets the {canonical} header twice")
            normalized[canonical] = value
        for header, value in [("Subject", subject), *normalized.items()]:
            try:
                _check_header_value(header, value)
            except TemplateError as exc:
                raise TemplateError(f"template {name!r}: {exc}") from None
        object.__setattr__(self, "subject", subject)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "html", html)
        object.__setattr__(self, "headers", MappingProxyType(normalized))
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "image_dir", None if image_dir is None or html is None else Path(image_dir))

    def __hash__(self) -> int:
        return hash((self.subject, self.text, self.html, tuple(self.headers.items()), self.name, self.image_dir))

    def __reduce__(self) -> tuple[Any, ...]:
        # A mappingproxy cannot be pickled or deep-copied; rebuild from a plain dict.
        fields = {k: getattr(self, k) for k in ("subject", "text", "html", "name", "image_dir")}
        return (_rebuild_template, (type(self), fields, dict(self.headers)))

    @property
    def fields(self) -> set[str]:
        """All placeholder names used anywhere in this template."""
        found = placeholders(self.subject) | placeholders(self.text) | placeholders(self.html)
        for value in self.headers.values():
            found |= placeholders(value)
        return found

    def lint(
        self, records: Sequence[Mapping[str, object]] | None = None, *, allow_literal_braces: bool = False
    ) -> list[Issue]:
        """Look for likely mistakes in this template; nothing is raised.

        :func:`mail_merge` runs this for every template before sending and
        reports what it returns: a run stops on any ``error``. With
        ``records``, the column names and values are checked too.

        Checks:

        * placeholder syntax from other tools, when ``records`` are given:
          ``{ first_name }``, ``{First Name}`` or ``{first_name.title}`` for a
          column ``first_name`` is an error, because it would be sent as
          written; ``{{first_name}}`` (literal text here) and Jinja
          ``{% ... %}`` are warnings. ``allow_literal_braces=True`` turns
          this check off.
        * a placeholder inside a web link (``https://x.org/?e={email}``) whose
          value in some record has a character that changes the link, such as
          ``+``, ``&``, ``#`` or a space: a warning suggesting ``{email!url}``.
        * an HTML body that is mostly images (fewer than 5 words of text),
          ``<img>`` without ``alt``, ``<html>`` without ``lang``, and layout
          tables (no ``<th>``) without ``role="presentation"``, and an HTML
          body without a text version whose generated text part would be
          empty.
        * text and HTML bodies that use different placeholders, other than
          those in the subject.
        * a body whose first line looks like a header (``Cc: ...``), which is
          sent as text.

        Returns:
            :class:`Issue` objects with ``where`` set to ``template 'NAME'``.
        """
        where = f"template {self.name!r}"
        issues: list[Issue] = []
        if records and not allow_literal_braces:
            columns = set().union(*(record.keys() for record in records))
            for text in (self.subject, self.text, self.html, *self.headers.values()):
                issues += _brace_issues(text, columns, where)
        if self.html is not None:
            issues += _html_issues(self.html, where)
            issues += _html_value_issues(self.html, where)
            if self.image_dir is None:
                for src in dict.fromkeys(src for _, _, src in _local_images(self.html)):
                    note = (
                        f"<img src={src!r}> has no web address, so recipients see no image; use an https: address, "
                        "or image_dir= to send local images inside the message"
                    )
                    issues.append(Issue(None, "warning", note, where=where))
            if self.text is None and not html_to_text(self.html).strip():
                note = (
                    "the plain-text part made from the HTML body is empty; add a text version, or check for an "
                    "unclosed <style> or <script>"
                )
                issues.append(Issue(None, "warning", note, where=where))
            if self.text is not None:
                shown = placeholders(self.subject)  # every reader sees the subject
                only_html = sorted(placeholders(self.html) - placeholders(self.text) - shown)
                only_text = sorted(placeholders(self.text) - placeholders(self.html) - shown)
                sides = [
                    f"only the {kind} has {', '.join('{' + name + '}' for name in names)}"
                    for kind, names in (("HTML", only_html), ("text", only_text))
                    if names
                ]
                if sides:
                    note = (
                        f"the text and HTML bodies use different placeholders: {'; '.join(sides)}; readers whose "
                        "client shows the other version do not see these values"
                    )
                    issues.append(Issue(None, "warning", note, where=where))
        for kind, body in (("text", self.text), ("HTML", self.html)):
            first = next((line.strip() for line in (body or "").split("\n") if line.strip()), "")
            if ":" in first and _is_header_name(first.split(":", 1)[0]):
                issues.append(
                    Issue(
                        None,
                        "warning",
                        f"the {kind} body starts with {first[:60]!r}, which is sent as text, not as a header; "
                        "headers go in the header block at the top of the template file, which needs a Subject: "
                        "line when load_template is given subject=",
                        where=where,
                    )
                )
        if records:
            for name in sorted(_link_fields(self.text) | _link_fields(self.html)):
                unsafe = [
                    (row, str(record[name]))
                    for row, record in enumerate(records, start=1)
                    if record.get(name) is not None and _URL_UNSAFE.search(str(record[name]))
                ]
                if unsafe:
                    row, value = unsafe[0]
                    issues.append(
                        Issue(
                            None,
                            "warning",
                            f"{{{name}}} is inside a link, and {len(unsafe)} row(s) have a value with characters "
                            f"that change the link, such as row {row}: {value!r}; write {{{name}!url}} to "
                            "percent-encode the value",
                            where=where,
                        )
                    )
        return issues

    @property
    def _fields_without_fallback(self) -> set[str]:
        """Placeholder names used at least once without a ``|fallback``."""
        found = _without_fallback(self.subject) | _without_fallback(self.text) | _without_fallback(self.html)
        for value in self.headers.values():
            found |= _without_fallback(value)
        return found

    def render(self, record: Mapping[str, object], *, to_field: str = "email") -> RenderedMessage:
        """Fill in the template for one recipient record.

        Raises:
            TemplateError: if a placeholder has no value, the recipient address
                is missing, a header would contain a line break or another
                control or bidirectional control character, the subject is
                blank, or an HTML value is not allowed where it stands (such
                as a ``javascript:`` link).
        """
        if to_field not in record or not str(record[to_field] or "").strip():
            raise TemplateError(f"record has no value in the address column {to_field!r}")
        to = str(record[to_field]).strip()
        subject = fill(self.subject, record, escape_html=False)
        headers = {k: _fill_header(k, v, record) for k, v in self.headers.items()}
        for name, value in [("To", to), ("Subject", subject), *headers.items()]:
            _check_header_value(name, value)
        if not subject.strip():
            raise TemplateError("the Subject is empty once the placeholders are filled in")
        html_body = _fill_html(self.html, record) if self.html is not None else None
        if self.text is not None:
            text_body = fill(self.text, record, escape_html=False)
            if not text_body.strip() and html_body is not None:
                text_body = html_to_text(html_body)  # as for a blank text template, instead of an empty part
        else:
            text_body = html_to_text(html_body or "")
        if not text_body.strip() and (html_body is None or not _HtmlFacts.of(html_body).images):
            raise TemplateError("the message body is empty once the placeholders are filled in")
        if self.text is not None and html_body is not None and not _shows_content(html_body):
            html_body = None  # blank for this row: clients would show it instead of the text
        images: dict[str, Path] = {}
        if html_body is not None and self.image_dir is not None:
            html_body, images = _embed_images(html_body, self.image_dir)
        return RenderedMessage(to=to, subject=subject, text=text_body, html=html_body, headers=headers, images=images)


def template_sha256(tpl: Template) -> str:
    """A fingerprint of what a template sends: the SHA-256 (hex) of its subject, bodies and headers.

    The local images it embeds count too, by content. The name is left out,
    so renaming a template keeps its fingerprint. Send logs and experiment
    records store it to show which version was sent.
    """
    content: dict[str, Any] = {
        "subject": tpl.subject,
        "text": tpl.text,
        "html": tpl.html,
        "headers": dict(tpl.headers),
    }
    images = {}
    if tpl.html is not None and tpl.image_dir is not None:
        for _, _, src in _local_images(tpl.html):
            try:
                images[src] = _file_sha256(_image_path(src, tpl.image_dir))
            except (TemplateError, OSError):  # a placeholder in the name, or a file validation reports
                continue
    if images:
        content["images"] = images
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _local_images(markup: str) -> list[tuple[int, int, str]]:
    """The ``src`` of each ``<img>`` that names a local file: its start and end offsets, and its value.

    A value with a scheme (``https:``, ``cid:``, ``data:``), a ``//host``
    address and an empty one are not local.
    """
    if "<img" not in markup.lower():
        return []
    scanner = _TagScanner(markup)
    try:
        scanner.feed(markup)
        scanner.close()
    except Exception:  # noqa: BLE001 - unreadable markup is left as it is
        return []
    found = []
    for start, _, tag, written in scanner.scan_tags:
        if tag != "img":
            continue
        for attribute in _ATTRIBUTE.finditer(written, len("<img")):
            if attribute.group(1).lower() != "src":
                continue
            for group in (2, 3, 4):
                if attribute.start(group) != -1:
                    src = html.unescape(attribute.group(group)).strip()
                    if src and not re.match(r"[A-Za-z][A-Za-z0-9+.-]+:|//|#", src):  # C:\\x.png is a (refused) path
                        found.append((start + attribute.start(group), start + attribute.end(group), src))
            break
    return found


def _image_path(src: str, image_dir: Path) -> Path:
    """The file a local ``src`` names, which must be inside ``image_dir``."""
    path = Path(urllib.parse.unquote(src))
    root = image_dir.resolve()
    target = (root / path).resolve()
    if path.is_absolute() or path.drive or not target.is_relative_to(root):
        raise TemplateError(f"image {src!r} is outside the template's folder ({image_dir}); put it in that folder")
    if not target.is_file():
        raise TemplateError(f"image not found: {target}; a local <img src> is read from the template's folder")
    return target


def _file_sha256(path: Path) -> str:
    stat = path.stat()
    return _hash_file(path, stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=512)
def _hash_file(path: Path, modified: int, size: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _embed_images(markup: str, image_dir: Path) -> tuple[str, dict[str, Path]]:
    """``markup`` with each local image as ``cid:ID``, and the file of each ID.

    An ID comes from the file's content, so an image used twice is sent once.
    """
    images: dict[str, Path] = {}
    for start, end, src in reversed(_local_images(markup)):
        path = _image_path(src, image_dir)
        try:
            cid = f"{_file_sha256(path)[:32]}@image"
        except OSError as exc:
            raise TemplateError(f"image {src!r} cannot be read: {exc}") from None
        images[cid] = path
        markup = f"{markup[:start]}cid:{cid}{markup[end:]}"
    return markup, images


def _rebuild_template(cls: type[Template], fields: dict[str, Any], headers: dict[str, str]) -> Template:
    return cls(headers=headers, **fields)


def _split_header_block(raw: str, source: str, *, subject_given: bool = False) -> tuple[dict[str, str], str]:
    """Split an optional leading ``Header: value`` block from the body.

    A header block is recognised only when the first line starts with one of
    :data:`ALLOWED_HEADERS` or an ``X-`` header, so a body that begins with
    "Note: ..." is not misread. With ``subject_given`` (``load_template(...,
    subject=...)``) the block must also have a ``Subject:`` line, so a letter
    that starts with "Cc: Dean Lee" stays body text. Inside a header block
    every line must be a header a template may set, which turns typos such as
    ``Subjcet:`` into clear errors instead of silent body text.

    Lines end at a line feed only, so a vertical tab or form feed stays inside
    its header value, where the header checks refuse it.
    """
    raw = raw.lstrip("\ufeff")
    lines = [line for line in re.split(r"(?<=\n)", raw) if line]
    first = lines[0].split(":", 1)[0] if lines and ":" in lines[0] else ""
    if not first or not _is_header_name(first):
        return {}, raw
    if subject_given:
        block = itertools.takewhile(str.strip, lines)
        if not any(line.split(":", 1)[0].strip().lower() == "subject" for line in block):
            return {}, raw
    headers: dict[str, str] = {}
    for index, line in enumerate(lines):
        if not line.strip():
            return headers, "".join(lines[index + 1 :])
        if line[0] in " \t":
            raise TemplateError(
                f"{source}, line {index + 1}: headers cannot continue on the next line; put each header on one line"
            )
        key, sep, value = line.partition(":")
        if not sep:
            raise TemplateError(
                f"{source}, line {index + 1}: expected 'Name: value' or a blank line before the body, "
                f"got {line.strip()!r}"
            )
        try:
            canonical = header_name(key)
        except TemplateError as exc:
            raise TemplateError(f"{source}, line {index + 1}: {exc}") from None
        if canonical in headers:
            raise TemplateError(f"{source}, line {index + 1}: {canonical} is already set on an earlier line")
        headers[canonical] = value.strip()
    raise TemplateError(f"{source}: header block must be followed by a blank line and a body")


def load_template(
    path: str | Path,
    *,
    html_path: str | Path | None = None,
    subject: str | None = None,
    name: str | None = None,
    encoding: str = "utf-8-sig",
) -> Template:
    """Load a template from a file.

    The file may start with a header block followed by a blank line::

        Subject: Your invitation, {first_name}
        Reply-To: study-team@example.org

        Dear {first_name}, ...

    Files ending in ``.html``, ``.htm`` or ``.xhtml`` are treated as HTML
    bodies, and ``.md`` or ``.markdown`` as Markdown, which is converted to an
    HTML body (this needs the ``markdown`` extra: ``pip install
    "email-merge-tool[markdown]"``). Anything else is plain text. Local images
    in the HTML (``<img src="logo.png">``) are read from the folder of the
    HTML or Markdown file and sent inside the message. Pass ``html_path`` to pair a
    plain-text template with an HTML version (headers are read from ``path``).
    For template text held in a string, bytes or an open file, use
    :func:`parse_template`.

    Args:
        path: Template file.
        html_path: Optional HTML body to send alongside the text body.
        subject: Subject to use if the file has no ``Subject:`` header. A
            header block at the top of the file is then read only if it has a
            ``Subject:`` line; otherwise the whole file is the body.
        name: Template label; defaults to the file name without extension.
        encoding: Encoding of the files. The default, ``utf-8-sig``, reads
            UTF-8 with or without a byte-order mark.

    Raises:
        TemplateError: a file is missing or not in ``encoding``, ``path``
            looks like template text rather than a file name, or the
            template is not valid.
    """
    if isinstance(path, str) and ("\n" in path or "\r" in path):
        raise TemplateError(
            "load_template takes a file name, and this looks like template text; use parse_template(text)"
        )
    path = Path(path)
    suffix = path.suffix.lower()
    fmt = "html" if suffix in _HTML_SUFFIXES else "markdown" if suffix in _MARKDOWN_SUFFIXES else "text"
    if html_path is not None and fmt != "text":
        kind = "HTML" if fmt == "html" else "Markdown, which gives the HTML body"
        raise TemplateError(f"html_path was given but the main template is already {kind}")
    return _parse(
        _read(path, encoding),
        str(path),
        fmt=fmt,
        html_raw=None if html_path is None else _read(Path(html_path), encoding),
        html_label=str(html_path),
        subject=subject,
        name=name or path.stem,
        image_dir=Path(html_path or path).parent,
    )


def parse_template(
    source: str | bytes | IO[str] | IO[bytes],
    *,
    name: str = "default",
    html: str | bytes | IO[str] | IO[bytes] | None = None,
    subject: str | None = None,
    format: Literal["text", "html", "markdown"] = "text",
    encoding: str = "utf-8-sig",
    image_dir: str | Path | None = None,
) -> Template:
    """Build a template from template text, as :func:`load_template` does from a file.

    Use it for templates kept in code, in a database or uploaded through a web
    form. The text may start with a header block, as a template file may::

        tpl = parse_template("Subject: Hello {first_name}\n\nDear {first_name},\n", name="hello")

    Args:
        source: The template text: a string, bytes, or an open file (text or
            binary). Bytes are decoded with ``encoding``.
        name: Template label, used in error messages, logs and experiment
            assignments.
        html: An HTML body to send alongside a text template, in the same
            forms as ``source``. It may not have a header block.
        subject: Subject to use if the text has no ``Subject:`` header (see
            :func:`load_template`).
        format: ``"text"`` for a plain-text body, ``"html"`` for an HTML body
            or ``"markdown"`` for Markdown (see :func:`load_template`).
        encoding: Encoding of bytes and binary files.
        image_dir: Folder of the local images the HTML shows, which are then
            sent inside the message. Do not set it for templates from people
            you do not trust: they could name any file in it.

    Raises:
        TemplateError: the text cannot be decoded, or the template is not
            valid.
    """
    if format not in ("text", "html", "markdown"):
        raise TemplateError(f"format must be 'text', 'html' or 'markdown', not {format!r}")
    label = f"template {name!r}"
    if html is not None and format != "text":
        raise TemplateError(f"{label}: html= pairs an HTML body with a text template, and format is {format!r}")
    html_label = f"{label} (html=)"
    return _parse(
        _decode(source, encoding, label),
        label,
        fmt=format,
        html_raw=None if html is None else _decode(html, encoding, html_label),
        html_label=html_label,
        subject=subject,
        name=name,
        image_dir=None if image_dir is None else Path(image_dir),
    )


def _parse(
    raw: str,
    label: str,
    *,
    fmt: str,
    html_raw: str | None,
    html_label: str,
    subject: str | None,
    name: str,
    image_dir: Path | None,
) -> Template:
    """A template from its text: an optional header block, then the body in format ``fmt``."""
    headers, body = _split_header_block(raw, label, subject_given=subject is not None)
    subj = headers.pop("Subject", None) or subject
    if not subj:
        raise TemplateError(f"{label}: no subject; add a 'Subject:' line at the top or pass subject=")
    if fmt == "markdown":
        body = _markdown_to_html(body, label)
    text_body, html_body = (body, None) if fmt == "text" else (None, body)
    if html_raw is not None:
        html_headers, html_body = _split_header_block(html_raw, html_label)
        if html_headers:
            raise TemplateError(f"{html_label}: put the headers in {label}, not in the HTML body")
    return Template(subject=subj, text=text_body, html=html_body, headers=headers, name=name, image_dir=image_dir)


def _markdown_to_html(body: str, label: str) -> str:
    """The HTML of a Markdown body, with its placeholders kept as written.

    The conversion happens before placeholders are filled in, so a value with
    ``*`` or ``[`` in it is shown as typed, and values are escaped as in any
    HTML template.
    """
    try:
        markdown = importlib.import_module("markdown")
    except ImportError:
        raise TemplateError(
            f'{label}: Markdown templates need the markdown extra: pip install "email-merge-tool[markdown]"'
        ) from None
    key = "x"
    while f"{key}0ph" in body:
        key += "x"
    written: list[str] = []

    def hide(match: re.Match[str]) -> str:
        written.append(match.group())
        return f"{key}{len(written) - 1}ph"

    converted: str = markdown.markdown(_PLACEHOLDER.sub(hide, body), extensions=["tables", "sane_lists"])
    return re.sub(rf"{key}(\d+)ph", lambda match: written[int(match.group(1))], converted)


def _read(path: Path, encoding: str) -> str:
    try:
        return path.read_text(encoding=encoding)
    except FileNotFoundError:
        raise TemplateError(f"template file not found: {path}") from None
    except UnicodeDecodeError as exc:
        raise TemplateError(
            f"{path} is not valid {encoding} ({exc.reason} at byte {exc.start}); pass encoding="
        ) from None


def _decode(source: object, encoding: str, label: str) -> str:
    """Template text from a string, bytes or an open file."""
    if isinstance(source, Path):
        raise TemplateError(
            f"{label}: parse_template takes template text; use load_template({str(source)!r}) for a file"
        )
    data = source.read() if hasattr(source, "read") else source
    if isinstance(data, (bytes, bytearray, memoryview)):
        try:
            data = bytes(data).decode(encoding)
        except UnicodeDecodeError as exc:
            raise TemplateError(
                f"{label} is not valid {encoding} ({exc.reason} at byte {exc.start}); pass encoding="
            ) from None
    if not isinstance(data, str):
        raise TemplateError(f"{label}: expected template text, bytes or an open file, got {type(data).__name__}")
    return re.sub(r"\r\n?", "\n", data)  # as reading a file in text mode does; web forms send CRLF


# Elements that may stand in <head>; any other start tag ends it (its tags are optional in HTML).
_HEAD_CONTENT = frozenset({"base", "link", "meta", "noscript", "script", "style", "template", "title", "html", "head"})


def _end_head(tag: str, hidden: list[str]) -> None:
    """Take a ``<head>`` without its end tag off the open ``hidden`` elements when ``tag`` starts the body."""
    if tag == "body":
        hidden.clear()
    elif hidden == ["head"] and tag not in _HEAD_CONTENT:
        hidden.pop()


def _close_hidden(tag: str, hidden: list[str]) -> None:
    if tag in hidden:
        while hidden.pop() != tag:
            pass


def _feed(parser: HTMLParser, markup: str) -> None:
    """Parse ``markup``; TemplateError for a declaration Python 3.10's parser cannot read (such as ``<![x]>``)."""
    try:
        parser.feed(markup)
        parser.close()
    except AssertionError as exc:
        raise TemplateError(f"the HTML body cannot be read: {exc}") from None


class _HtmlFacts(HTMLParser):
    """What an HTML body shows: its words of visible text, images, and accessibility attributes."""

    _HIDDEN = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.words = 0
        self.images = 0
        self.images_without_alt = 0
        self.html_without_lang = False
        self.tables_without_role = 0
        self.header_cells = 0
        self._facts_hidden: list[str] = []  # open elements whose content is not shown

    @classmethod
    def of(cls, markup: str) -> _HtmlFacts:
        facts = cls()
        _feed(facts, markup)
        return facts

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = {name for name, _ in attrs}
        _end_head(tag, self._facts_hidden)
        if tag in self._HIDDEN:
            self._facts_hidden.append(tag)
        elif tag == "img":
            self.images += 1
            self.images_without_alt += "alt" not in names
        elif tag == "html":
            self.html_without_lang = "lang" not in names
        elif tag == "table":
            self.tables_without_role += "role" not in names
        elif tag == "th":
            self.header_cells += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN:
            _close_hidden(tag, self._facts_hidden)

    def handle_data(self, data: str) -> None:
        if not self._facts_hidden:
            self.words += len(data.split())


def _shows_content(markup: str) -> bool:
    """Whether an HTML body shows any text or image."""
    facts = _HtmlFacts.of(markup)
    return bool(facts.words or facts.images)


def _html_issues(markup: str, where: str) -> list[Issue]:
    """Warnings about an HTML body: mostly images, and missing alt, lang and table roles."""
    facts = _HtmlFacts.of(markup)
    notes = []
    if facts.images and facts.words < 5:
        notes.append(
            f"the HTML body is mostly images ({facts.words} word(s) of text); spam filters score image-only mail "
            "higher, and readers who block images see nothing"
        )
    if facts.images_without_alt:
        notes.append(
            f"{facts.images_without_alt} <img> tag(s) have no alt attribute, so screen readers read out the file "
            'name; describe each image in alt, or use alt="" for decorative images'
        )
    if facts.html_without_lang:
        notes.append(
            "the <html> tag has no lang attribute, so screen readers may use the wrong language; add one, such as "
            '<html lang="en">'
        )
    if facts.tables_without_role and not facts.header_cells:
        notes.append(
            f"{facts.tables_without_role} <table> tag(s) have no role and the HTML has no <th>, so they look like "
            'layout tables; add role="presentation" so screen readers do not announce rows and columns'
        )
    return [Issue(None, "warning", note, where=where) for note in notes]


# An HTML comment, Outlook's conditional blocks included; an unclosed one runs to the end.
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)

# Inline styles that hide an element from readers, as preheaders use.
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|mso-hide\s*:\s*all", re.IGNORECASE)

# Elements that have no end tag.
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


class _TextExtractor(HTMLParser):
    """The text of an HTML body laid out as plain text.

    Block elements become line breaks or blank lines, list items get ``-`` or
    their number, the cells of a table row are joined by `` | ``, links are
    followed by their address, and images by their ``alt`` text. Scripts,
    styles, the head and hidden elements are left out.

    Attributes are named ``_txt_*`` because HTMLParser keeps private state of
    its own under other ``_`` names, which differ between Python versions.
    """

    # Elements set off by a blank line, and those that start a new line.
    _PARAGRAPH = frozenset("p h1 h2 h3 h4 h5 h6 table blockquote pre hr dl figure ul ol".split())
    _LINE = frozenset(
        "div li tr dt dd section article header footer main nav aside address center caption figcaption details "
        "summary form fieldset".split()
    )
    _SKIP = frozenset({"script", "style", "head", "title", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._txt_out: list[str] = []
        self._txt_owed = 0  # line breaks to write before the next text
        self._txt_skip: list[str] = []  # open elements whose content is left out
        self._txt_hidden: tuple[str, int] | None = None  # a hidden element's tag and nesting depth
        self._txt_links: list[tuple[str, list[str]]] = []  # each open <a>: its href and the text it shows
        self._txt_lists: list[list[Any]] = []  # each open list: its tag and the last item number
        self._txt_tables: list[bool] = []  # each open table: whether the current row has shown text
        self._txt_separator = False  # a cell started after one with text: write " | " before more text
        self._txt_pre = 0

    def text(self) -> str:
        lines = [line.rstrip() for line in "".join(self._txt_out).split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n") + "\n"

    def _break(self, count: int) -> None:
        self._txt_owed = max(self._txt_owed, count)

    def _emit(self, text: str, *, indent: bool = False) -> None:
        """Write ``text`` after any owed line breaks; spaces at the start of a line are dropped."""
        out = self._txt_out
        if not self._txt_pre and not indent and (self._txt_owed or not out or out[-1].endswith((" ", "\n"))):
            text = text.lstrip(" ")
        if not text:
            return
        if self._txt_owed and out:
            out.append("\n" * self._txt_owed)
        self._txt_owed = 0
        out.append(text)

    def _show(self, data: str) -> None:
        """Write text from the document, after the separator a new table cell owes."""
        if not data.strip():
            self._emit(data)
            return
        if self._txt_separator:
            self._txt_separator = False
            at_line_start = self._txt_owed or not self._txt_out or self._txt_out[-1].endswith("\n")
            if not at_line_start:
                self._emit(" | ")
        if self._txt_tables:
            self._txt_tables[-1] = True
        for _, shown in self._txt_links:
            shown.append(data)
        self._emit(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag == "body":
            self._txt_skip.clear()  # also ends a <head> that was never closed
            return
        if self._txt_hidden is not None:
            hidden, depth = self._txt_hidden
            if tag == hidden and tag not in _VOID:
                self._txt_hidden = (hidden, depth + 1)
            return
        if tag in self._SKIP:
            self._txt_skip.append(tag)
            return
        _end_head(tag, self._txt_skip)
        if self._txt_skip:
            return
        if "hidden" in values or _HIDDEN_STYLE.search(values.get("style", "")):
            if tag not in _VOID:
                self._txt_hidden = (tag, 1)
            return
        if tag == "br":
            if self._txt_owed:
                self._txt_owed += 1
            else:
                self._txt_out.append("\n")
            return
        if tag in ("td", "th"):
            if self._txt_tables and self._txt_tables[-1]:
                self._txt_separator = True
            return
        if tag in ("ul", "ol"):
            self._break(1 if self._txt_lists else 2)
            start = values.get("start", "").strip()
            self._txt_lists.append([tag, int(start) - 1 if start.isdigit() else 0])
        elif tag in self._PARAGRAPH:
            self._break(2)
        elif tag in self._LINE:
            self._break(1)
        if tag == "table":
            self._txt_tables.append(False)
        elif tag == "tr":
            self._txt_separator = False
            if self._txt_tables:
                self._txt_tables[-1] = False
        elif tag == "pre":
            self._txt_pre += 1
        elif tag == "li":
            indent = "  " * max(0, len(self._txt_lists) - 1)
            if self._txt_lists and self._txt_lists[-1][0] == "ol":
                self._txt_lists[-1][1] += 1
                self._emit(f"{indent}{self._txt_lists[-1][1]}. ", indent=True)
            else:
                self._emit(f"{indent}- ", indent=True)
        elif tag == "img":
            alt = " ".join(values.get("alt", "").split())
            if alt:
                self._show(f" {alt} ")
        elif tag == "a":
            self._txt_links.append((values.get("href", ""), []))
        elif tag == "hr":
            self._emit("-" * 20)
            self._break(2)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._txt_hidden is not None:
            hidden, depth = self._txt_hidden
            if tag == hidden:
                self._txt_hidden = (hidden, depth - 1) if depth > 1 else None
            return
        if tag in self._SKIP:
            _close_hidden(tag, self._txt_skip)
            return
        if self._txt_skip or tag in _VOID:
            return
        if tag in ("ul", "ol"):
            self._break(1 if len(self._txt_lists) > 1 else 2)
            if self._txt_lists:
                self._txt_lists.pop()
        elif tag in self._PARAGRAPH:
            self._break(2)
        elif tag in self._LINE:
            self._break(1)
        if tag == "table" and self._txt_tables:
            self._txt_tables.pop()
        elif tag == "pre":
            self._txt_pre = max(0, self._txt_pre - 1)
        elif tag == "a" and self._txt_links:
            href, parts = self._txt_links.pop()
            shown = " ".join("".join(parts).split())
            target = _link_target(href)
            if target and target != shown and f"mailto:{target}" != shown:
                self._show(f" ({target})" if shown else f" {target}")

    def handle_data(self, data: str) -> None:
        if self._txt_skip or self._txt_hidden is not None:
            return
        self._show(data if self._txt_pre else re.sub(r"\s+", " ", data))


def _link_target(href: str) -> str:
    """What the plain text shows for a link to ``href``: a web address, a mail address, a phone number, or ``""``."""
    href = href.strip()
    scheme, colon, rest = href.partition(":")
    scheme = scheme.lower() if colon else ""
    if scheme in ("http", "https"):
        return href
    if scheme == "mailto":
        return urllib.parse.unquote(rest.split("?", 1)[0])
    if scheme == "tel":
        return rest
    return ""  # a fragment, a relative link, javascript: and other schemes mean nothing in plain text


def html_to_text(markup: str) -> str:
    """Produce a readable plain-text version of an HTML body.

    Paragraphs, headings and tables are separated by blank lines, and
    ``<div>``, ``<br>`` and table rows start new lines. List items start with
    ``-`` or their number, and the cells of a table row are joined by
    `` | `` (empty spacer cells are left out). Links are kept as
    ``text (url)``; a ``mailto:`` link shows the address and a ``tel:`` link
    the number, while ``javascript:``, relative and ``#`` links show only
    their text. Images show their ``alt`` text. Scripts, styles, the
    ``<head>``, comments (Outlook's conditional blocks included) and elements
    hidden with ``display:none``, ``mso-hide:all`` or ``hidden``, such as a
    preheader, are left out.
    """
    parser = _TextExtractor()
    _feed(parser, _COMMENT.sub("", markup))
    return parser.text()
