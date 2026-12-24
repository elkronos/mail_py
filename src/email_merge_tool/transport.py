"""Ways to deliver messages: real SMTP, or a dry run that writes ``.eml`` files."""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.errors import MessageError
from email.message import EmailMessage, Message
from email.utils import getaddresses
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO, TypeVar, runtime_checkable

from ._dkim import DKIMConfig
from ._files import make_private_dir, open_private, refuse_link, write_private
from ._secret import Secret, reveal
from .errors import EmailMergeError
from .message import wire_bytes

if TYPE_CHECKING:
    from .merge import MergeReport

__all__ = [
    "PRESETS",
    "SERVICE_LOGINS",
    "SMTPConfig",
    "Transport",
    "SMTPTransport",
    "DryRunTransport",
    "PermanentSendError",
    "UncertainSendError",
    "FatalSendError",
    "AccountRefusedError",
    "TransportError",
    "RunStoppedError",
]

logger = logging.getLogger(__name__)

_E = TypeVar("_E", bound=BaseException)

#: Known providers: host, port, security. Password (basic) authentication must
#: be allowed on the account; see the "Sending" docs page for provider notes.
PRESETS: dict[str, tuple[str, int, str]] = {
    # Gmail requires an app password (2-Step Verification on) for SMTP.
    "gmail": ("smtp.gmail.com", 465, "ssl"),
    # Outlook.com / Hotmail and Microsoft 365 use STARTTLS on 587, not port 465.
    "outlook": ("smtp-mail.outlook.com", 587, "starttls"),
    "office365": ("smtp.office365.com", 587, "starttls"),
    # Sending services. Their login is not the From address; see SERVICE_LOGINS.
    "brevo": ("smtp-relay.brevo.com", 587, "starttls"),
    "mailgun": ("smtp.mailgun.org", 587, "starttls"),
    "mailgun-eu": ("smtp.eu.mailgun.org", 587, "starttls"),
    "postmark": ("smtp.postmarkapp.com", 587, "starttls"),
    "sendgrid": ("smtp.sendgrid.net", 587, "starttls"),
}

#: What to log in with at the services where it is not the sender's address.
SERVICE_LOGINS: dict[str, str] = {
    "brevo": "the SMTP login shown under SMTP & API",
    "mailgun": "the SMTP user of your domain, such as postmaster@mg.example.org",
    "mailgun-eu": "the SMTP user of your domain, such as postmaster@mg.example.org",
    "postmark": "your server API token, the same as the password",
    "sendgrid": "the word apikey, with an API key as the password",
    "ses": "the user name of your SES SMTP credentials",
}


def _service(name: str) -> tuple[str, int, str]:
    """The host, port and security of a preset, or of ``ses:REGION`` (Amazon SES)."""
    service, _, region = name.strip().lower().partition(":")
    if service == "ses":
        if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region):
            raise ValueError(
                "Amazon SES needs its region: --service ses:eu-west-1 (from_service('ses:eu-west-1', ...))"
            )
        return f"email-smtp.{region}.amazonaws.com", 587, "starttls"
    if region or service not in PRESETS:
        raise ValueError(
            f"unknown service {name!r}; choose from {', '.join(sorted(PRESETS))} or ses:REGION, or give a host"
        )
    return PRESETS[service]


class PermanentSendError(EmailMergeError):
    """This one message cannot be delivered (e.g. 5xx: recipient rejected).

    Attributes:
        smtp_code: The server's reply code, when a reply caused the error.
        smtp_error: The text of that reply.
    """

    def __init__(self, *args: object, smtp_code: int | None = None, smtp_error: str = "") -> None:
        super().__init__(*args)
        self.smtp_code = smtp_code
        self.smtp_error = smtp_error


class UncertainSendError(PermanentSendError):
    """The connection failed after the message data was sent.

    The server may already have accepted and queued the message, so it is not
    retried: a retry here is how one person ends up with several copies.
    """


class FatalSendError(EmailMergeError):
    """The run cannot continue (e.g. authentication failed).

    Attributes:
        report: The :class:`~email_merge_tool.MergeReport` of the run up to
            the stop, when :func:`~email_merge_tool.mail_merge` raised this:
            who was sent the message, who was not, and the warnings. ``None``
            when the error comes from calling a transport directly.
    """

    report: MergeReport | None = None


class TransportError(FatalSendError):
    """The transport raised an exception that is not one of this package's send errors.

    :func:`~email_merge_tool.mail_merge` stops the run with this error, and
    the original exception is its ``__cause__``. The message being sent is
    logged ``uncertain``, because the transport may have sent it before it
    failed.
    """


class RunStoppedError(FatalSendError):
    """The run stopped because ``should_stop`` asked it to, between two messages.

    The message being sent when the request came was finished and logged
    first. ``report`` holds the results up to the stop; resume continues.
    """


class AccountRefusedError(FatalSendError):
    """The server refuses every message from this account, such as after a quota runs out.

    Raised for a sending quota or rate limit (enhanced status 5.4.5, a reply
    that mentions a quota, rate or limit with an X.1.x, X.2.x, X.4.x or X.7.x
    status that does not name the recipient's mailbox, such as Microsoft's
    5.1.90 daily recipient limit, Microsoft's SubmissionQuotaExceeded), a
    Microsoft STOREDRV.Submission refusal (sending as another address, an
    account blocked for spam), a login the server asks for while sending
    (530, 535), or a sender address it refuses (5xx to MAIL FROM, except 552
    for size). Sending more would fail the same way. The message that met
    the reply was not sent.

    Attributes:
        smtp_code: The server's reply code.
        smtp_error: The text of that reply.
    """

    def __init__(self, *args: object, smtp_code: int | None = None, smtp_error: str = "") -> None:
        super().__init__(*args)
        self.smtp_code = smtp_code
        self.smtp_error = smtp_error


