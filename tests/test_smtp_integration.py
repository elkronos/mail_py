"""Sending through a real SMTP server (aiosmtpd) on 127.0.0.1.

The fakes in conftest.py stand in for smtplib itself; these tests run the real
smtplib against a real server, so refused recipients, reply codes, TLS and
the bytes on the wire are what a provider would see.
"""

import asyncio
import base64
import os
import socket
import ssl
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest

pytest.importorskip("aiosmtpd")

from aiosmtpd.controller import Controller  # noqa: E402

from email_merge_tool import (  # noqa: E402
    AccountRefusedError,
    DKIMConfig,
    FatalSendError,
    PermanentSendError,
    Secret,
    SMTPConfig,
    SMTPTransport,
    Template,
    mail_merge,
    read_log,
    sent_addresses,
)

TPL = Template(subject="Hello {first_name}", text="Dear {first_name},\nWelcome.\n")
SENDER = "Study Team <team@example.org>"


@dataclass
class Delivery:
    """One message the server accepted."""

    mail_from: str
    rcpt_tos: list[str]
    mail_options: list[str]
    content: bytes  # the DATA as transmitted, after dot-unstuffing
    tls: bool

    @property
    def message(self):
        return message_from_bytes(self.content, policy=policy.default)


class Handler:
    """Records every command and replies as scripted.

    ``mail`` and ``data`` hold replies for successive MAIL and DATA commands,
    and ``rcpt`` maps an address to replies for its successive RCPT commands.
    Each is used in order; ``None`` or an exhausted list accepts. A reply that
    starts with ``421`` closes the connection after it is sent. The DATA reply
    ``"drop"`` keeps the message and closes the connection without replying.
    ``stop()`` and ``start()`` take the server down and bring it back on the
    same port, like an outage. ``data_delay`` holds the reply to DATA for that
    many seconds after the message is kept, like a slow server.
    """

    def __init__(self):
        self.data_delay: float = 0
        self.mail: list[str | None] = []
        self.rcpt: dict[str, list[str | None]] = {}
        self.data: list[str | None] = []
        self.commands: list[tuple[str, str]] = []
        self.delivered: list[Delivery] = []
        self.port = 0
        self.controller: Controller | None = None
        self.launch = None  # set by the serve fixture: starts a server for this handler

    def stop(self):
        if self.controller is not None:
            self.controller.stop()
            self.controller = None

    def start(self):
        self.controller = self.launch()

    async def handle_MAIL(self, server, session, envelope, address, mail_options):
        self.commands.append(("MAIL", address))
        if reply := _next(self.mail):
            return _reply(server, reply)
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 OK"

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        self.commands.append(("RCPT", address))
        if reply := _next(self.rcpt.get(address.lower(), [])):
            return _reply(server, reply)
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        self.commands.append(("DATA", ",".join(envelope.rcpt_tos)))
        reply = _next(self.data)
        if reply is None or reply == "drop":
            tls = bool(session.ssl) or server.transport.get_extra_info("sslcontext") is not None
            delivered = Delivery(
                envelope.mail_from,
                list(envelope.rcpt_tos),
                list(envelope.mail_options),
                envelope.original_content,
                tls,
            )
            self.delivered.append(delivered)
        if self.data_delay:
            await asyncio.sleep(self.data_delay)
        if reply == "drop":
            server.transport.abort()
            return "250 never sent"
        return _reply(server, reply) if reply else "250 OK queued"

    def count(self, verb):
        return sum(c[0] == verb for c in self.commands)

    def received_by(self, address):
        return [d for d in self.delivered if address in d.rcpt_tos]


def _next(replies):
    return replies.pop(0) if replies else None


def _reply(server, reply):
    if reply.startswith("421"):
        asyncio.get_running_loop().call_soon(server.transport.close)  # after the reply is written
    return reply


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def serve():
    """Start an aiosmtpd server; keyword arguments go to aiosmtpd's SMTP class."""
    handlers = []

    def start(ssl_context=None, **smtp_options):
        handler = Handler()
        handler.port = _free_port()

        def launch():
            controller = Controller(
                handler, hostname="127.0.0.1", port=handler.port, ssl_context=ssl_context, **smtp_options
            )
            controller.start()
            return controller

        handler.launch = launch
        handler.start()
        handlers.append(handler)
        return handler

    yield start
    for handler in handlers:
        handler.stop()


@pytest.fixture
def server(serve):
    return serve()


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr("time.sleep", calls.append)
    return calls


def plain(handler, **options):
    """A transport for the test server, without TLS or login."""
    return SMTPTransport(SMTPConfig("127.0.0.1", handler.port, "none"), **options)


def send(handler, rows, template=TPL, tmp_path=None, **options):
    log = (tmp_path / "log.jsonl") if tmp_path is not None else None
    return mail_merge(template, rows, sender=SENDER, dry_run=False, transport=plain(handler), log_path=log, **options)


def test_plain_delivery(server, people, sleeps):
    report = send(server, people[:2])
    assert [r.status for r in report.results] == ["sent", "sent"]
    first = server.delivered[0]
    assert (first.mail_from, first.rcpt_tos) == ("team@example.org", ["ann@example.org"])
    assert first.message["Subject"] == "Hello Ann"
    assert first.message.get_content().splitlines() == ["Dear Ann,", "Welcome."]
    assert server.count("MAIL") == 2 and sleeps == []


