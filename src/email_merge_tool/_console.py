"""Terminal output that cannot stop a run."""

from __future__ import annotations

import os
import sys
import unicodedata
from typing import TextIO

# Joiners and direction marks that emoji, Persian and Hebrew text need.
_HARMLESS = "\u200c\u200d\u200e\u200f"


def printable(text: str) -> str:
    """``text`` with the characters that control a terminal shown as escapes; line breaks and tabs stay.

    Data can hold terminal escape sequences, which could hide or fake output,
    and bidirectional overrides, which can disguise an address.
    """
    if text.isascii() and text.replace("\n", "").replace("\t", "").isprintable():
        return text
    return "".join(c if _shown(c) else c.encode("unicode_escape", "surrogatepass").decode("ascii") for c in text)


def _shown(char: str) -> bool:
    if char in "\n\t" or char in _HARMLESS:
        return True
    kind = unicodedata.category(char)
    return kind not in ("Cc", "Cs", "Zl", "Zp") and not (kind == "Cf" and char < "\U00010000")


def one_line(text: str) -> str:
    return " ".join(printable(text).split())


def say(*parts: object, file: TextIO | None = None) -> None:
    """Print a line, escaped by :func:`printable`; a closed or broken output is ignored.

    While a run sends, a closed pipe (``| head``) or a full disk under a
    redirect must not stop it between a message and its log line.
    """
    stream = file if file is not None else sys.stdout
    if stream is None:  # pythonw has no console
        return
    text = printable(" ".join(str(part) for part in parts))
    try:
        print(text, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        try:
            print(text.encode(encoding, "backslashreplace").decode(encoding), file=stream, flush=True)
        except (OSError, ValueError):
            pass
    except (OSError, ValueError):
        _discard(stream)


def _discard(stream: TextIO) -> None:
    """Send what is left in a broken stream nowhere, so Python does not fail on it when it exits."""
    try:
        fd = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, fd)
        os.close(null)
    except (OSError, ValueError):
        pass