@dataclass
class SMTPConfig:
    """Connection settings for an SMTP server.

    Args:
        host: Server name.
        port: Port (465 for implicit TLS, 587 for STARTTLS, 25 for relays).
        security: ``"ssl"`` (implicit TLS), ``"starttls"``, or ``"none"``
            (only for a local relay or test server; credentials are refused).
        username: Login name; ``None`` to skip authentication.
        password: Login secret (for Gmail, an app password), as text or a
            :class:`~email_merge_tool.Secret`.
        timeout: Socket timeout in seconds.
        oauth2_token: An OAuth 2.0 access token to log in with instead of a
            password (SASL XOAUTH2, which Microsoft and Google use), or a
            function that returns one. The function is called for every
            connection, so a token that expires during a long run is renewed.
        ca_file: PEM file of certificate authorities to trust besides the
            system's, for a server with a certificate of your organization.

    Raises:
        ValueError: a value is out of range, or a login would go over an
            unencrypted connection.
    """

    host: str
    port: int
    security: str = "starttls"
    username: str | None = None
    password: str | Secret | None = None
    timeout: float = 30.0
    oauth2_token: str | Secret | Callable[[], str | Secret] | None = None
    ca_file: str | Path | None = None

    def __post_init__(self) -> None:
        if self.security not in {"ssl", "starttls", "none"}:
            raise ValueError("security must be 'ssl', 'starttls' or 'none'")
        if not isinstance(self.host, str) or not self.host.strip() or re.search(r"[\s/@]", self.host):
            raise ValueError(f"host must be a server name such as smtp.example.org, not {self.host!r}")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValueError(f"port must be a whole number from 1 to 65535, not {self.port!r}")
        if not isinstance(self.timeout, (int, float)) or not 0 < self.timeout < float("inf"):
            raise ValueError(f"timeout must be a number of seconds above 0, not {self.timeout!r}")
        if self.oauth2_token is not None and self.password:
            raise ValueError("give a password or oauth2_token, not both")
        if self.oauth2_token is not None and not self.username:
            raise ValueError("oauth2_token needs username, the mailbox the token is for")
        if self.security == "none" and self.oauth2_token is not None:
            raise ValueError("refusing to send a token over an unencrypted connection")
        if self.security == "none" and self.password:
            raise ValueError("refusing to send a password over an unencrypted connection")

    @classmethod
    def from_service(
        cls, service: str, username: str | None = None, password: str | Secret | None = None, **options: Any
    ) -> SMTPConfig:
        """Settings for a named provider in :data:`PRESETS`, or ``ses:REGION`` for Amazon SES.

        ``options`` are other settings, such as ``oauth2_token`` or ``timeout``.
        """
        host, port, security = _service(service)
        return cls(host, port, security, username, password, **options)

    def __repr__(self) -> str:  # never show the password in logs or tracebacks
        return (
            f"SMTPConfig(host={self.host!r}, port={self.port}, security={self.security!r}, "
            f"username={_shown_login(self)!r}, password={'***' if self.password else None}"
            f"{', oauth2_token=***' if self.oauth2_token is not None else ''})"
        )


@runtime_checkable
class Transport(Protocol):
    """What :func:`~email_merge_tool.mail_merge` needs from a transport, built in or your own.

    ``open()`` is called once before the first message and ``close()`` once
    at the end, also when the run stops with an error. ``send(message)``
    delivers one message to the addresses in its ``To``, ``Cc`` and ``Bcc``
    headers; :func:`~email_merge_tool.wire_bytes` gives the bytes SMTP would
    transmit, without ``Bcc``. What ``send`` does sets the recipient's status:

    * Return ``None`` (or an empty mapping): delivered, ``sent``.
    * Return ``{address: (code, reply)}``: delivered to everyone except these
      recipients. The row is ``sent``, or ``failed``/``bounced`` when its
      ``To`` address is among them. An entry keyed by one of the message's
      recipients is a refusal whatever its value (a ``[code, reply]`` list or
      a ``"550 5.1.1 ..."`` string is read the same way), except a 2xx code,
      which means that recipient was accepted. Other entries, and
      return values that are not mappings (such as a provider's response),
      are ignored.
    * Raise :class:`PermanentSendError`: this message was not delivered; the
      run goes on. Pass the reply as ``smtp_code=`` and ``smtp_error=`` so a
      bounce (such as ``550``, ``"5.1.1 no such user"``) is recorded as
      ``bounced``.
    * Raise :class:`UncertainSendError`: it may have been delivered (the
      request went out, the answer did not come back); logged ``uncertain``
      and never sent again.
    * Raise :class:`FatalSendError` (or :class:`AccountRefusedError`): stop
      the run; this message was not sent and resume sends it.
    * Any other exception stops the run with :class:`TransportError`, and
      the message is logged ``uncertain``.

    ``send`` should retry temporary failures itself; ``mail_merge`` does not.
    A transport that only previews sets the attribute ``delivers = False``,
    as :class:`DryRunTransport` does, and ``mail_merge`` then runs a dry run.
    A transport that can set the envelope sender (where bounces go) takes
    it as a keyword argument, ``send(message, envelope_from=None)``, as
    :class:`SMTPTransport` does; ``mail_merge(envelope_from=...)`` needs one.
    A transport that knows the largest message it can send sets
    ``size_limit`` (bytes) by the end of ``open()``, as
    :class:`SMTPTransport` does from the server's EHLO SIZE; ``mail_merge``
    then stops before the first send if a message is larger.
    """

    def open(self) -> None: ...

    def send(self, message: EmailMessage) -> Mapping[str, tuple[int, bytes | str]] | None: ...

    def close(self) -> None: ...


class _DataPhase:
    """Track whether the whole message has been written to an SMTP connection.

    ``smtplib``'s ``sendmail`` calls the connection's ``data()`` method
    once MAIL and RCPT have succeeded, and ``data()`` writes twice: the DATA
    command, then the message ending in ``"\\r\\n.\\r\\n"``. Shadowing ``data()``
    and ``send()`` on this one instance marks the second write as sent when it
    starts. A write that fails with an OSError did not hand over the end of
    the message, which clears the mark. An interrupt such as Ctrl-C can come
    after the last bytes left, so it does not. While the mark is set the
    server may have the message. The socket timeout is raised for the
    server's reply to it.
    """

    def __init__(self, smtp: smtplib.SMTP, timeout: float | None) -> None:
        self.sent = False
        self.hooked = False  # False for a connection without data() and send(), such as a test double
        self._smtp = smtp
        self._timeout = timeout

    def __enter__(self) -> _DataPhase:
        smtp = self._smtp
        original_data = getattr(smtp, "data", None)
        original_send = getattr(smtp, "send", None)
        if original_data is None or original_send is None:
            return self
        self.hooked = True

        def data(msg: Any) -> Any:
            writes = 0
            sock: Any = None
            previous: float | None = None

            def send(payload: Any) -> None:
                nonlocal writes, sock, previous
                writes += 1
                self.sent = writes == 2  # the DATA command, then the message itself
                try:
                    original_send(payload)
                except OSError:
                    self.sent = False
                    raise
                if writes == 2:
                    sock = getattr(smtp, "sock", None)
                    previous = sock.gettimeout() if sock is not None else None
                    if previous is not None:
                        sock.settimeout(None if self._timeout is None else max(previous, self._timeout))

            setattr(smtp, "send", send)  # noqa: B010 - shadows the method on this instance only
            try:
                return original_data(msg)
            finally:
                vars(smtp).pop("send", None)
                current = getattr(smtp, "sock", None)
                if previous is not None and current is not None and current is sock:  # still connected
                    current.settimeout(previous)

        setattr(smtp, "data", data)  # noqa: B010 - shadows the method on this instance only
        return self

    def __exit__(self, *exc: object) -> None:
        vars(self._smtp).pop("data", None)
        vars(self._smtp).pop("send", None)