def test_bcc_is_delivered_but_not_transmitted(server, people, sleeps):
    tpl = Template(subject="s", text="t", headers={"Cc": "lee@example.org", "Bcc": "archive@example.org"})
    report = send(server, people[:1], template=tpl)
    assert report.sent == 1
    (delivery,) = server.delivered
    assert sorted(delivery.rcpt_tos) == ["ann@example.org", "archive@example.org", "lee@example.org"]
    assert b"archive@example.org" not in delivery.content
    assert delivery.message["Cc"] == "lee@example.org" and delivery.message["Bcc"] is None


def test_display_name_with_commas_cannot_add_recipients(server, people, sleeps):
    tpl = Template(subject="s", text="t", headers={"Cc": "{advisor_name} <{advisor_email}>"})
    rows = [
        {
            "email": "stud@example.org",
            "advisor_name": "spam1@evil.example, spam2@evil.example,",
            "advisor_email": "adv@example.org",
        }
    ]
    report = send(server, rows, template=tpl)
    assert report.sent == 1
    (delivery,) = server.delivered
    assert delivery.rcpt_tos == ["stud@example.org", "adv@example.org"]
    assert [a.addr_spec for a in delivery.message["Cc"].addresses] == ["adv@example.org"]


def test_data_4xx_is_retried(server, people, sleeps, tmp_path):
    server.data = ["451 4.3.0 Try again later"]
    report = send(server, people[:1], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent"]
    assert len(server.delivered) == 1 and sleeps == [2.0]


def test_421_closes_the_connection_and_the_retry_reconnects(server, people, sleeps, tmp_path):
    server.mail = ["421 4.3.2 Service shutting down"]
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent", "sent"]
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"], ["bo@example.org"]]
    assert sleeps == [2.0]


def test_drop_after_data_is_uncertain_and_not_retried(server, people, sleeps, tmp_path):
    server.data = ["drop"]
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["uncertain", "sent"]
    assert len(server.received_by("ann@example.org")) == 1
    assert [r["status"] for r in read_log(tmp_path / "log.jsonl")] == ["uncertain", "sent"]


def test_a_message_over_the_server_size_stops_the_run_before_sending(serve, people, sleeps, tmp_path):
    server = serve(data_size_limit=2000)  # announced in EHLO as SIZE 2000
    big = Template(subject="s", text="{note}")
    rows = [dict(people[0], note="short"), dict(people[1], note="x" * 3000), dict(people[2], note="short")]
    with pytest.raises(
        FatalSendError, match=r"accepts messages up to 2,000 bytes .*1 message\(s\) are larger: row 2"
    ) as info:
        send(server, rows, template=big, tmp_path=tmp_path)
    assert info.value.report.results == []
    assert server.count("MAIL") == 0  # nobody was sent anything

    (tmp_path / "log.jsonl").write_text('{"to": "bo@example.org", "status": "sent"}\n', encoding="utf-8")
    report = send(server, rows, template=big, tmp_path=tmp_path, resume=True)  # the large one went out earlier
    assert [r.status for r in report.results] == ["sent", "skipped", "sent"]


def test_the_transport_fails_one_message_over_the_size(serve, people, sleeps):
    server = serve(data_size_limit=2000)
    message = mail_merge(Template(subject="s", text="x" * 3000), people[:1], sender=SENDER).messages[0]
    with plain(server) as transport, pytest.raises(PermanentSendError, match="552"):
        assert transport.size_limit == 2000
        transport.send(message)
    assert server.delivered == []


def test_international_address_needs_smtputf8(serve, people, sleeps):
    from email.message import EmailMessage

    def message():
        msg = EmailMessage()
        msg["From"] = SENDER
        msg["To"] = "José <josé@example.org>"
        msg["Subject"] = "Hola"
        msg.set_content("Hola")
        return msg

    without = serve(enable_SMTPUTF8=False)
    transport = plain(without)
    with transport, pytest.raises(PermanentSendError, match="SMTPUTF8"):
        transport.send(message())
    assert without.count("MAIL") == 0

    with_utf8 = serve()  # aiosmtpd offers SMTPUTF8 by default
    with plain(with_utf8) as transport:
        transport.send(message())
    (delivery,) = with_utf8.delivered
    assert delivery.rcpt_tos == ["josé@example.org"]
    assert "SMTPUTF8" in delivery.mail_options


def test_starttls_not_offered_stops_the_run(server, people):
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "starttls"))
    with pytest.raises(FatalSendError, match="does not offer STARTTLS") as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=transport)
    assert "--security none" in str(info.value) and "could not connect" not in str(info.value)
    assert server.count("MAIL") == 0


def test_login_not_offered_suggests_no_auth(server):
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "none", username="team@example.org"))
    with pytest.raises(FatalSendError, match="does not offer a login") as info:
        transport.open()
    assert "--no-auth" in str(info.value)


def test_implicit_tls_against_a_plain_server_suggests_starttls(server):
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "ssl"))
    with pytest.raises(FatalSendError, match="TLS with 127.0.0.1") as info:
        transport.open()
    assert "--security starttls" in str(info.value)


def test_nothing_listening_is_a_connection_error():
    port = _free_port()
    transport = SMTPTransport(SMTPConfig("127.0.0.1", port, "none"))
    with pytest.raises(FatalSendError, match=f"could not connect to 127.0.0.1:{port} .*check the host name and port"):
        transport.open()


