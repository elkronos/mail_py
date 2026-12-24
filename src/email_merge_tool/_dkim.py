"""DKIM signatures (RFC 6376) for a relay that does not sign, with dkimpy (the ``dkim`` extra)."""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from email import message_from_bytes
from pathlib import Path
from typing import Any

from ._secret import Secret, reveal
from .errors import EmailMergeError

__all__ = ["DKIMConfig"]

# The headers to sign when a message has them (RFC 6376 section 5.4.1), and
# the ones Gmail and Yahoo require under the signature for one-click unsubscribe.
_SIGNED = (
    "From Sender Reply-To To Cc Subject Date Message-ID MIME-Version Content-Type Content-Transfer-Encoding "
    "List-Id List-Unsubscribe List-Unsubscribe-Post Feedback-ID"
).split()


@dataclass(frozen=True)
class DKIMConfig:
    """How :class:`~email_merge_tool.SMTPTransport` signs each message.

    Only for a server that does not sign mail for your domain; Gmail,
    Microsoft 365 and the sending services do it themselves. Needs the
    ``dkim`` extra: ``pip install "email-merge-tool[dkim]"``.

    Args:
        selector: The selector of the key: ``mail`` for a public key
            published at ``mail._domainkey.example.org``.
        domain: The signing domain, which DMARC compares with ``From``.
        private_key: The private key in PEM form, as a file or as a
            :class:`Secret` holding its text.
    """

    selector: str
    domain: str
    private_key: str | Path | Secret = field(repr=False)

    def __post_init__(self) -> None:
        for name in ("selector", "domain"):
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", getattr(self, name)):
                raise ValueError(f"DKIM {name} {getattr(self, name)!r} is not a DNS name")
        if isinstance(self.private_key, str) and ("-----BEGIN" in self.private_key or "\n" in self.private_key):
            raise ValueError("private_key is the path of a key file; for the key itself pass Secret(text)")

    def sign(self, message: bytes) -> bytes:
        """``message``, as sent, with a ``DKIM-Signature`` header in front.

        Raises:
            EmailMergeError: the extra is missing, or the key cannot be read or used.
        """
        try:
            dkim: Any = importlib.import_module("dkim")
        except ImportError:
            raise EmailMergeError('DKIM signing needs the dkim extra: pip install "email-merge-tool[dkim]"') from None
        try:
            key = self.private_key
            pem = reveal(key).encode() if isinstance(key, Secret) else Path(key).read_bytes()
        except OSError as exc:
            raise EmailMergeError(f"the DKIM key {self.private_key} cannot be read: {exc.strerror or exc}") from None
        present = {name.lower() for name in message_from_bytes(message).keys()}
        try:
            signature: bytes = dkim.sign(
                message,
                self.selector.encode("ascii"),
                self.domain.encode("ascii"),
                pem,
                canonicalize=(b"relaxed", b"relaxed"),
                include_headers=[name.lower().encode() for name in _SIGNED if name.lower() in present],
            )
        except Exception as exc:  # noqa: BLE001 - dkimpy raises its own, binascii and parser errors for a bad key
            raise EmailMergeError(f"DKIM signing failed: {exc or type(exc).__name__}") from None
        return signature + message