def _envelope(message: Message) -> tuple[str, list[str], set[str]]:
    """The envelope sender and recipients, chosen as ``smtplib``'s ``send_message`` does.

    The sender is the ``Sender`` address, or else the ``From`` address. The
    recipients are every address in ``To``, ``Bcc`` and ``Cc``. A message with
    one block of ``Resent-`` headers uses those instead. The third item holds
    the main recipients: the ``To`` addresses, or every recipient if there
    are none.
    """
    resent = message.get_all("Resent-Date")
    if resent is None:
        prefix = ""
    elif len(resent) == 1:
        prefix = "Resent-"
    else:
        raise ValueError("message has more than one 'Resent-' header block")
    sender = message[prefix + "Sender"] if prefix + "Sender" in message else message[prefix + "From"]
    fields = [message[prefix + name] for name in ("To", "Bcc", "Cc") if message[prefix + name] is not None]
    recipients = [address for _, address in getaddresses(fields)]
    to = message[prefix + "To"]
    main = {address for _, address in getaddresses([to])} & set(recipients) if to is not None else set()
    return getaddresses([sender])[0][1], recipients, main or set(recipients)


def _flatten(message: Message, *, utf8: bool = False, eight_bit: bool = True) -> bytes:
    """The message as transmitted: ``Bcc`` removed and CRLF line endings.

    ``smtplib`` flattens with ``mangle_from_=True``, which turns body lines
    starting ``From `` into ``>From ``; that quoting belongs to mbox files,
    not SMTP. Without ``eight_bit``, 8-bit text parts are re-encoded (base64
    or quoted-printable) so the result is 7-bit. Preflight serializes with the
    same function, :func:`email_merge_tool.message.wire_bytes`.
    """
    return wire_bytes(message, utf8=utf8, seven_bit=not eight_bit)


def _wire(smtp: smtplib.SMTP, message: Message, sender: str, recipients: list[str]) -> tuple[bytes, list[str]]:
    """The bytes to send to this server, and the MAIL options they need."""
    smtp.ehlo_or_helo_if_needed()
    if not "".join([sender, *recipients]).isascii():
        if not smtp.has_extn("smtputf8"):
            raise smtplib.SMTPNotSupportedError(
                "an address needs internationalized email (SMTPUTF8), which the server does not offer"
            )
        return _flatten(message, utf8=True), ["SMTPUTF8", "BODY=8BITMIME"]
    payload = _flatten(message)
    if payload.isascii():
        return payload, []
    if smtp.has_extn("8bitmime"):
        return payload, ["BODY=8BITMIME"]  # RFC 6152: 8-bit data must be declared
    return _flatten(message, eight_bit=False), []


def _text(reply: bytes | str) -> str:
    return reply.decode("utf-8", "replace") if isinstance(reply, bytes) else str(reply)


def _describe_refused(refused: Mapping[str, object]) -> str:
    """``{"a@x.org": (550, b"5.1.1 no such user")}`` as ``a@x.org (550 5.1.1 no such user)``.

    A code of None (a transport's refusal without one) is left out.
    """
    parts = []
    for address, reply in refused.items():
        if isinstance(reply, tuple) and len(reply) == 2:
            reply = _text(reply[1]) if reply[0] is None else f"{reply[0]} {_text(reply[1])}"
        parts.append(f"{address} ({reply})")
    return ", ".join(parts)


def _reason(error: BaseException) -> str:
    if isinstance(error, FatalSendError) and error.__cause__ is not None:  # a failed reconnect
        return f"reconnecting failed: {_reason(error.__cause__)}"
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return f"recipient refused: {_describe_refused(error.recipients)}"
    if isinstance(error, smtplib.SMTPResponseException):
        return f"{error.smtp_code} {_text(error.smtp_error)}"
    return str(error) or type(error).__name__


#: Appended to an error's text when the other recipients of the message have it.
_OTHERS = "; the other recipients were sent the message"


def _noted(error: _E, delivered: bool) -> _E:
    """``error``, with :data:`_OTHERS` added to its text when ``delivered``; type and attributes are kept."""
    if delivered and error.args and isinstance(error.args[0], str) and not error.args[0].endswith(_OTHERS):
        error.args = (error.args[0].rstrip(".") + _OTHERS, *error.args[1:])
    return error


def _temporary(reply: tuple[int, bytes]) -> bool:
    return 400 <= reply[0] < 500


def _temporary_open_failure(error: BaseException | None) -> bool:
    """Whether connecting may work when tried again: no answer, a dropped connection, or a 4xx reply.

    A 5xx reply, a TLS failure, a refused login and a missing extension are
    left alone, because trying again meets them again.
    """
    if isinstance(error, smtplib.SMTPResponseException):  # a greeting, EHLO or AUTH reply
        return 400 <= error.smtp_code < 500
    if isinstance(error, (ssl.SSLError, smtplib.SMTPNotSupportedError)):
        return False
    return isinstance(error, OSError)  # refused, timed out, reset, or closed by the server


#: The longest wait between two tries, in seconds.
_LONGEST_BACKOFF = 300.0

#: What asks a run to stop: a function that returns true, or an event that is set.
StopSignal = Callable[[], bool] | threading.Event


def _asked_to_stop(stop: StopSignal | None) -> bool:
    if stop is None:
        return False
    return stop.is_set() if isinstance(stop, threading.Event) else bool(stop())