def test_relay_recipes_from_the_cli_docs(server, people, tmp_path, monkeypatch):
    from email_merge_tool.cli import main

    monkeypatch.delenv("EMAIL_MERGE_PASSWORD", raising=False)
    (tmp_path / "invite.txt").write_text("Subject: Hi {first_name}\n\nDear {first_name}\n", encoding="utf-8")
    (tmp_path / "people.csv").write_text("email,first_name\nann@example.org,Ann\n", encoding="utf-8")
    common = ["-t", str(tmp_path / "invite.txt"), "-d", str(tmp_path / "people.csv"), "--from", "me@example.org"]
    relay = ["--host", "127.0.0.1", "--port", str(server.port), "--no-auth", "--send", "--yes"]

    # This relay offers no STARTTLS, so the recipe that needs it stops with advice.
    assert main([*common, *relay, "--log", str(tmp_path / "a.jsonl")]) == 2
    assert server.count("MAIL") == 0
    assert main([*common, *relay, "--security", "none", "--log", str(tmp_path / "b.jsonl")]) == 0
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]


@pytest.fixture
def ca():
    trustme = pytest.importorskip("trustme")
    return trustme.CA()


def _server_context(ca):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(context)
    return context


def _trust(monkeypatch, ca):
    create = ssl.create_default_context

    def trusting(*args, **kwargs):
        context = create(*args, **kwargs)
        ca.configure_trust(context)
        return context

    monkeypatch.setattr(ssl, "create_default_context", trusting)


@pytest.mark.parametrize("security", ["starttls", "ssl"])
def test_tls_certificate_is_verified(serve, people, monkeypatch, ca, security):
    context = _server_context(ca)
    server = serve(tls_context=context) if security == "starttls" else serve(ssl_context=context)
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, security))
    with pytest.raises(FatalSendError, match="certificate"):  # the test CA is not trusted yet
        mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=transport)
    assert server.delivered == []

    _trust(monkeypatch, ca)
    report = mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=transport)
    assert report.sent == 1 and server.delivered[0].tls


def test_from_lines_reach_the_recipient_unchanged(server, people, sleeps, tmp_path):
    line = "From the whole study team, thanks!"
    tpl = Template(subject="s", text=f"Dear {{first_name}},\n{line}\n.Dotted\n", html=f"<p>Hi</p>\n{line}<br>\n")
    preview = mail_merge(tpl, people[:1], sender=SENDER, output_dir=tmp_path / "eml")
    assert preview.count("dry_run") == 1
    send(server, people[:1], template=tpl)
    wire = server.delivered[0].content
    assert b">From" not in wire
    assert wire.count(f"\r\n{line}".encode()) == 2  # the text and the HTML part
    assert b"\r\n.Dotted\r\n" in wire  # smtplib's dot-stuffing is undone by the server
    eml = next((tmp_path / "eml").glob("*.eml")).read_bytes()
    assert eml.count(f"\n{line}".encode()) == 2  # what the preview showed is what was sent


def test_8bit_text_is_declared_or_encoded_for_7bit_servers(serve, sleeps):
    # build_message never writes 8-bit bodies; a message built elsewhere can have them.
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = "zoe@example.org"
    message["Subject"] = "Hello"
    message.set_content("Dear Zoë,\nWelcome.\n")
    assert message["Content-Transfer-Encoding"] == "8bit"
    eight = serve()
    with plain(eight) as transport:
        transport.send(message)
    (delivery,) = eight.delivered
    assert "BODY=8BITMIME" in delivery.mail_options
    assert "Dear Zoë,".encode() in delivery.content

    seven = serve(decode_data=True, enable_SMTPUTF8=False)  # no 8BITMIME; refuses 8-bit data
    with plain(seven) as transport:
        transport.send(message)
    (delivery,) = seven.delivered
    assert delivery.content.isascii() and not any(o.startswith("BODY") for o in delivery.mail_options)
    assert delivery.message.get_content().splitlines() == ["Dear Zoë,", "Welcome."]


def test_merged_non_ascii_text_needs_no_8bitmime(serve, sleeps):
    seven = serve(decode_data=True, enable_SMTPUTF8=False)  # no 8BITMIME; refuses 8-bit data
    report = send(seven, [{"email": "zoe@example.org", "first_name": "Zoë"}])
    assert report.sent == 1
    (delivery,) = seven.delivered
    assert delivery.content.isascii() and not any(o.startswith("BODY") for o in delivery.mail_options)
    assert delivery.message.get_content().splitlines() == ["Dear Zoë,", "Welcome."]


ARCHIVED = Template(subject="Hello {first_name}", text="Dear {first_name}", headers={"Cc": "archive@example.org"})


