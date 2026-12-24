"""A password or token that does not show up in logs, tracebacks or the terminal."""

from __future__ import annotations

import hmac

__all__ = ["Secret"]


class Secret:
    """A secret text whose ``str()`` and ``repr()`` are masked.

    :class:`~email_merge_tool.SMTPConfig` takes one wherever it takes a
    password. :meth:`reveal` gives the text back.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"a secret must be text, not {type(value).__name__}")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    def __hash__(self) -> int:
        return hash(self._value)

    def __repr__(self) -> str:
        return "Secret('***')"

    def __str__(self) -> str:
        return "***"


def reveal(value: str | Secret) -> str:
    return value.reveal() if isinstance(value, Secret) else value