def _pause(seconds: float, stop: StopSignal | None) -> bool:
    """Wait, or return early when ``stop`` asks for it; returns whether it did."""
    if stop is None:
        time.sleep(seconds)
        return False
    if isinstance(stop, threading.Event):
        return stop.wait(seconds)
    while not _asked_to_stop(stop):
        if seconds <= 0:
            return False
        time.sleep(min(seconds, 0.25))
        seconds -= 0.25
    return True


_ENHANCED_STATUS = re.compile(r"\s*([245])\.(\d{1,3})\.(\d{1,3})(?!\d)")
_LIMIT_WORDS = re.compile(r"quota|\brate\b|ratelimit|\blimit|exceed|too many", re.IGNORECASE)
# "timeout exceeded" (Postfix, for an idle connection) is not a sending limit.
_TIMEOUT_WORDS = re.compile(r"time(?:d)?[ -]?(?:out|limit)(?:\s+limit)?(?:\s+exceeded)?", re.IGNORECASE)

# Enhanced status (subject, detail) pairs that name the recipient's address or
# mailbox (RFC 3463): bad, unknown or ambiguous address, moved, disabled, full.
_RECIPIENT_STATUSES = frozenset({("1", "1"), ("1", "2"), ("1", "3"), ("1", "6"), ("1", "10"), ("2", "1"), ("2", "2")})
# The ones that refuse the mailbox for good. A full mailbox (X.2.2) may take mail later.
_HARD_BOUNCES = _RECIPIENT_STATUSES - {("2", "2")}


def _account_refusal(code: int, text: str) -> str | None:
    """Why a 4xx or 5xx reply refuses the account rather than one message, or None."""
    if not 400 <= code < 600:
        return None
    quota = "The sending quota is used up; continue after it resets."
    if code in (530, 535):
        return "It asked for a login while sending; check the username and password."
    if "submissionquotaexceeded" in text.lower():  # Microsoft 365
        return quota
    if "storedrv.submission" in text.lower():  # Microsoft: SendAsDenied, OutboundSpam and the like
        return (
            "The provider refused to submit mail for this account (for example sending as another "
            "address, or a block for suspected spam); check the account."
        )
    status = _ENHANCED_STATUS.match(text)
    if status is None:
        return None
    if status.groups() == ("5", "4", "5"):  # Gmail: "Daily user sending limit exceeded"
        return quota
    _, subject, detail = status.groups()
    if (
        subject in ("1", "2", "4", "7")
        and (subject, detail) not in _RECIPIENT_STATUSES | {("2", "3")}  # 5.2.3: one message is too long
        and _LIMIT_WORDS.search(_TIMEOUT_WORDS.sub("", text))
    ):  # such as Microsoft's "550 5.1.90 ... daily limit for message recipients"
        return "It limits how much this account may send; continue later, or send more slowly."
    return None


def _unknown_user(code: int | None, status: re.Match[str] | None, text: str) -> bool:
    """A 550 without an enhanced status, or with the generic 5.1.0, whose text says the user is unknown."""
    if status is not None and (status.group(2), status.group(3)) != ("1", "0"):
        return False
    return code == 550 and _UNKNOWN_USER.search(text) is not None


def _recipient_problem(code: int | None, text: str) -> bool:
    """Whether a reply refuses the recipient's address or mailbox rather than the message or the account.

    That is an enhanced status in :data:`_RECIPIENT_STATUSES` (X.1.1, X.1.2,
    X.1.3, X.1.6, X.1.10, X.2.1, X.2.2), or a 550 that says the user is
    unknown. X.1.7 and X.1.8 are about the sender's address, and other X.1.x
    and X.2.x codes are used for account limits, so they do not count.
    """
    status = _ENHANCED_STATUS.match(text)
    if status is not None and (status.group(2), status.group(3)) in _RECIPIENT_STATUSES:
        return True
    return _unknown_user(code, status, text)


def _enhanced_status(text: str) -> str | None:
    """The enhanced status code (RFC 3463) a reply starts with, such as ``"5.1.1"``, or None."""
    status = _ENHANCED_STATUS.match(text)
    return ".".join(status.groups()) if status is not None else None


# Reply text that names an unknown recipient, for a 550 without an enhanced status code.
_UNKNOWN_USER = re.compile(
    r"\b(?:unknown (?:user|recipient|mailbox)|(?:user|recipient|mailbox) unknown|no such (?:user|recipient|mailbox)"
    r"|(?:user|recipient|mailbox|address)(?: \S+)? (?:does not|doesn't) exist|invalid (?:recipient|mailbox))\b",
    re.IGNORECASE,
)


def _bounced(code: int | None, text: str) -> bool:
    """Whether a reply refuses the recipient's mailbox for good: a hard bounce.

    That is a 5xx reply with enhanced status 5.1.1, 5.1.2, 5.1.3, 5.1.6 or
    5.1.10 (a bad, unknown or moved address) or 5.2.1 (the mailbox is
    disabled), or a 550 without an enhanced status, or with 5.1.0, whose text
    says the user is unknown. A full mailbox (5.2.2), policy refusals (5.7.x)
    and account limits that borrow other codes (Microsoft's 5.1.90 daily
    limit) are not bounces: the address exists and may take mail later.
    """
    if code is None or not 500 <= code < 600:
        return False
    status = _ENHANCED_STATUS.match(text)
    if status is not None and status.group(1) == "5" and (status.group(2), status.group(3)) in _HARD_BOUNCES:
        return True
    return _unknown_user(code, status, text)


def _reply(error: BaseException, main: set[str]) -> tuple[int | None, str]:
    """The code and text of the reply behind an error: a main recipient's, if several."""
    if isinstance(error, smtplib.SMTPRecipientsRefused) and error.recipients:
        replies = error.recipients
        code, text = next((replies[a] for a in replies if a in main), next(iter(replies.values())))
        return code, _text(text)
    if isinstance(error, smtplib.SMTPResponseException):
        return error.smtp_code, _text(error.smtp_error)
    return None, ""


def _refused_account(
    error: smtplib.SMTPException, sender: str, *, envelope: bool = False
) -> AccountRefusedError | None:
    """An :class:`AccountRefusedError` if a reply in ``error`` refuses the account.

    ``envelope`` says the sender was given as ``envelope_from``, not taken from the headers.
    """
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        replies = [(code, _text(text)) for code, text in error.recipients.values()]
    elif isinstance(error, smtplib.SMTPResponseException):
        replies = [(error.smtp_code, _text(error.smtp_error))]
    else:
        return None
    for code, text in replies:
        why = _account_refusal(code, text)
        if why is None and isinstance(error, smtplib.SMTPSenderRefused) and 500 <= code < 600 and code != 552:
            check = "the envelope sender (envelope_from, --envelope-from)" if envelope else "the From address"
            why = f"It refuses the sender address {sender}; check {check}."
        if why is not None:
            return AccountRefusedError(
                f"the server refused mail from this account ({code} {text}). {why}", smtp_code=code, smtp_error=text
            )
    return None