def test_refused_to_with_an_accepted_cc_is_failed_and_resumable(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["550 5.7.1 Recipient rejected by policy"]
    report = send(server, people[:2], template=ARCHIVED, tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["failed", "sent"]
    assert report.failed == 1
    assert "ann@example.org (550 5.7.1 Recipient rejected by policy)" in report.results[0].detail
    assert [d.rcpt_tos for d in server.delivered] == [
        ["archive@example.org"],
        ["bo@example.org", "archive@example.org"],
    ]
    assert sent_addresses(tmp_path / "log.jsonl") == {"bo@example.org"}

    again = send(server, people[:2], template=ARCHIVED, tmp_path=tmp_path, resume=True)
    assert [r.status for r in again.results] == ["sent", "skipped"]
    assert len(server.received_by("ann@example.org")) == 1


def test_temporary_refusal_of_to_is_retried_for_that_address_only(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["451 4.7.1 Greylisted, try again"]
    report = send(server, people[:1], template=ARCHIVED, tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent"]
    assert [d.rcpt_tos for d in server.delivered] == [["archive@example.org"], ["ann@example.org"]]
    assert sleeps == [2.0]


def test_refused_cc_alone_still_counts_as_sent(server, people, sleeps, tmp_path):
    server.rcpt["archive@example.org"] = ["550 5.1.1 No such user"]
    report = send(server, people[:1], template=ARCHIVED, tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent"]
    assert report.results[0].detail == "some recipients refused: archive@example.org (550 5.1.1 No such user)"
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]


def test_rcpt_4xx_is_retried(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["451 4.7.1 Greylisted, try again", "452 4.5.3 Too many recipients"]
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent", "sent"]
    assert server.commands.count(("RCPT", "ann@example.org")) == 3
    assert sleeps == [2.0, 4.0]


def test_rcpt_421_reconnects_and_retries(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["421 4.3.2 Shutting down"]
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["sent", "sent"]
    assert sleeps == [2.0]  # one backoff for ann; bo needs none


def test_rcpt_4xx_that_persists_fails_after_the_retries(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["450 4.2.1 Mailbox busy"] * 4
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["failed", "sent"]
    assert (
        report.results[0].detail
        == "gave up after 3 retries: recipient refused: ann@example.org (450 4.2.1 Mailbox busy)"
    )
    assert sleeps == [2.0, 4.0, 8.0]


def test_rcpt_5xx_fails_at_once(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["550 5.1.1 No such user"]
    report = send(server, people[:2], tmp_path=tmp_path)
    assert [r.status for r in report.results] == ["bounced", "sent"]
    assert report.results[0].detail == "recipient refused: ann@example.org (550 5.1.1 No such user)"
    assert server.commands.count(("RCPT", "ann@example.org")) == 1 and sleeps == []


def rows(n):
    return [{"email": f"r{i}@example.org", "first_name": f"R{i}"} for i in range(1, n + 1)]


def logged(tmp_path):
    return [(r["to"], r["status"]) for r in read_log(tmp_path / "log.jsonl")]


def test_daily_quota_stops_the_run_and_resume_continues(server, people, sleeps, tmp_path):
    server.mail = [None, None, "550 5.4.5 Daily user sending limit exceeded."]
    with pytest.raises(AccountRefusedError, match="5.4.5 Daily user sending limit") as info:
        send(server, people, tmp_path=tmp_path)
    assert (info.value.smtp_code, info.value.smtp_error) == (550, "5.4.5 Daily user sending limit exceeded.")
    assert server.count("MAIL") == 3  # nothing after the refusal
    assert logged(tmp_path) == [("ann@example.org", "sent"), ("bo@example.org", "sent"), ("cy@example.org", "failed")]

    again = send(server, people, tmp_path=tmp_path, resume=True)  # the next day
    assert [r.status for r in again.results] == ["skipped", "skipped", "sent", "sent"]
    assert sleeps == []


@pytest.mark.parametrize(
    ("stage", "reply"),
    [
        ("data", "554 5.2.0 STOREDRV.Submission.Exception:SubmissionQuotaExceededException; Cannot submit message."),
        ("mail", "530 5.7.0 Authentication required"),
        ("mail", "553 5.7.1 Sender address rejected: not owned by user team@example.org"),
        ("rcpt", "450 4.7.1 Rate limit exceeded, try again later"),
        ("data", "451 4.7.0 Too many messages, slow down"),
        ("mail", "421 4.7.0 Sending rate limited, closing connection"),
    ],
)
def test_account_level_replies_stop_at_once(server, people, sleeps, tmp_path, stage, reply):
    if stage == "rcpt":
        server.rcpt["ann@example.org"] = [reply]
    else:
        setattr(server, stage, [reply])
    with pytest.raises(AccountRefusedError, match=reply[:3]):
        send(server, people, tmp_path=tmp_path)
    assert logged(tmp_path) == [("ann@example.org", "failed")]
    assert server.delivered == [] and sleeps == []  # not retried, and nobody else tried


def test_failures_in_a_row_stop_the_run(server, sleeps, tmp_path):
    server.data = ["554 5.7.1 Message rejected"] * 10
    with pytest.raises(FatalSendError, match="stopped after 3 failed messages in a row") as info:
        send(server, rows(6), tmp_path=tmp_path, max_consecutive_failures=3)
    assert not isinstance(info.value, AccountRefusedError)
    assert "554 5.7.1 Message rejected" in str(info.value)
    assert server.count("DATA") == 3
    assert [status for _, status in logged(tmp_path)] == ["failed"] * 3


def test_the_default_stop_is_five_failures(server, sleeps):
    server.data = ["554 5.7.1 Message rejected"] * 10
    with pytest.raises(FatalSendError, match="stopped after 5 failed"):
        send(server, rows(7))
    assert server.count("DATA") == 5


def test_zero_never_stops_and_failures_are_spaced(server, sleeps):
    server.data = ["554 5.7.1 Message rejected"] * 6
    report = send(server, rows(6), max_consecutive_failures=0, min_interval=3)
    assert report.failed == 6
    assert sleeps == [3] * 5  # min_interval applies between failed attempts too


def test_unknown_addresses_do_not_count_and_a_sent_message_resets(server, sleeps):
    for i in (1, 2, 3):
        server.rcpt[f"r{i}@example.org"] = ["550 5.1.1 No such user"]
    server.data = ["554 5.7.1 Message rejected", None, "554 5.7.1 Message rejected", None]
    report = send(server, rows(7), max_consecutive_failures=2)
    assert [r.status for r in report.results] == ["bounced"] * 3 + ["failed", "sent", "failed", "sent"]


def test_long_list_unsubscribe_arrives_verbatim(server, people, sleeps):
    url = "https://example.org/unsubscribe?campaign=spring-survey-2026&token=" + "a1b2c3d4" * 16 + "&id={id}"
    value = f"<{url}>, <mailto:unsubscribe@example.org?subject=unsubscribe>"
    send(server, people[:1], list_unsubscribe=value, one_click_unsubscribe=True)
    delivery = server.delivered[0]
    assert b"=?" not in delivery.content
    assert delivery.message["List-Unsubscribe"] == value.replace("{id}", "1")
    assert delivery.message["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_reconnecting_is_retried_and_then_stops_with_the_report(server, people, sleeps, tmp_path):
    def outage(result):
        if result.to == "ann@example.org":
            server.stop()

    with pytest.raises(FatalSendError, match="could not reconnect in 3 retries") as info:
        send(server, people, tmp_path=tmp_path, progress=outage)
    assert sleeps == [2.0, 4.0, 8.0]  # the dropped connection, then two failed reconnects
    assert [(r.to, r.status) for r in info.value.report.results] == [
        ("ann@example.org", "sent"),
        ("bo@example.org", "failed"),
    ]
    assert info.value.report.summary() == "sent: 1, failed: 1"
    assert logged(tmp_path) == [("ann@example.org", "sent"), ("bo@example.org", "failed")]


def test_a_server_back_within_the_retries_gets_the_rest(server, people, monkeypatch, tmp_path):
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:  # the server comes back after one failed reconnect
            server.start()

    monkeypatch.setattr("time.sleep", wait)

    def outage(result):
        if result.to == "ann@example.org":
            server.stop()

    report = send(server, people[:3], tmp_path=tmp_path, progress=outage)
    assert [r.status for r in report.results] == ["sent", "sent", "sent"]
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"], ["bo@example.org"], ["cy@example.org"]]
    assert waits == [2.0, 4.0]


def test_the_report_comes_with_an_account_refusal(server, people, sleeps):
    server.mail = [None, "550 5.4.5 Daily user sending limit exceeded."]
    with pytest.raises(AccountRefusedError) as info:
        send(server, people)  # no log: the report is the only record
    report = info.value.report
    assert [(r.to, r.status) for r in report.results] == [("ann@example.org", "sent"), ("bo@example.org", "failed")]
    assert any("sending without a log" in issue.message for issue in report.issues)


def test_unknown_mailboxes_bounce_and_resume_skips_them(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["550 5.1.1 No such user"]
    server.rcpt["bo@example.org"] = ["550 User unknown"]  # no enhanced status code
    server.rcpt["cy@example.org"] = ["552 5.2.2 Mailbox full"]  # the address exists: not a bounce
    report = send(server, people, template=ARCHIVED, tmp_path=tmp_path)
    assert [(r.status, r.smtp_code, r.enhanced_status) for r in report.results] == [
        ("bounced", 550, "5.1.1"),
        ("bounced", 550, None),
        ("failed", 552, "5.2.2"),
        ("sent", None, None),
    ]
    assert report.summary() == "sent: 1, failed: 1, bounced: 2"
    records = list(read_log(tmp_path / "log.jsonl"))
    assert [(r["status"], r["smtp_code"], r["enhanced_status"]) for r in records][0] == ("bounced", 550, "5.1.1")
    assert [d.rcpt_tos for d in server.delivered][:2] == [["archive@example.org"], ["archive@example.org"]]

    again = send(server, people, template=ARCHIVED, tmp_path=tmp_path, resume=True)
    assert [r.status for r in again.results] == ["skipped", "skipped", "sent", "skipped"]
    assert again.results[0].detail.startswith("bounced in an earlier run")
    assert server.commands.count(("RCPT", "ann@example.org")) == 1  # not mailed again

    fixed = send(server, people, template=ARCHIVED, tmp_path=tmp_path, resume=True, retry_bounced=True)
    assert [r.status for r in fixed.results] == ["sent", "sent", "skipped", "skipped"]


def test_envelope_from_sets_mail_from_and_nothing_else(server, people, sleeps):
    tpl = Template(subject="s", text="t", headers={"Sender": "office@example.org"})
    send(server, people[:2], template=tpl, envelope_from="bounces+{id}@example.org")
    assert [d.mail_from for d in server.delivered] == ["bounces+1@example.org", "bounces+2@example.org"]
    message = server.delivered[0].message
    assert (message["From"], message["Sender"], message["Return-Path"]) == (SENDER, "office@example.org", None)


def test_a_refused_envelope_sender_stops_the_run(server, people, sleeps):
    server.mail = ["553 5.7.1 Sender address rejected: not owned by user"]
    with pytest.raises(AccountRefusedError, match=r"bounces@example.org; check the envelope sender \(envelope_from"):
        send(server, people, envelope_from="bounces@example.org")
    assert server.delivered == []


@pytest.mark.parametrize(
    ("stage", "reply"),
    [
        ("data", "554 5.2.0 STOREDRV.Submission.Exception:SendAsDeniedException.MapiExceptionSendAsDenied"),
        ("data", "554 5.2.0 STOREDRV.Submission.Exception:OutboundSpamException; Actual verdict is Suspend"),
        (
            "rcpt",
            "550 5.1.90 Your message can't be sent because you've reached your daily limit for message recipients",
        ),
    ],
)
def test_microsoft_account_refusals_stop_at_once(server, people, sleeps, tmp_path, stage, reply):
    if stage == "rcpt":
        server.rcpt["ann@example.org"] = [reply]
    else:
        server.data = [reply]
    with pytest.raises(AccountRefusedError, match=reply[:10]):
        send(server, people, tmp_path=tmp_path)
    assert server.count("MAIL") == 1  # nobody after ann was tried
    assert logged(tmp_path) == [("ann@example.org", "failed")]  # not bounced: resume sends it


def test_unknown_users_without_codes_do_not_stop_the_run(server, sleeps, tmp_path):
    for i in range(1, 7):
        server.rcpt[f"r{i}@example.org"] = ["550 User unknown"]  # Exim's default: no enhanced status
    report = send(server, rows(11), tmp_path=tmp_path, max_consecutive_failures=5)
    assert report.summary() == "sent: 5, bounced: 6"
    assert server.count("DATA") == 5


def test_a_refused_envelope_sender_after_the_first_message(server, people, sleeps, tmp_path):
    server.mail = [None, "553 5.7.1 Sender address rejected: not owned by user"]
    with pytest.raises(AccountRefusedError, match="bounces\\+2@example.org") as info:
        send(server, people, tmp_path=tmp_path, envelope_from="bounces+{id}@example.org")
    assert info.value.report.summary() == "sent: 1, failed: 1"  # each message had its own envelope sender
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]
    again = send(server, people, tmp_path=tmp_path, resume=True, envelope_from="bounces+{id}@example.org")
    assert [r.status for r in again.results] == ["skipped", "sent", "sent", "sent"]


OTHERS = "; the other recipients were sent the message"


def test_partial_delivery_then_ctrl_c_is_logged_failed_with_note(server, people, monkeypatch, tmp_path):
    server.rcpt["ann@example.org"] = ["451 4.7.1 Greylisted, try again"]

    def interrupt(seconds):
        raise KeyboardInterrupt  # Ctrl-C during the backoff before the retry for ann

    monkeypatch.setattr("time.sleep", interrupt)
    transport = plain(server)
    with pytest.raises(KeyboardInterrupt):
        mail_merge(ARCHIVED, people[:2], sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    assert (transport.accepted, transport.transmitted) == (["archive@example.org"], False)
    (record,) = read_log(tmp_path / "l")
    assert (record["to"], record["status"]) == ("ann@example.org", "failed")
    assert record["detail"] == "interrupted before the message was sent" + OTHERS
    assert [d.rcpt_tos for d in server.delivered] == [["archive@example.org"]]


@pytest.mark.parametrize(
    ("stage", "reply", "status"),
    [
        ("data", "554 5.6.0 Message content rejected", "failed"),
        ("mail", "550 5.4.5 Daily user sending limit exceeded.", "stopped"),
    ],
)
def test_retry_after_partial_delivery_keeps_the_note(server, people, sleeps, tmp_path, stage, reply, status):
    server.rcpt["ann@example.org"] = ["451 4.7.1 Greylisted, try again"]  # archive gets it in the first attempt
    setattr(server, stage, [None, reply])  # the retry for ann meets the reply
    if status == "stopped":
        with pytest.raises(AccountRefusedError) as info:
            send(server, people[:1], template=ARCHIVED, tmp_path=tmp_path)
        assert str(info.value).endswith(OTHERS)
        detail = info.value.report.results[0].detail
    else:
        (result,) = send(server, people[:1], template=ARCHIVED, tmp_path=tmp_path).results
        assert (result.status, result.smtp_code, result.enhanced_status) == (status, 554, "5.6.0")
        detail = result.detail
    assert detail.startswith(reply[:3]) or reply in detail
    assert detail.endswith(OTHERS)
    assert [d.rcpt_tos for d in server.delivered] == [["archive@example.org"]]


def test_greylisted_cc_is_not_retried(server, people, sleeps, tmp_path):
    server.rcpt["archive@example.org"] = ["451 4.7.1 Greylisted, try again"]
    (result,) = send(server, people[:1], template=ARCHIVED, tmp_path=tmp_path).results
    assert result.status == "sent"
    assert result.detail == "some recipients refused: archive@example.org (451 4.7.1 Greylisted, try again)"
    assert sleeps == [] and [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]


def test_the_size_check_skips_rows_left_for_a_later_run(serve, people, sleeps, tmp_path):
    server = serve(data_size_limit=20_000)
    big = Template(subject="s", text="{note}")
    rows = [dict(people[0], note="short"), dict(people[1], note="x" * 30_000)]
    report = send(server, rows, template=big, tmp_path=tmp_path, limit=1)
    assert [r.status for r in report.results] == ["sent", "skipped"]
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]
    assert [i.message for i in report.issues if i.where == "message size"] == [
        "1 message(s) left for a later run are larger than the server accepts (20,000 bytes); "
        "that run will stop at them unless they are made smaller"
    ]
    with pytest.raises(FatalSendError, match="1 message\\(s\\) are larger: row 2"):
        send(server, rows, template=big, tmp_path=tmp_path, limit=1, resume=True)
    assert server.count("MAIL") == 1  # the second run stopped before its first message


def _cli(tmp_path, handler, log, *extra):
    """The command line, run in its own process, sending to the test server."""
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / "invite.txt").write_text("Subject: Hi {first_name}\n\nDear {first_name}\n", encoding="utf-8")
    (tmp_path / "people.csv").write_text("email,first_name\nann@example.org,Ann\nbo@example.org,Bo\n", encoding="utf-8")
    src = str(Path(__file__).resolve().parent.parent / "src")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])))
    # socket.getfqdn is a slow DNS lookup on some machines; the in-process fixture cannot reach the child.
    code = "import socket, sys; socket.getfqdn = lambda name='': 'localhost.localdomain'; "
    code += "from email_merge_tool.cli import main; sys.exit(main(sys.argv[1:]))"
    args = ["-t", str(tmp_path / "invite.txt"), "-d", str(tmp_path / "people.csv"), "--from", "team@example.org"]
    args += ["--host", "127.0.0.1", "--port", str(handler.port), "--security", "none", "--no-auth"]
    args += ["--rate", "0", "--log", str(log), *extra]
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for(condition, seconds=30):
    import time

    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.05)


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL")
def test_killed_run_is_uncertain_on_resume(server, tmp_path):
    import signal

    log = tmp_path / "log.jsonl"
    server.data_delay = 5  # the server has ann's message; its reply is late
    run = _cli(tmp_path, server, log, "--send", "--yes")
    _wait_for(lambda: server.count("DATA") == 1)
    run.send_signal(signal.SIGKILL)  # a crash, a power loss or `kill -9`
    run.communicate(timeout=30)
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"]]
    assert [(r["type"], r.get("to")) for r in read_log(log, all_records=True)] == [
        ("run", None),
        ("sending", "ann@example.org"),
    ]

    server.data_delay = 0
    preview = _cli(tmp_path, server, log, "--resume")
    out, err = preview.communicate(timeout=30)
    assert preview.returncode == 0, err
    assert "Dry run: 1 message(s) ready, 1 skipped." in out

    resumed = _cli(tmp_path, server, log, "--resume", "--send", "--yes")
    out, err = resumed.communicate(timeout=30)
    assert resumed.returncode == 0, err
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org"], ["bo@example.org"]]  # ann once
    assert [(r["to"], r["status"]) for r in read_log(log)] == [
        ("ann@example.org", "uncertain"),
        ("bo@example.org", "sent"),
    ]


ADVISED = Template(subject="Hello {first_name}", text="Dear {first_name}", headers={"Cc": "advisor@example.org"})


def test_the_log_says_who_took_a_message_whose_to_was_refused(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["550 5.7.1 Recipient rejected by policy"]
    send(server, people[:2], template=ADVISED, tmp_path=tmp_path)
    records = list(read_log(tmp_path / "log.jsonl"))
    assert [(r["to"], r["status"], r["accepted"]) for r in records] == [
        ("ann@example.org", "failed", ["advisor@example.org"]),
        ("bo@example.org", "sent", ["bo@example.org", "advisor@example.org"]),
    ]
    assert records[0]["cc"] == ["advisor@example.org"] and records[0]["bcc"] == []


def test_a_retried_row_warns_that_its_cc_gets_the_message_again(server, people, sleeps, tmp_path):
    server.rcpt["ann@example.org"] = ["550 5.7.1 Recipient rejected by policy"]
    send(server, people[:2], template=ADVISED, tmp_path=tmp_path)
    preview = mail_merge(ADVISED, people[:2], sender=SENDER, log_path=tmp_path / "log.jsonl", resume=True)
    assert [r.status for r in preview.results] == ["dry_run", "skipped"]
    assert [i.message for i in preview.issues if "again" in i.message] == [
        "advisor@example.org (Cc of row 1) already received this message and will get it again"
    ]


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM to a child process")
def test_sigterm_finishes_the_message_in_flight(server, tmp_path):
    import signal

    log = tmp_path / "log.jsonl"
    server.data_delay = 1.5  # ann's message is on the server; its reply comes after the signal
    run = _cli(tmp_path, server, log, "--send", "--yes")
    _wait_for(lambda: server.count("DATA") == 1)
    run.send_signal(signal.SIGTERM)
    out, err = run.communicate(timeout=30)
    assert run.returncode == 143, err
    assert "Stopped by SIGTERM after 1 of 2 recipient(s): sent: 1." in err and "--resume" in err
    assert [(r["to"], r["status"]) for r in read_log(log)] == [("ann@example.org", "sent")]
    assert server.commands.count(("MAIL", "team@example.org")) == 1  # bo was never started


def test_excluded_cc_and_bcc_are_not_delivered(server, people, sleeps, tmp_path):
    tpl = Template(subject="s", text="t", headers={"Cc": "{advisor}", "Bcc": "archive@example.org"})
    rows = [dict(people[0], advisor="Lee <lee@example.org>; optout@example.org"), dict(people[1], advisor="")]
    report = send(server, rows, template=tpl, exclude=["optout@example.org", "archive@example.org"])
    assert [r.status for r in report.results] == ["sent", "sent"]
    assert [d.rcpt_tos for d in server.delivered] == [["ann@example.org", "lee@example.org"], ["bo@example.org"]]
    assert server.delivered[0].message["Cc"] == "Lee <lee@example.org>"
    assert "Cc" not in server.delivered[1].message
    assert [str(i) for i in report.issues if "left out" in i.message] == [
        "warning: row 1: Cc: left out optout@example.org, which is excluded (exclude= list)",
        "warning: row 1: Bcc: left out archive@example.org, which is excluded (exclude= list)",
        "warning: row 2: Bcc: left out archive@example.org, which is excluded (exclude= list)",
    ]
    server.delivered.clear()
    report = send(
        server, rows[1:], extra_headers={"Cc": "optout@example.org; lee@example.org"}, exclude=["optout@example.org"]
    )
    assert [d.rcpt_tos for d in server.delivered] == [["bo@example.org", "lee@example.org"]]
    assert [str(i) for i in report.issues if "left out" in i.message] == [
        "warning: row 1: Cc: left out optout@example.org, which is excluded (exclude= list)"
    ]


def test_a_ca_file_is_trusted(serve, people, ca, tmp_path):
    server = serve(tls_context=_server_context(ca))
    ca.cert_pem.write_to_path(str(tmp_path / "ca.pem"))
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, ca_file=tmp_path / "ca.pem"))
    assert mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=transport).sent == 1
    (tmp_path / "ca.pem").write_text("no certificate")
    with pytest.raises(FatalSendError, match="CA file .* cannot be used"):
        transport.open()


@pytest.fixture
def login_server(serve, monkeypatch, ca):
    """A STARTTLS server that takes the user team and records what came with each login."""
    from aiosmtpd.smtp import AuthResult

    logins = []

    class Oauth:
        async def auth_XOAUTH2(self, server, args):
            blob = args[1] if len(args) > 1 else await server.challenge_auth("")
            logins.append(base64.b64decode(blob) if isinstance(blob, str) else blob)
            if b"Bearer good" in logins[-1]:
                return AuthResult(success=True, auth_data="team")
            await server.challenge_auth('{"status":"401"}')  # as Microsoft and Google do; the client answers ""
            return AuthResult(success=False, handled=False)

    def password(server, session, envelope, mechanism, data):
        logins.append((data.login, data.password))
        return AuthResult(success=data.password == b"pw")

    monkeypatch.setattr(Handler, "auth_XOAUTH2", Oauth.auth_XOAUTH2, raising=False)
    _trust(monkeypatch, ca)
    server = serve(tls_context=_server_context(ca), authenticator=password, auth_required=True)
    server.logins = logins
    return server


def test_oauth2_token_is_fetched_for_every_connection(login_server, people, sleeps):
    tokens = []

    def token():
        tokens.append(1)
        return Secret(f"good{len(tokens)}")

    config = SMTPConfig("127.0.0.1", login_server.port, username="team@example.org", oauth2_token=token)
    login_server.data = [None, "421 4.3.2 restarting"]
    report = mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=SMTPTransport(config))
    assert report.sent == 2
    assert login_server.logins == [f"user=team@example.org\x01auth=Bearer good{n}\x01\x01".encode() for n in (1, 2)]
    assert "good" not in repr(config)