def _size_limit(smtp: smtplib.SMTP) -> int | None:
    """The SIZE the server announced in its EHLO reply, or None for none or ``SIZE 0`` (no fixed limit)."""
    value = str(getattr(smtp, "esmtp_features", {}).get("size", "")).strip()
    return int(value) if value.isdigit() and int(value) > 0 else None


def _shown_login(cfg: SMTPConfig) -> str | None:
    """The user name, or ``***`` when it is the password too, as for Postmark."""
    return "***" if cfg.username and cfg.password and cfg.username == reveal(cfg.password) else cfg.username


def _open_error(cfg: SMTPConfig, step: str, exc: BaseException) -> str:
    """Explain a failure in :meth:`SMTPTransport.open` by the step it happened in."""
    where = f"{cfg.host}:{cfg.port}"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        if cfg.oauth2_token is not None:
            return (
                f"login to {cfg.host} as {_shown_login(cfg)} with an OAuth2 token failed ({_reason(exc)}). "
                "Check that the token is not expired, allows SMTP sending, and is for that mailbox."
            )
        return (
            f"login to {cfg.host} failed ({_reason(exc)}). For Gmail use an app password; "
            "some providers (notably Microsoft) no longer accept passwords for SMTP."
        )
    if isinstance(exc, ssl.SSLCertVerificationError):
        return (
            f"the TLS certificate of {cfg.host} could not be verified ({exc.verify_message or exc}). "
            "Check the host name, which must be one the certificate names. If your organization signs its own "
            "certificates, name its CA file (--ca-file, ca_file=)."
        )
    if isinstance(exc, ssl.SSLError):
        if step == "connect":  # implicit TLS starts while connecting
            return (
                f"TLS with {where} failed ({exc.reason or exc}). If this port expects STARTTLS "
                "(usually 587), use --security starttls (security='starttls')."
            )
        return f"TLS with {where} failed after STARTTLS ({exc.reason or exc})."
    if step == "starttls":
        if isinstance(exc, smtplib.SMTPNotSupportedError):
            return (
                f"{where} does not offer STARTTLS, so the connection cannot be encrypted. For a relay "
                "on a network you trust, use --security none (security='none'); messages then travel unencrypted."
            )
        return f"{where} failed during STARTTLS ({_reason(exc)})."
    if step == "login":
        if isinstance(exc, UnicodeError):  # its text would quote the password
            return f"login to {cfg.host} failed: the user name or password has characters other than ASCII."
        if isinstance(exc, smtplib.SMTPNotSupportedError):
            return (
                f"{where} does not offer a login (no AUTH). For a relay that needs none, use --no-auth (username=None)."
            )
        return f"login to {cfg.host} failed ({_reason(exc)})."
    if step == "ehlo" and isinstance(exc, smtplib.SMTPHeloError):
        return f"{where} refused the EHLO and HELO greetings ({_reason(exc)})."
    if isinstance(exc, smtplib.SMTPConnectError):  # the greeting was not 220
        return f"{where} refused the connection ({_reason(exc)})."
    hint = "check the host name and port"
    if cfg.port == 465 and cfg.security != "ssl":
        hint = "port 465 usually expects implicit TLS, so use --security ssl (security='ssl')"
    return f"could not connect to {where} ({_reason(exc)}); {hint}."


def _tls_context(cfg: SMTPConfig) -> ssl.SSLContext:
    """TLS 1.2 or newer with certificate and host name checks, also trusting ``cfg.ca_file``."""
    context = ssl.create_default_context()
    context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
    if cfg.ca_file is not None:
        try:
            context.load_verify_locations(cafile=str(cfg.ca_file))
        except OSError as exc:  # ssl.SSLError for a file without certificates is one
            raise FatalSendError(f"the CA file {cfg.ca_file} cannot be used ({exc.strerror or exc})") from None
    return context


def _oauth2_token(cfg: SMTPConfig) -> str | None:
    token = cfg.oauth2_token
    if token is None:
        return None
    if callable(token):
        try:
            token = token()
        except FatalSendError:
            raise
        except Exception as exc:
            raise FatalSendError(f"could not get an OAuth2 token: {exc or type(exc).__name__}") from exc
    text = reveal(token).strip() if isinstance(token, (str, Secret)) else ""
    if not text or not text.isascii() or any(c.isspace() or ord(c) < 32 for c in text):
        raise FatalSendError("the OAuth2 token is empty or is not a single word; nothing was sent to the server")
    return text


def _xoauth2(smtp: smtplib.SMTP, username: str, token: str) -> None:
    """Log in with SASL XOAUTH2, as Google and Microsoft define it."""

    def respond(challenge: bytes | None = None) -> str:
        # On a refusal the server sends its reason as a challenge and waits for an empty answer.
        return f"user={username}\x01auth=Bearer {token}\x01\x01" if challenge is None else ""

    smtp.ehlo_or_helo_if_needed()
    if not smtp.has_extn("auth"):
        raise smtplib.SMTPNotSupportedError("SMTP AUTH extension not supported by server.")
    smtp.auth("XOAUTH2", respond)


def _trace(smtp: smtplib.SMTP, emit: Callable[[str], None]) -> list[bool]:
    """Pass the conversation to ``emit``; while the returned flag is set, what is sent is hidden."""
    hide = [False]

    def write(*args: object) -> None:
        kind = str(args[0]) if args else ""
        text = " ".join(str(a) for a in args[1:])
        if kind == "send:" and hide[0]:
            text = "(login data hidden)"
        elif kind == "send:" and len(text) > 300:
            text = f"(message, {len(text)} characters)"
        emit(f"{kind} {text}")

    smtp.set_debuglevel(1)
    setattr(smtp, "_print_debug", write)  # noqa: B010 - private in smtplib, whose own version prints passwords
    return hide


class SMTPTransport:
    """Deliver over SMTP with TLS, automatic reconnection, and retries.

    Temporary failures (SMTP 4xx replies, including a 4xx refusal of the
    ``To`` address, and dropped connections) are retried up to
    ``max_retries`` times with exponential backoff, but only until the
    message data has been sent. A connection lost after that raises :class:`UncertainSendError`
    instead, because the server may already have the message. Permanent 5xx
    replies for a recipient raise :class:`PermanentSendError` so the run can
    continue with the next person. Authentication failures raise
    :class:`FatalSendError`.

    A connection lost between messages is opened again before the next one.
    Reconnecting that fails for a reason that may pass (no answer, a dropped
    connection, a 4xx greeting) counts as one of the ``max_retries``; when
    they run out, :meth:`send` raises :class:`FatalSendError`.

    When the server accepts the message for some recipients and refuses
    others, :meth:`send` returns the refusals. A temporary refusal of a main
    (``To``) recipient is retried for the temporarily refused addresses only,
    so the others do not get a second copy. A temporary refusal of a ``Cc``
    or ``Bcc`` address alone is returned with the others and not retried.
    When a retry for the ``To`` address fails after the others were sent the
    message, the error says so ("the other recipients were sent the
    message"), and :attr:`accepted` lists them.

    Args:
        config: Server settings.
        max_retries: Retries for a temporary failure before the message data
            is sent.
        backoff: Base of the exponential delay between retries, in seconds.
        data_timeout: Seconds to wait for the server's reply after the
            message data (RFC 5321 section 4.5.3.2.6 recommends 10 minutes).
        dkim: Sign each message (see :class:`~email_merge_tool.DKIMConfig`).
        debug: Called with each line of the SMTP conversation. Login data
            and message contents are left out; addresses are not.
    """

    #: It sends mail; :func:`~email_merge_tool.mail_merge` uses it only with ``dry_run=False``.
    delivers = True

    def __init__(
        self,
        config: SMTPConfig,
        *,
        max_retries: int = 3,
        backoff: float = 2.0,
        data_timeout: float | None = 600.0,
        dkim: DKIMConfig | None = None,
        debug: Callable[[str], None] | None = None,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError(f"max_retries must be a whole number, 0 or more, not {max_retries!r}")
        if not 0 <= backoff < float("inf"):
            raise ValueError(f"backoff must be a number of seconds, 0 or more, not {backoff!r}")
        if data_timeout is not None and not data_timeout > 0:
            raise ValueError(f"data_timeout must be above 0 or None, not {data_timeout!r}")
        self.config = config
        self.max_retries = max_retries
        self.backoff = backoff
        #: ``mail_merge`` puts its ``should_stop`` here, so a wait between retries ends too.
        self.should_stop: StopSignal | None = None
        self.data_timeout = data_timeout
        self.dkim = dkim
        self.debug = debug
        #: True when the last send was interrupted (e.g. Ctrl-C) after the
        #: message was written, so it may have been delivered.
        self.unconfirmed = False
        #: While :meth:`send` raises (a send error, Ctrl-C), the recipients
        #: the server took in that call: after a partial delivery, the ``Cc``
        #: and ``Bcc`` addresses that have the message although the ``To``
        #: address does not. Empty after :meth:`send` returns.
        self.accepted: list[str] = []
        #: While :meth:`send` raises, whether a main (``To``) recipient may
        #: have the message: an attempt for it wrote the end of the message
        #: data, or the server's answer to it accepted one of them. False
        #: after :meth:`send` returns, and when every attempt for the ``To``
        #: address was refused or failed before the message data ended.
        self.transmitted = False
        #: The largest message the server accepts, in bytes, from the SIZE in
        #: its EHLO reply (RFC 1870); None until :meth:`open`, or when it
        #: states no limit.
        self.size_limit: int | None = None
        self._smtp: smtplib.SMTP | None = None

    def open(self) -> None:
        """Connect, start TLS and log in.

        Raises:
            FatalSendError: a step failed. The message names the step
                (connecting, TLS or login) and what to try.
        """
        cfg = self.config
        context = _tls_context(cfg)
        if self.dkim is not None:
            try:  # so a missing extra or a bad key stops the run before anything is sent
                self.dkim.sign(b"From: test@example.org\r\n\r\ntest\r\n")
            except EmailMergeError as exc:
                raise FatalSendError(str(exc)) from None
        token = _oauth2_token(cfg)
        smtp: smtplib.SMTP | None = None
        step = "connect"
        try:
            if cfg.security == "ssl":
                smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=context)
            else:
                smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
            hide = _trace(smtp, self.debug) if self.debug is not None else [False]
            if cfg.security == "starttls":
                step = "starttls"
                smtp.starttls(context=context)
            if cfg.username:
                step = "login"
                hide[0] = True
                if token is not None:
                    _xoauth2(smtp, cfg.username, token)
                else:
                    smtp.login(cfg.username, reveal(cfg.password or ""))
                hide[0] = False
            step = "ehlo"
            smtp.ehlo_or_helo_if_needed()  # so the server's SIZE is known before the first message
        except (OSError, smtplib.SMTPException, UnicodeError) as exc:
            if smtp is not None:
                try:
                    smtp.close()
                except OSError:
                    pass
            raise FatalSendError(_open_error(cfg, step, exc)) from (None if isinstance(exc, UnicodeError) else exc)
        self._smtp = smtp
        self.size_limit = _size_limit(smtp)

    def close(self) -> None:
        if self._smtp is not None:
            try:
                self._smtp.quit()
            except (OSError, smtplib.SMTPException):
                pass
            self._smtp = None

    def send(self, message: EmailMessage, *, envelope_from: str | None = None) -> dict[str, tuple[int, bytes]]:
        """Send one message.

        Args:
            message: The message. Its ``To``, ``Cc`` and ``Bcc`` addresses
                are the recipients.
            envelope_from: The envelope sender (``MAIL FROM``), where bounces
                go. By default it is the ``Sender`` address, or else the
                ``From`` address.

        Returns:
            Recipients the server refused while accepting the message for the
            others, as ``{address: (code, reply)}``. The message *was* sent
            when this returns, but not to these addresses, which may include
            the ``To`` address when a ``Cc`` or ``Bcc`` was accepted.

        Raises:
            PermanentSendError: the server rejected the message, or temporary
                failures persisted through ``max_retries`` retries.
            UncertainSendError: the connection failed after the message data
                was sent; the message may have been delivered.
            AccountRefusedError: the reply refuses the account (a quota, a
                rate limit, a login or the sender address), so the run
                should stop.
            FatalSendError: reconnecting failed for good: a login or TLS
                failure, or ``max_retries`` failed attempts in a row.
        """
        attempt = 0
        self.unconfirmed = False
        self.accepted = []
        self.transmitted = False
        sender, pending, main = _envelope(message)
        if envelope_from is not None:
            sender = envelope_from
        envelope = envelope_from is not None
        refused: dict[str, tuple[int, bytes]] = {}  # for good, while others were sent the message
        delivered = False  # the server has taken the message for at least one recipient
        accepted: list[str] = []  # the recipients the server took in this call
        transmitted = False  # a main recipient may have the message
        in_flight = False  # sendmail was called for main recipients and its outcome is not known yet
        phase: _DataPhase | None = None
        error: Exception
        try:
            while True:
                phase = None
                in_flight = False
                try:
                    if self._smtp is None:
                        self.open()
                    smtp = self._smtp
                    assert smtp is not None
                    payload, options = _wire(smtp, message, sender, pending)
                    if self.dkim is not None:
                        try:
                            payload = self.dkim.sign(payload)
                        except EmailMergeError as exc:
                            raise FatalSendError(str(exc)) from None
                    phase = _DataPhase(smtp, self.data_timeout)
                    holds_main = any(address in main for address in pending)
                    with phase:
                        in_flight = holds_main
                        result = smtp.sendmail(sender, pending, payload, options)
                    # `in` does not iterate the result, so this runs before anything else reads it.
                    transmitted = transmitted or any(a not in result for a in pending if a in main)
                    in_flight = False
                except smtplib.SMTPRecipientsRefused as exc:  # nobody was sent the message this time
                    in_flight = False
                    if any(code == 421 for code, _ in exc.recipients.values()):
                        self.close()  # smtplib has already dropped the connection
                    if account := _refused_account(exc, sender, envelope=envelope):
                        raise _noted(account, delivered) from exc
                    permanent = {address: reply for address, reply in exc.recipients.items() if not _temporary(reply)}
                    if permanent.keys() & main or len(permanent) == len(exc.recipients):
                        if delivered:  # a retry for the main recipient, after the others were sent it
                            refused.update(exc.recipients)
                            return refused
                        code, text = _reply(exc, main)
                        raise PermanentSendError(_reason(exc), smtp_code=code, smtp_error=text) from exc
                    refused.update(permanent)
                    pending = [address for address in pending if address not in permanent]
                    error = exc
                except smtplib.SMTPResponseException as exc:
                    if 400 <= exc.smtp_code < 600:  # a clear refusal: the server did not take it
                        in_flight = False
                    if exc.smtp_code == 421:
                        self.close()  # the server is closing the connection
                    if account := _refused_account(exc, sender, envelope=envelope):
                        raise _noted(account, delivered) from exc
                    if 500 <= exc.smtp_code < 600:
                        raise _noted(
                            PermanentSendError(_reason(exc), smtp_code=exc.smtp_code, smtp_error=_text(exc.smtp_error)),
                            delivered,
                        ) from exc
                    self.close()
                    if phase is not None and phase.sent and not 400 <= exc.smtp_code < 500:
                        # Only a 4xx reply says the server did not take the message. A
                        # reply cut short, garbled or otherwise unexpected says nothing.
                        raise _noted(
                            UncertainSendError(
                                f"unclear reply after the message was sent ({_reason(exc)}); "
                                "the server may have accepted it, so it was not sent again"
                            ),
                            delivered,
                        ) from exc
                    in_flight = False
                    error = exc
                except smtplib.SMTPNotSupportedError as exc:  # e.g. SMTPUTF8 needed but not offered
                    in_flight = False
                    raise _noted(PermanentSendError(str(exc)), delivered) from exc
                except OSError as exc:  # dropped connection, timeout, TLS failure (smtplib errors are OSErrors too)
                    self._smtp = None  # reconnect on the next attempt
                    if phase is not None and phase.sent:
                        raise _noted(
                            UncertainSendError(
                                f"connection lost after the message was sent ({str(exc) or type(exc).__name__}); "
                                "the server may have accepted it, so it was not sent again"
                            ),
                            delivered,
                        ) from exc
                    in_flight = False  # retried below, so it was not sent
                    error = exc
                except MessageError as exc:  # a header the generator cannot write
                    raise _noted(PermanentSendError(f"the message cannot be written: {exc}"), delivered) from exc
                except FatalSendError as exc:  # from open(): reconnecting failed
                    if not _temporary_open_failure(exc.__cause__):
                        _noted(exc, delivered)
                        raise
                    error = exc
                except BaseException:  # Ctrl-C and the like: let the caller log it if it may have arrived
                    self.unconfirmed = phase is not None and phase.sent
                    if self._smtp is not None:
                        try:
                            self._smtp.close()  # the conversation is out of step; do not reuse it
                        except OSError:
                            pass
                        self._smtp = None
                    raise
                else:
                    delivered = True
                    accepted.extend(address for address in pending if address not in result)
                    missed = {address: reply for address, reply in result.items() if address in main}
                    if missed and (
                        account := _refused_account(smtplib.SMTPRecipientsRefused(missed), sender, envelope=envelope)
                    ):
                        raise _noted(account, delivered)  # the main recipient did not get it; a Cc or Bcc did
                    retry = {address: reply for address, reply in result.items() if _temporary(reply)}
                    if not retry.keys() & main:
                        refused.update(result)
                        return refused
                    refused.update({address: reply for address, reply in result.items() if address not in retry})
                    pending = list(retry)  # the others have it now
                    error = smtplib.SMTPRecipientsRefused(retry)
                attempt += 1
                if attempt > self.max_retries:
                    if isinstance(error, FatalSendError):  # the server stayed out of reach
                        raise _noted(
                            FatalSendError(
                                f"lost the connection to {self.config.host}:{self.config.port} and could not "
                                f"reconnect in {self.max_retries} retries ({_reason(error.__cause__ or error)})"
                            ),
                            delivered,
                        ) from error
                    reason = f"gave up after {self.max_retries} retries: {_reason(error)}"
                    code, text = _reply(error, main)
                    raise _noted(PermanentSendError(reason, smtp_code=code, smtp_error=text), delivered) from error
                delay = min(self.backoff**attempt, _LONGEST_BACKOFF)
                logger.warning("temporary failure (%s); retrying in %.0fs", _reason(error), delay)
                if _pause(delay, self.should_stop):
                    code, text = _reply(error, main)
                    reason = f"stopped on request before another try: {_reason(error)}"
                    raise _noted(PermanentSendError(reason, smtp_code=code, smtp_error=text), delivered) from error
        except BaseException:
            if in_flight and phase is not None and (phase.sent or not phase.hooked):
                transmitted = True  # the end of the message was written, or nothing says it was not
            self.accepted = accepted
            self.transmitted = transmitted
            raise

    def __enter__(self) -> SMTPTransport:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class DryRunTransport:
    """Collect messages instead of sending them; optionally save them as ``.eml``.

    ``.eml`` files open in most mail clients, which is the most faithful way to
    preview exactly what recipients will see. Each file holds the bytes that
    would go over SMTP, ``Bcc`` included, and is named after the message's
    number and its ``To`` address, shortened with a hash past 80 characters.
    A message with an HTML part also gets an ``.html`` file for a web
    browser, and :data:`INDEX` lists every message with links to its files.

    Pass it as ``transport=`` to collect the messages or choose where they
    go; :func:`~email_merge_tool.mail_merge` treats every run with it as a
    dry run, since it sends nothing (``delivers`` is false).

    New files are readable by their owner only (mode 0o600 on POSIX, and
    0o700 for a new directory), and a symbolic link in place of a file is
    refused, since the messages hold personal data.

    The directory keeps a list of the files a dry run wrote, in
    ``.email-merge-dry-run``. The next dry run into the same directory first
    deletes those files, so the directory shows the latest run only. Other
    files in it are never touched.

    Raises:
        FatalSendError: from ``open`` or ``send``, when the directory or a
            file cannot be written.
    """

    #: The file in ``output_dir`` that lists the ``.eml`` files the last run wrote.
    MANIFEST = ".email-merge-dry-run"

    #: The page in ``output_dir`` that lists the messages of the run.
    INDEX = "email-merge-index.html"

    #: It sends nothing, so :func:`~email_merge_tool.mail_merge` treats a run with it as a dry run.
    delivers = False

    def __init__(self, output_dir: str | Path | None = None) -> None:
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.messages: list[EmailMessage] = []
        self._manifest: TextIO | None = None
        self._rows: list[str] = []

    def open(self) -> None:
        if self.output_dir is None:
            return
        try:
            make_private_dir(self.output_dir)
            manifest = self.output_dir / self.MANIFEST
            refuse_link(manifest)
            if manifest.is_file():
                for name in manifest.read_text(encoding="utf-8").splitlines():
                    if _EML_NAME.fullmatch(name):  # a plain file name this class writes, never a path
                        (self.output_dir / name).unlink(missing_ok=True)
            self._manifest = os.fdopen(open_private(manifest, os.O_WRONLY | os.O_TRUNC), "w", encoding="utf-8")
        except OSError as exc:
            raise FatalSendError(f"cannot write the dry-run messages to {self.output_dir}: {exc}") from exc

    def send(self, message: EmailMessage, *, envelope_from: str | None = None) -> dict[str, tuple[int, bytes]]:
        """Collect ``message`` and write its ``.eml`` file; ``envelope_from`` is accepted and not recorded."""
        self.messages.append(message)
        if self.output_dir is not None:
            if self._manifest is None:
                self.open()
            assert self._manifest is not None
            name = f"{len(self.messages):05d}_{_file_label(str(message['To']))}.eml"
            page = _browser_page(message)
            names = [name] if page is None else [name, name.removesuffix(".eml") + ".html"]
            try:
                self._manifest.write("".join(n + "\n" for n in names))  # listed first, so no file is left unlisted
                self._manifest.flush()
                write_private(self.output_dir / name, wire_bytes(message, keep_bcc=True))
                if page is not None:
                    write_private(self.output_dir / names[1], page)
            except (OSError, MessageError) as exc:
                raise FatalSendError(f"cannot write {self.output_dir / name}: {exc}") from exc
            links = " ".join(f'<a href="{n}">{n.rpartition(".")[2]}</a>' for n in names)  # names hold no markup
            cells = (len(self.messages), html.escape(str(message["To"])), html.escape(str(message["Subject"])), links)
            self._rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
        return {}

    def close(self) -> None:
        if self._manifest is None or self.output_dir is None:
            return
        self._manifest.close()
        self._manifest = None
        rows, self._rows = self._rows, []
        try:
            write_private(self.output_dir / self.INDEX, _INDEX_PAGE.format(rows="\n".join(rows)).encode("utf-8"))
        except OSError as exc:
            raise FatalSendError(f"cannot write {self.output_dir / self.INDEX}: {exc}") from exc