def test_a_refused_oauth2_token_stops_the_run(login_server, people):
    for token, problem in (("stale", "with an OAuth2 token failed"), (lambda: 1 / 0, "could not get an OAuth2 token")):
        config = SMTPConfig("127.0.0.1", login_server.port, username="team", oauth2_token=token)
        with pytest.raises(FatalSendError, match=problem):
            mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=SMTPTransport(config))
    assert login_server.delivered == []


def test_debug_shows_the_conversation_without_the_password(login_server, people):
    lines = []
    config = SMTPConfig("127.0.0.1", login_server.port, username="team", password=Secret("pw"))
    transport = SMTPTransport(config, debug=lines.append)
    row = dict(people[0], first_name="Q" * 400)
    assert mail_merge(TPL, [row], sender=SENDER, dry_run=False, transport=transport).sent == 1
    text = "\n".join(lines)
    assert "ann@example.org" in text and "login data hidden" in text and "(message, " in text
    assert "QQQ" not in text and "AUTH PLAIN" not in text.replace("250-AUTH", "").split("login data")[1][:20]
    assert base64.b64encode(b"\0team\0pw").decode() not in text


def test_dkim_signature_verifies(server, people, tmp_path):
    dkim = pytest.importorskip("dkim")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    from cryptography.hazmat.primitives import serialization as pem

    key = rsa.generate_private_key(65537, 2048)
    (tmp_path / "key.pem").write_bytes(
        key.private_bytes(pem.Encoding.PEM, pem.PrivateFormat.TraditionalOpenSSL, pem.NoEncryption())
    )
    public = key.public_key().public_bytes(pem.Encoding.DER, pem.PublicFormat.SubjectPublicKeyInfo)
    record = b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)
    transport = plain(server, dkim=DKIMConfig("mail", "example.org", tmp_path / "key.pem"))
    options = dict(sender=SENDER, dry_run=False, transport=transport, list_unsubscribe="<https://example.org/u>")
    assert mail_merge(TPL, people[:1], **options).sent == 1
    signed = server.delivered[0].content
    assert dkim.verify(signed, dnsfunc=lambda name, timeout=5: record)
    assert b"list-unsubscribe" in signed.split(b"b=")[0].lower()
    assert not dkim.verify(signed.replace(b"Welcome", b"Goodbye"), dnsfunc=lambda name, timeout=5: record)
    (tmp_path / "key.pem").write_text("not a key")
    with pytest.raises(FatalSendError, match="DKIM signing failed"):
        transport.open()