# The names DryRunTransport gives its .eml files.
_EML_NAME = re.compile(r"\d{5,}_[A-Za-z0-9._@-]*\.(eml|html)")

_INDEX_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Dry run</title>
<style>body {{ font: 16px sans-serif; margin: 2em }} td, th {{ padding: .3em 1em; text-align: left }}</style></head>
<body><h1>Dry run</h1>
<p>No message was sent. The files hold personal data; delete the folder when you are done.</p>
<table><thead><tr><th>Number</th><th>To</th><th>Subject</th><th>Files</th></tr></thead>
<tbody>
{rows}
</tbody></table></body></html>
"""


def _browser_page(message: EmailMessage) -> bytes | None:
    """The HTML part for a web browser, with its inline images in the page; None for a text message."""
    part = message.get_body(("html",))
    if part is None:
        return None
    page: str = part.get_content()
    for image in message.walk():
        cid = str(image["Content-ID"] or "").strip().strip("<>")
        if cid and image.get_content_maintype() == "image":
            data = base64.b64encode(image.get_payload(decode=True)).decode("ascii")  # type: ignore[arg-type]
            page = page.replace(f"cid:{cid}", f"data:{image.get_content_type()};base64,{data}")
    return b"\xef\xbb\xbf" + page.encode("utf-8")  # the mark outranks a charset the page itself names


def _file_label(to: str) -> str:
    """The ``To`` address as part of a file name: ASCII, at most 80 characters."""
    address = getaddresses([to])[0][1] or to
    label = "".join(c if c.isascii() and (c.isalnum() or c in "._@-") else "_" for c in address)
    if len(label) > 80:
        label = label[:71] + "_" + hashlib.sha256(address.encode("utf-8")).hexdigest()[:8]
    return label
