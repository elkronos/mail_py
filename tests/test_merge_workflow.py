import dataclasses
import json
import re
import smtplib
import ssl
from email import message_from_bytes, policy
from email.errors import MessageError

import pytest

from email_merge_tool import (
    AccountRefusedError,
    DataError,
    DryRunTransport,
    FatalSendError,
    SMTPConfig,
    SMTPTransport,
    Template,
    TemplateError,
    TransportError,
    bounced_addresses,
    mail_merge,
    read_log,
    sent_addresses,
)

TPL = Template(subject="Hello {first_name}", text="Dear {first_name},\nWelcome.\n")
SENDER = "Study Team <team@example.org>"


def gmail():
    return SMTPTransport(SMTPConfig.from_service("gmail", "team@example.org", "app-pass"))


def test_dry_run_is_default_and_sends_nothing(people, fake_smtp):
    report = mail_merge(TPL, people, sender=SENDER)
    assert report.count("dry_run") == 4 and report.sent == 0
    assert fake_smtp.instances == []
    msg = report.messages[0]
    assert msg["Subject"] == "Hello Ann"
    assert msg["To"] == "ann@example.org"
    assert msg["Message-ID"].endswith("@example.org>") and msg["Date"]


def test_dry_run_writes_eml(people, tmp_path):
    mail_merge(TPL, people, sender=SENDER, output_dir=tmp_path / "out")
    files = sorted((tmp_path / "out").glob("*.eml"))
    assert len(files) == 4
    parsed = message_from_bytes(files[0].read_bytes(), policy=policy.default)
    assert parsed.get_content().startswith("Dear Ann")


def test_bcc_that_cannot_be_written_fails_validation_in_a_dry_run(people, tmp_path):
    # This display name folds into a bare line break on Python 3.10 to 3.12;
    # the .eml file of a dry run keeps the Bcc, so validation must write it too.
    bcc = "x" * 80 + " aaa" + "x" * 240 + " <audit@example.org>"
    header = policy.default.header_factory("Bcc", bcc)
    folded = header.fold(policy=policy.default.clone(linesep="\r\n")).removesuffix("\r\n")
    broken = re.search(r"\r\n[^ \t]", folded) is not None
    tpl = Template(subject="Hello {first_name}", text="Hi\n", headers={"Bcc": bcc})
    out = tmp_path / "out"
    if broken:
        with pytest.raises(DataError, match="row 1: the message cannot be written: Bcc"):
            mail_merge(tpl, people, sender=SENDER, output_dir=out)
        assert not list(out.glob("*.eml"))
    else:
        mail_merge(tpl, people, sender=SENDER, output_dir=out)
        files = sorted(out.glob("*.eml"))
        assert len(files) == 4 and all(b"\r\nBcc:" in f.read_bytes() for f in files)


def test_dry_run_transport_reports_a_message_it_cannot_write(people, tmp_path, monkeypatch):
    import email_merge_tool.transport as transport_module

    def refuse(message, **options):
        raise MessageError("Bcc: the header folds into a line that does not start with a space")

    report = mail_merge(TPL, people[:1], sender=SENDER)
    monkeypatch.setattr(transport_module, "wire_bytes", refuse)
    transport = DryRunTransport(tmp_path / "out")
    with pytest.raises(FatalSendError, match="cannot write"):
        transport.send(report.messages[0])
    transport.close()


def test_near_miss_placeholder_stops_the_run(people, fake_smtp):
    tpl = Template(subject="Hello { first_name }", text="Dear {first_name},\n")
    with pytest.raises(DataError) as caught:
        mail_merge(tpl, people, sender=SENDER, dry_run=False, transport=gmail())
    assert [(i.where, i.message) for i in caught.value.issues] == [
        (
            "template 'default'",
            "{ first_name } is not a placeholder and would be sent as written; did you mean {first_name}?",
        )
    ]
    assert fake_smtp.instances == []
    for options, where in [
        ({"extra_headers": {"X-Row": "{ id }"}}, "extra_headers"),
        ({"list_unsubscribe": "<https://example.org/u?id={id.value}>"}, "list_unsubscribe"),
        ({"envelope_from": "bounce+{ id }@example.org"}, "envelope_from"),
    ]:
        with pytest.raises(DataError) as caught:
            mail_merge(TPL, people, sender=SENDER, **options)
        assert [(i.where, i.message.endswith("did you mean {id}?")) for i in caught.value.issues] == [(where, True)]


def test_allow_literal_braces_sends_braces_as_written(people):
    tpl = Template(subject="Hello", text="Code: { first_name } and {{first_name}} for {first_name}\n")
    report = mail_merge(tpl, people, sender=SENDER, allow_literal_braces=True)
    assert report.issues == []
    assert report.messages[0].get_content() == "Code: { first_name } and {first_name} for Ann\n"


def test_body_empty_after_filling_fails_its_row(people):
    tpl = Template(subject="Hello", text="{note}", html="<p>{note}</p>")
    rows = [dict(p, note="" if p["id"] == "2" else "See you soon") for p in people]
    with pytest.raises(DataError) as caught:
        mail_merge(tpl, rows, sender=SENDER)
    assert [str(i) for i in caught.value.issues] == [
        "error: row 2: the message body is empty once the placeholders are filled in"
    ]
    card = Template(subject="Hello", html='<p>{note}</p><img src="https://example.org/card.png" alt="A card">')
    assert len(mail_merge(card, rows, sender=SENDER).messages) == 4
    both = Template(subject="Hello", text="{note}", html="<p>Hello {first_name}</p><p>{note}</p>")
    message = mail_merge(both, rows, sender=SENDER).messages[1]
    assert message.get_body(("plain",)).get_content().strip() == "Hello Bo"


def test_large_html_gets_one_warning(people):
    tpl = Template(subject="Hello", html="<p>Hi {first_name}</p>" + "<p>" + "news " * 30_000 + "</p>")
    report = mail_merge(tpl, people, sender=SENDER)
    notes = [str(i) for i in report.issues if i.where == "message size"]
    assert notes == [
        "warning: message size: 4 message(s) have an HTML part over 90 KB (the largest, row 1, is 150 KB); Gmail "
        "shows about the first 102 KB and hides the rest, a footer unsubscribe link included"
    ]


def test_validation_happens_before_any_send(people, fake_smtp):
    rows = [*people, {"email": "not-an-address", "first_name": "X", "dept": "d", "id": "9"}]
    with pytest.raises(DataError) as info:
        mail_merge(TPL, rows, sender=SENDER, dry_run=False, transport=gmail())
    assert "row 5" in str(info.value) and "nothing was sent" in str(info.value)
    assert fake_smtp.instances == []  # never even connected


def test_missing_sender(people):
    with pytest.raises(DataError, match="no sender"):
        mail_merge(TPL, people)


def test_real_send_over_ssl_with_login(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert report.sent == 4
    (conn,) = fake_smtp.instances
    assert (conn.host, conn.port, conn.implicit_tls) == ("smtp.gmail.com", 465, True)
    assert conn.context.verify_mode == ssl.CERT_REQUIRED and conn.context.check_hostname
    assert conn.logged_in == ("team@example.org", "app-pass")
    assert [m["To"] for m in conn.sent] == [p["email"] for p in people]
    assert conn.closed
    records = list(read_log(log))
    assert [r["status"] for r in records] == ["sent"] * 4
    assert all(r["message_id"] for r in records)


def test_single_template_name_is_recorded(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    report = mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert [r.variant for r in report.results] == ["default", "default"]
    assert [r["variant"] for r in read_log(log)] == ["default", "default"]
    assert {r.variant for r in mail_merge(TPL, people[:1], sender=SENDER).results} == {"default"}
    renamed = dataclasses.replace(TPL, name="welcome")  # one template: a new name is no new arm
    report = mail_merge(renamed, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [(r.status, r.variant) for r in report.results] == [("skipped", "welcome")] * 2 + [("sent", "welcome")] * 2
    with pytest.raises(TemplateError, match="two templates are named 'default'; name them with -t NAME=FILE"):
        mail_merge([TPL, TPL], people, sender=SENDER, seed=1)


def test_unsafe_html_value_fails_only_its_row(people):
    tpl = Template(subject="Hi", html='<p>Hello {first_name}, <a href="{link}">your page</a></p>')
    rows = [dict(p, link=f"https://example.org/p/{p['id']}") for p in people]
    rows[1]["link"] = "javascript:alert(document.cookie)"
    with pytest.raises(DataError) as info:
        mail_merge(tpl, rows, sender=SENDER)
    assert [issue.row for issue in info.value.issues] == [2]
    assert "{link} is the link in href= of <a>" in str(info.value) and "nothing was sent" in str(info.value)
    rows[1]["link"] = "https://example.org/p/2"
    assert mail_merge(tpl, rows, sender=SENDER).count("dry_run") == 4


def test_outlook_uses_starttls_on_587(fake_smtp, people):
    t = SMTPTransport(SMTPConfig.from_service("outlook", "me@outlook.com", "pw"))
    mail_merge(TPL, people[:1], sender="me@outlook.com", dry_run=False, transport=t)
    conn = fake_smtp.instances[0]
    assert (conn.host, conn.port, conn.implicit_tls, conn.tls) == ("smtp-mail.outlook.com", 587, False, True)
    assert conn.context.verify_mode == ssl.CERT_REQUIRED and conn.context.check_hostname


def test_resume_never_double_sends(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    first = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, limit=2)
    assert first.sent == 2 and first.skipped == 2
    second = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert second.sent == 2
    sent = [m["To"] for c in fake_smtp.instances for m in c.sent]
    assert sorted(sent) == sorted(p["email"] for p in people)  # each exactly once


def test_resume_requires_log(people):
    with pytest.raises(ValueError, match="log_path"):
        mail_merge(TPL, people, sender=SENDER, resume=True)


def test_exclude_for_reminder_wave(people, tmp_path):
    done = tmp_path / "responded.txt"
    done.write_text("BO@example.org\n", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, exclude=done)
    assert [r.to for r in report.results if r.status == "skipped"] == ["bo@example.org"]


def test_transient_error_is_retried_then_permanent_fails_one(people, fake_smtp, tmp_path):
    fake_smtp.failures = [
        smtplib.SMTPServerDisconnected("gone"),  # ann: retried after reconnecting...
        None,  # ...and the retry succeeds
        smtplib.SMTPDataError(550, b"mailbox unavailable"),  # permanent for this recipient
    ]
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l")
    assert [r.status for r in report.results] == ["sent", "failed", "sent", "sent"]
    assert "550" in report.results[1].detail
    assert len(fake_smtp.instances) == 2  # reconnected once
    assert fake_smtp.sleeps == [2.0]  # one backoff, before the retry


def test_auth_failure_is_fatal_and_clear(people, fake_smtp):
    fake_smtp.login_error = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    with pytest.raises(FatalSendError, match="app password"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail())


def test_send_requires_transport(people):
    with pytest.raises(ValueError, match="transport"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False)


def test_experiment_assignment_and_log(people, fake_smtp, tmp_path):
    a = Template(subject="Survey", text="Please take our survey.", name="control")
    b = Template(subject="Survey for {first_name}", text="Dear {first_name}, please take our survey.", name="personal")
    log = tmp_path / "log.jsonl"
    out = tmp_path / "assign.csv"
    report = mail_merge(
        [a, b],
        people,
        sender=SENDER,
        seed=11,
        strata="dept",
        assignments_path=out,
        dry_run=False,
        transport=gmail(),
        log_path=log,
    )
    by_variant = {r.to: r.variant for r in report.results}
    assert sorted(by_variant.values()) == ["control", "control", "personal", "personal"]
    # stratified: one of each arm per department
    for dept in ("bio", "chem"):
        arms = {by_variant[p["email"]] for p in people if p["dept"] == dept}
        assert arms == {"control", "personal"}
    assert out.exists()
    assert {r["variant"] for r in read_log(log)} == {"control", "personal"}
    for msg in fake_smtp.instances[0].sent:
        personal = by_variant[msg["To"]] == "personal"
        assert (msg["Subject"] != "Survey") is personal


def test_several_templates_need_seed(people):
    a = Template(subject="a", text="a", name="a")
    b = Template(subject="b", text="b", name="b")
    with pytest.raises(ValueError, match="seed"):
        mail_merge([a, b], people, sender=SENDER)


def test_variant_field(people):
    a = Template(subject="a", text="a", name="a")
    b = Template(subject="b", text="b", name="b")
    rows = [dict(p, arm="a" if i % 2 else "b") for i, p in enumerate(people)]
    report = mail_merge({"a": a, "b": b}, rows, sender=SENDER, variant_field="arm")
    assert [m["Subject"] for m in report.messages] == ["b", "a", "b", "a"]
    rows[0]["arm"] = "c"
    with pytest.raises(DataError, match="'c' is not one of"):
        mail_merge({"a": a, "b": b}, rows, sender=SENDER, variant_field="arm")


def test_list_unsubscribe_headers(people):
    report = mail_merge(
        TPL,
        people,
        sender=SENDER,
        list_unsubscribe="<https://example.org/u?id={id}>, <mailto:unsub@example.org>",
        one_click_unsubscribe=True,
    )
    msg = report.messages[2]
    assert msg["List-Unsubscribe"] == "<https://example.org/u?id=3>, <mailto:unsub@example.org>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_one_click_needs_https(people):
    with pytest.raises(DataError, match="https"):
        mail_merge(TPL, people, sender=SENDER, list_unsubscribe="<mailto:u@example.org>", one_click_unsubscribe=True)


def test_html_message_is_multipart_alternative(people):
    t = Template(subject="Hi", text="Hi {first_name}", html="<p>Hi {first_name}</p>")
    msg = mail_merge(t, people, sender=SENDER).messages[0]
    assert msg.get_content_type() == "multipart/alternative"
    assert msg.get_body(("html",)).get_content().strip() == "<p>Hi Ann</p>"
    assert msg.get_body(("plain",)).get_content().strip() == "Hi Ann"


def test_non_ascii_round_trip(people):
    rows = [{"email": "zoe@example.org", "first_name": "Zoë 李"}]
    msg = mail_merge(TPL, rows, sender="Équipe <team@example.org>").messages[0]
    parsed = message_from_bytes(msg.as_bytes(), policy=policy.default)
    assert parsed["Subject"] == "Hello Zoë 李"
    assert "Équipe" in parsed["From"]


def test_config_never_leaks_password():
    assert "secret" not in repr(SMTPConfig("h", 587, username="u", password="secret"))
    with pytest.raises(ValueError, match="unencrypted"):
        SMTPConfig("h", 25, "none", "u", "secret")
    with pytest.raises(ValueError, match="unknown service"):
        SMTPConfig.from_service("yahoo")


def test_attachments_shared_and_per_recipient(people, tmp_path):
    shared = tmp_path / "flyer.pdf"
    shared.write_bytes(b"%PDF-1.4 flyer")
    for p in people:
        (tmp_path / f"cert_{p['id']}.txt").write_text(f"certificate {p['first_name']}", encoding="utf-8")
    rows = [dict(p, cert=str(tmp_path / "cert_{id}.txt")) for p in people]
    report = mail_merge(TPL, rows, sender=SENDER, attachments=[shared], attachment_field="cert")
    parts = list(report.messages[1].iter_attachments())
    assert [(a.get_filename(), a.get_content_type()) for a in parts] == [
        ("flyer.pdf", "application/pdf"),
        ("cert_2.txt", "text/plain"),
    ]
    assert parts[1].get_content() == "certificate Bo"


def test_missing_attachment_blocks_sending(people, tmp_path):
    with pytest.raises(DataError, match="attachment not found"):
        mail_merge(TPL, people, sender=SENDER, attachments=[tmp_path / "nope.pdf"])
    rows = [dict(p, cert="missing_{id}.pdf") for p in people]
    with pytest.raises(DataError, match="row 1: attachment not found: missing_1.pdf"):
        mail_merge(TPL, rows, sender=SENDER, attachment_field="cert")


def test_invalid_sender_and_header_addresses(people):
    with pytest.raises(DataError, match="invalid sender"):
        mail_merge(TPL, people, sender="team at example.org")
    cc = Template(subject="s", text="t", headers={"Cc": "{advisor}"})
    rows = [dict(p, advisor="Prof. Lee <lee@example.org>, dean@example.org") for p in people]
    cc_header = mail_merge(cc, rows, sender=SENDER).messages[0]["Cc"]
    assert [a.addr_spec for a in cc_header.addresses] == ["lee@example.org", "dean@example.org"]
    rows[2]["advisor"] = "lee-at-example.org"
    with pytest.raises(DataError, match="row 3: invalid address in Cc"):
        mail_merge(cc, rows, sender=SENDER)


def test_missing_exclude_file_is_a_validation_error(people, tmp_path):
    with pytest.raises(DataError, match="exclude list: address list not found"):
        mail_merge(TPL, people, sender=SENDER, exclude=tmp_path / "responded.txt")


def test_address_with_trailing_text_is_rejected_not_rerouted(people):
    rows = [*people, dict(people[0], email="ann@example.org extra")]
    with pytest.raises(DataError, match="row 5: invalid email address 'ann@example.org extra'"):
        mail_merge(TPL, rows, sender=SENDER)


def test_exclusion_matches_display_name_and_case_variants(people):
    rows = [dict(people[0], email="Dr. Ann Smith <ANN@example.org>"), *people[1:]]
    report = mail_merge(TPL, rows, sender=SENDER, exclude=["ann@example.org"])
    assert [r.status for r in report.results] == ["skipped", "dry_run", "dry_run", "dry_run"]


def test_exclusion_that_matches_nobody_warns(people):
    report = mail_merge(TPL, people, sender=SENDER, exclude=["zed@example.org"])
    assert any("none of its 1 address(es)" in i.message for i in report.issues)


def test_reusing_a_log_without_resume_is_refused(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    with pytest.raises(DataError, match="already records 4 sent or uncertain address"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    with pytest.raises(DataError, match="already records"):  # the dry-run preview fails the same way
        mail_merge(TPL, people, sender=SENDER, log_path=log)
    assert sum(len(c.sent) for c in fake_smtp.instances) == 4


def test_resume_with_a_missing_or_empty_log(people, tmp_path):
    with pytest.raises(DataError, match="does not exist, so resuming would skip nobody"):
        mail_merge(TPL, people, sender=SENDER, log_path=tmp_path / "typo.jsonl", resume=True)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, log_path=empty, resume=True)
    assert any("records no sent messages" in i.message for i in report.issues)


def test_disconnect_after_data_is_not_retried(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    fake_smtp.failures = [("after_data", smtplib.SMTPServerDisconnected("reply lost"))]
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert [r.status for r in report.results] == ["uncertain", "sent", "sent", "sent"]
    delivered = [m["To"] for c in fake_smtp.instances for m in c.sent]
    assert delivered.count("ann@example.org") == 1
    assert [r["status"] for r in read_log(log)][0] == "uncertain"
    assert "uncertain: 1" in report.summary()

    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert again.skipped == 4
    assert [m["To"] for c in fake_smtp.instances for m in c.sent].count("ann@example.org") == 1


class _Server:
    """A minimal SMTP server on a real socket that misbehaves on request.

    ``script`` holds one action per DATA command, used in order: None replies
    normally; "rcpt" closes at RCPT; "data_cmd" closes after the DATA command;
    "payload" closes partway through the message; "data" queues the message
    and closes without a reply; "reply25" queues it and sends a cut-off "25";
    a number queues it and waits that many seconds before replying 250.
    """

    def __init__(self, script):
        import socket
        import threading

        self.script = list(script)
        self.messages = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as reader:
                conn.sendall(b"220 test\r\n")
                self._session(conn, reader)

    def _session(self, conn, reader):
        import time

        while line := reader.readline():
            verb = line[:4].upper()
            if verb == b"RCPT" and self.script and self.script[0] == "rcpt":
                self.script.pop(0)
                return
            if verb == b"DATA":
                action = self.script.pop(0) if self.script else None
                if action == "data_cmd":
                    return
                conn.sendall(b"354 go\r\n")
                if action == "payload":
                    reader.readline()
                    return
                self.messages.append(b"".join(iter(reader.readline, b".\r\n")))
                if action == "data":
                    return
                if action == "reply25":
                    conn.sendall(b"25")
                    return
                if isinstance(action, (int, float)):
                    time.sleep(action)
                conn.sendall(b"250 queued\r\n")
            elif verb == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:
                conn.sendall(b"250 ok\r\n")

    def recipients(self):
        return [next(x for x in m.split(b"\r\n") if x.startswith(b"To:"))[4:].decode() for m in self.messages]


def test_real_smtplib_retries_before_data_but_not_after(people, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    # Consumed in order: ann's first try is cut at RCPT and her retry succeeds,
    # bo's reply is lost after his data, cy succeeds.
    server = _Server(script=["rcpt", None, "data", None])
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "none"))
    report = mail_merge(TPL, people[:3], sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    server.sock.close()
    assert [r.status for r in report.results] == ["sent", "uncertain", "sent"]
    assert server.recipients() == ["ann@example.org", "bo@example.org", "cy@example.org"]


@pytest.mark.parametrize(
    ("action", "status", "copies"),
    [
        ("data_cmd", "sent", 1),  # dropped before 354: the server has nothing, so retry
        ("data", "uncertain", 1),  # queued, reply lost: never retry
        ("reply25", "uncertain", 1),  # queued, reply cut short: never retry
    ],
)
def test_real_smtplib_each_failure_point(people, tmp_path, monkeypatch, action, status, copies):
    monkeypatch.setattr("time.sleep", lambda s: None)
    server = _Server(script=[action])
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "none"))
    report = mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    server.sock.close()
    assert [r.status for r in report.results] == [status]
    assert server.recipients().count("ann@example.org") == copies


def test_real_smtplib_waits_longer_for_the_reply_to_the_message(people, tmp_path):
    server = _Server(script=[1.5, None])  # the reply comes after the 0.5 s socket timeout
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "none", timeout=0.5), data_timeout=5)
    report = mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    server.sock.close()
    assert [r.status for r in report.results] == ["sent", "sent"]


def test_timeout_and_methods_are_restored_after_a_send(people):
    server = _Server(script=[None])
    transport = SMTPTransport(SMTPConfig("127.0.0.1", server.port, "none", timeout=0.5), data_timeout=5)
    transport.open()
    message = mail_merge(TPL, people[:1], sender=SENDER).messages[0]
    transport.send(message)
    assert transport._smtp.sock.gettimeout() == 0.5
    assert "data" not in vars(transport._smtp) and "send" not in vars(transport._smtp)
    transport.close()
    server.sock.close()


def test_garbled_reply_after_data_is_uncertain_but_4xx_is_retried(people, fake_smtp, tmp_path):
    fake_smtp.failures = [
        ("after_data", smtplib.SMTPDataError(-1, b"garbled")),  # ann: unclear, never retried
        ("after_data", smtplib.SMTPDataError(451, b"try later")),  # bo: refused for now, retried
        None,
    ]
    report = mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l")
    assert [r.status for r in report.results] == ["uncertain", "sent"]
    delivered = [m["To"] for c in fake_smtp.instances for m in c.sent]
    assert delivered.count("ann@example.org") == 1 and delivered.count("bo@example.org") == 1


def test_ctrl_c_while_awaiting_the_reply_is_logged_as_uncertain(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    fake_smtp.failures = [None, ("after_data", KeyboardInterrupt())]
    with pytest.raises(KeyboardInterrupt):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert [(r["to"], r["status"]) for r in read_log(log)] == [
        ("ann@example.org", "sent"),
        ("bo@example.org", "uncertain"),
    ]
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["skipped", "skipped", "sent", "sent"]


def test_header_that_cannot_be_written_fails_validation(people):
    cc = Template(subject="s", text="t", headers={"Cc": "{advisor}"})
    rows = [dict(p, advisor="Lee <lee@example.org>") for p in people]
    rows[1]["advisor"] = "\u00a0boss@example.org"  # a no-break space before the address
    with pytest.raises(DataError, match="row 2: invalid address in Cc"):
        mail_merge(cc, rows, sender=SENDER)


def test_drop_while_writing_the_message_is_retried(people, fake_smtp, tmp_path):
    fake_smtp.failures = [("payload", smtplib.SMTPServerDisconnected("reset")), None]
    report = mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l")
    assert [r.status for r in report.results] == ["sent"]
    assert [m["To"] for c in fake_smtp.instances for m in c.sent] == ["ann@example.org"]


def test_resume_with_another_mailings_log_is_refused(people, fake_smtp, tmp_path):
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"to": "zed@example.org", "status": "sent"}) + "\n", encoding="utf-8")
    with pytest.raises(DataError, match="none of them is in this recipient data"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=other, resume=True)
    assert fake_smtp.instances == []


def test_resume_reads_logs_from_version_0_2_0(people, fake_smtp, tmp_path):
    # 0.2.0 accepted "ann@example.org extra" and mailed ann@example.org.
    log = tmp_path / "old.jsonl"
    log.write_text(json.dumps({"to": "ann@example.org extra", "status": "sent"}) + "\n", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "sent", "sent", "sent"]


def test_two_runs_cannot_share_a_log(people, fake_smtp, tmp_path):
    from email_merge_tool.sendlog import SendLog

    log = tmp_path / "log.jsonl"
    with SendLog(log) as other_run:
        other_run.lock()
        with pytest.raises(DataError, match="in use by another run"):
            mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert fake_smtp.instances == []
    assert mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log).sent == 4


def test_a_torn_last_line_naming_nobody_in_an_old_log_stops_the_run(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text('{"to": "bo@example.org", "status": "sent"}\n{"to": "cy@exa', encoding="utf-8")  # crash mid-line
    before = log.read_bytes()
    with pytest.raises(DataError, match="line 2 is damaged .*may record a message that was sent"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert log.read_bytes() == before and fake_smtp.instances == []


def test_dry_run_does_not_create_the_log(people, tmp_path):
    mail_merge(TPL, people, sender=SENDER, log_path=tmp_path / "log.jsonl")
    assert not (tmp_path / "log.jsonl").exists()


def test_limit_counts_uncertain_messages(people, fake_smtp, tmp_path):
    fake_smtp.failures = [("after_data", smtplib.SMTPServerDisconnected("reply lost"))]
    report = mail_merge(
        TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l.jsonl", limit=2
    )
    assert [r.status for r in report.results] == ["uncertain", "sent", "skipped", "skipped"]


def test_empty_exclusion_list_warns(people, tmp_path):
    empty = tmp_path / "optout.txt"
    empty.write_text("# nobody yet\n", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, exclude=empty)
    assert any("holds no addresses" in str(i) for i in report.issues)


def test_a_transport_that_refuses_the_to_address_fails_the_row(people, tmp_path):
    class PartlyRefusing:
        def open(self):
            pass

        def send(self, message):
            if message["To"] == "bo@example.org":
                return {"Bo@Example.org": (554, b"5.7.1 policy"), "x@example.org": (550, b"no")}
            return {"lee@example.org": (550, b"5.1.1 no such user")}

        def close(self):
            pass

    log = tmp_path / "log.jsonl"
    report = mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=PartlyRefusing(), log_path=log)
    assert [(r.status, r.detail) for r in report.results] == [
        ("sent", "some recipients refused: lee@example.org (550 5.1.1 no such user)"),
        (
            "failed",
            "recipient refused: Bo@Example.org (554 5.7.1 policy); the other recipients were sent the message",
        ),
    ]
    assert sent_addresses(log) == {"ann@example.org"}


def test_max_consecutive_failures_must_not_be_negative(people):
    with pytest.raises(ValueError, match="max_consecutive_failures"):
        mail_merge(TPL, people, sender=SENDER, max_consecutive_failures=-1)


def test_failures_in_a_row_stop_with_the_fake(people, fake_smtp, tmp_path):
    fake_smtp.failures = [smtplib.SMTPDataError(554, b"5.7.1 rejected")] * 4
    with pytest.raises(FatalSendError, match="stopped after 2 failed messages in a row"):
        mail_merge(
            TPL,
            people,
            sender=SENDER,
            dry_run=False,
            transport=gmail(),
            log_path=tmp_path / "l",
            max_consecutive_failures=2,
        )
    assert [r["status"] for r in read_log(tmp_path / "l")] == ["failed", "failed"]


def test_starttls_on_port_465_times_out_with_a_hint(monkeypatch):
    def hang(host, port, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(smtplib, "SMTP", hang)
    transport = SMTPTransport(SMTPConfig("smtp.example.org", 465, "starttls"))
    with pytest.raises(FatalSendError, match=r"could not connect to smtp.example.org:465 \(timed out\); port 465"):
        transport.open()


def test_a_refused_login_on_reconnect_stops_at_once(people, fake_smtp, tmp_path):
    def password_changed(result):
        fake_smtp.login_error = smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials")

    fake_smtp.failures = [None, smtplib.SMTPServerDisconnected("gone")]
    with pytest.raises(FatalSendError, match="login to smtp.gmail.com failed") as info:
        mail_merge(
            TPL,
            people,
            sender=SENDER,
            dry_run=False,
            transport=gmail(),
            log_path=tmp_path / "l",
            progress=password_changed,
        )
    assert fake_smtp.sleeps == [2.0]  # the dropped connection is retried once; the refused login is not
    assert [r.status for r in info.value.report.results] == ["sent", "failed"]


class Scripted:
    """A custom transport whose send() runs the next step of a script: None delivers, an exception is raised."""

    def __init__(self, *steps, open_error=None, close_error=None):
        self.steps = list(steps)
        self.open_error, self.close_error = open_error, close_error
        self.sent = []
        self.closed = False

    def open(self):
        if self.open_error:
            raise self.open_error

    def send(self, message):
        step = self.steps.pop(0) if self.steps else None
        if step is not None:
            raise step
        self.sent.append(message["To"])

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


def test_an_unexpected_transport_error_stops_with_the_report(people, tmp_path):
    log = tmp_path / "log.jsonl"
    transport = Scripted(None, RuntimeError("HTTP 500 from the provider"))
    with pytest.raises(TransportError, match="RuntimeError: HTTP 500 from the provider") as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=transport, log_path=log)
    assert isinstance(info.value, FatalSendError) and isinstance(info.value.__cause__, RuntimeError)
    assert [(r.to, r.status) for r in info.value.report.results] == [
        ("ann@example.org", "sent"),
        ("bo@example.org", "uncertain"),  # the provider may have taken it before failing
    ]
    assert [r["status"] for r in read_log(log)] == ["sent", "uncertain"]
    assert transport.closed

    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=Scripted(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["skipped", "skipped", "sent", "sent"]


def test_a_transport_that_cannot_open_stops_before_sending(people, tmp_path):
    transport = Scripted(open_error=ConnectionError("no route to the API"))
    with pytest.raises(TransportError, match="could not open: ConnectionError: no route to the API") as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    assert info.value.report.results == [] and transport.sent == []


def test_a_failing_close_after_the_run_keeps_the_report(people):
    transport = Scripted(close_error=OSError("flush failed"))
    with pytest.raises(TransportError, match="closing the transport failed after the run") as info:
        mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=transport)
    assert info.value.report.sent == 2


def test_a_failing_close_does_not_hide_the_error_that_stopped_the_run(people, tmp_path):
    refusal = AccountRefusedError("quota", smtp_code=550, smtp_error="5.4.5 Daily limit")
    transport = Scripted(None, refusal, close_error=OSError("flush failed"))
    with pytest.raises(AccountRefusedError) as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=transport, log_path=tmp_path / "l")
    assert info.value.report.summary() == "sent: 1, failed: 1"


def test_sending_without_a_log_warns(people, fake_smtp, tmp_path):
    def warned(report):
        return [str(i) for i in report.issues if "sending without a log" in i.message]

    assert warned(mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail())) == [
        "warning: send log: sending without a log: a run that stops part-way cannot be resumed, and only the "
        "report (exc.report on an error) says who was sent the message; pass log_path= (--log)"
    ]
    assert not warned(mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l"))
    assert not warned(mail_merge(TPL, people, sender=SENDER))


def test_a_transport_reports_bounces_with_the_reply(people, tmp_path):
    from email_merge_tool import PermanentSendError

    class Provider:
        def open(self):
            pass

        def send(self, message):
            if message["To"] == "ann@example.org":
                raise PermanentSendError("hard bounce", smtp_code=550, smtp_error="5.1.1 mailbox does not exist")
            if message["To"] == "bo@example.org":
                return {"bo@example.org": (550, "5.2.1 mailbox disabled")}  # text may be str

        def close(self):
            pass

    log = tmp_path / "log.jsonl"
    report = mail_merge(TPL, people[:3], sender=SENDER, dry_run=False, transport=Provider(), log_path=log)
    assert [(r.status, r.smtp_code, r.enhanced_status) for r in report.results] == [
        ("bounced", 550, "5.1.1"),
        ("bounced", 550, "5.2.1"),
        ("sent", None, None),
    ]
    assert report.bounced == 2 and report.failed == 0
    assert sent_addresses(log) == {"cy@example.org"}
    from email_merge_tool import bounced_addresses

    assert bounced_addresses(log) == {"ann@example.org", "bo@example.org"}


def test_retry_bounced_needs_resume(people, tmp_path):
    with pytest.raises(ValueError, match="retry_bounced=True needs resume=True"):
        mail_merge(TPL, people, sender=SENDER, log_path=tmp_path / "l", retry_bounced=True)


def test_a_dry_run_resume_shows_bounced_addresses_as_skipped(people, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text(
        json.dumps({"to": "ann@example.org", "status": "sent"})
        + "\n"
        + json.dumps({"to": "Bo@Example.org", "status": "bounced", "smtp_code": 550, "enhanced_status": "5.1.1"})
        + "\n",
        encoding="utf-8",
    )
    report = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "skipped", "dry_run", "dry_run"]
    again = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True, retry_bounced=True)
    assert [r.status for r in again.results] == ["skipped", "dry_run", "dry_run", "dry_run"]


def test_only_refusal_entries_count_as_refused(people):
    class Provider:
        def open(self):
            pass

        def send(self, message):
            if message["To"] == "ann@example.org":
                return {"id": "prov-123", "status": "queued"}  # a provider's receipt
            if message["To"] == "bo@example.org":
                return "prov-456"
            return {"MessageId": "x", "lee@example.org": (550, b"5.1.1 no such user")}

        def close(self):
            pass

    report = mail_merge(TPL, people[:3], sender=SENDER, dry_run=False, transport=Provider())
    assert [(r.status, r.detail) for r in report.results] == [
        ("sent", ""),
        ("sent", ""),
        ("sent", "some recipients refused: lee@example.org (550 5.1.1 no such user)"),
    ]


def test_a_dry_run_transport_makes_a_dry_run(people, tmp_path):
    from email_merge_tool import DryRunTransport

    log = tmp_path / "log.jsonl"
    outbox = DryRunTransport(tmp_path / "outbox")
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=outbox, log_path=log)
    assert report.count("dry_run") == 4 and report.sent == 0
    assert not log.exists()  # nothing was sent, so nothing is logged
    assert len(list((tmp_path / "outbox").glob("*.eml"))) == 4 and len(outbox.messages) == 4

    preview = DryRunTransport()
    report = mail_merge(TPL, people, sender=SENDER, transport=preview)  # used in the default dry run too
    assert len(preview.messages) == 4 and not any(i.where == "transport" for i in report.issues)
    with pytest.raises(ValueError, match="output_dir= or a DryRunTransport, not both"):
        mail_merge(TPL, people, sender=SENDER, transport=DryRunTransport(), output_dir=tmp_path / "x")


def test_the_transport_contract_is_exported():
    from email_merge_tool import DryRunTransport, EmailMergeError, PermanentSendError, TemplateError, Transport

    assert isinstance(gmail(), Transport) and isinstance(DryRunTransport(), Transport)
    assert not isinstance(object(), Transport)
    for error in (DataError("x"), TemplateError("x"), PermanentSendError("x"), FatalSendError("x")):
        assert isinstance(error, EmailMergeError)
    assert isinstance(DataError("x"), ValueError) and isinstance(TemplateError("x"), ValueError)
    assert issubclass(TransportError, FatalSendError) and issubclass(AccountRefusedError, EmailMergeError)


def test_a_message_over_max_message_size_fails_validation(people, tmp_path):
    report_pdf = tmp_path / "report.pdf"
    report_pdf.write_bytes(b"%PDF" + bytes(300_000))
    with pytest.raises(DataError) as info:
        mail_merge(TPL, people[:2], sender=SENDER, attachments=[report_pdf], max_message_size=300_000)
    assert [i.row for i in info.value.issues] == [1, 2]
    message = info.value.issues[0].message
    assert message.startswith("the message is 0.4 MB as sent, over the 0.3 MB limit (max_message_size, --max-size)")
    assert "attachments: report.pdf (0.3 MB)" in message
    for off in (None, 0):
        assert mail_merge(TPL, people[:2], sender=SENDER, attachments=[report_pdf], max_message_size=off).messages
    assert mail_merge(TPL, people[:2], sender=SENDER, attachments=[report_pdf]).messages  # the default is 25 MB
    with pytest.raises(ValueError, match="max_message_size must be >= 0"):
        mail_merge(TPL, people, sender=SENDER, max_message_size=-1)


def test_large_messages_get_one_warning(people, tmp_path, monkeypatch):
    monkeypatch.setattr("email_merge_tool.merge.LARGE_MESSAGE", 2_000)
    rows = [dict(p, note="x" * (3_000 if p["id"] in ("2", "3") else 10) + "y" * (int(p["id"]) * 10)) for p in people]
    report = mail_merge(Template(subject="s", text="{note}"), rows, sender=SENDER)
    notes = [str(i) for i in report.issues if i.where == "message size"]
    assert len(notes) == 1
    assert notes[0].startswith("warning: message size: 2 message(s) are over 2,000 bytes (the largest, row 3, is ")


def test_envelope_from_is_validated_for_every_row(people):
    rows = [dict(p, id="4 4" if p["id"] == "4" else p["id"]) for p in people]
    with pytest.raises(DataError) as info:
        mail_merge(TPL, rows, sender=SENDER, envelope_from="bounces+{id}@example.org")
    assert [str(i) for i in info.value.issues] == [
        "error: row 4: invalid envelope sender (envelope_from) 'bounces+4 4@example.org': "
        "unexpected text or punctuation around the address"
    ]
    with pytest.raises(DataError, match="row 1: invalid envelope sender"):
        mail_merge(TPL, people, sender=SENDER, envelope_from="bounces")
    with pytest.raises(DataError, match="campaign"):
        mail_merge(TPL, people, sender=SENDER, envelope_from="bounces+{campaign}@example.org")


def test_envelope_from_needs_a_transport_that_takes_it(people, fake_smtp):
    class Plain:
        def open(self):
            pass

        def send(self, message):
            pass

        def close(self):
            pass

    class Flexible(Plain):
        envelopes = []

        def send(self, message, **options):
            self.envelopes.append(options["envelope_from"])

    with pytest.raises(ValueError, match="envelope_from needs a transport whose send\\(\\) takes envelope_from"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=Plain(), envelope_from="b@example.org")
    mail_merge(TPL, people[:2], sender=SENDER, dry_run=False, transport=Flexible(), envelope_from="b+{id}@example.org")
    assert Flexible.envelopes == ["b+1@example.org", "b+2@example.org"]

    class Preview(Plain):
        delivers = False

    report = mail_merge(TPL, people, sender=SENDER, transport=Preview(), envelope_from="b@example.org")  # a dry run
    assert report.count("dry_run") == 4
    mail_merge(
        TPL, people[:1], sender=SENDER, dry_run=False, transport=gmail(), envelope_from="Bounces <b@example.org>"
    )
    assert fake_smtp.instances[0].envelopes[0][0] == "b@example.org"


def test_fallbacks_fill_empty_values_without_a_warning(people):
    rows = [dict(p, first_name="" if p["id"] == "2" else p["first_name"]) for p in people]
    friendly = Template(subject="Hello {first_name|there}", text="Dear {first_name|colleague},\nWelcome.\n")
    report = mail_merge(friendly, rows, sender=SENDER)
    assert report.issues == []
    assert report.messages[1]["Subject"] == "Hello there"
    assert "Dear colleague," in report.messages[1].get_body(("plain",)).get_content()
    mixed = Template(subject="Hello {first_name|there}", text="Dear {first_name},\nWelcome.\n")
    assert [str(i) for i in mail_merge(mixed, rows, sender=SENDER).issues] == [
        "warning: row 2: empty value for {first_name}"
    ]


def test_old_bounced_records_are_checked_again(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    records = [
        {
            "to": "ann@example.org",
            "status": "bounced",
            "smtp_code": 550,
            "enhanced_status": "5.1.90",
            "detail": "550 5.1.90 Your daily limit for message recipients was reached",
        },
        {
            "to": "bo@example.org",
            "status": "bounced",
            "smtp_code": 550,
            "enhanced_status": "5.1.1",
            "detail": "recipient refused: bo@example.org (550 5.1.1 No such user)",
        },
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    assert bounced_addresses(log) == {"bo@example.org"}
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in report.results] == ["sent", "skipped", "sent", "sent"]
    assert (
        f"1 bounced record(s) in {log} are no longer counted as bounces (for example 5.1.90, a daily limit) "
        "and will be tried again"
    ) in [i.message for i in report.issues if i.where == "send log"]


class _InterruptedReply(dict):
    """A sendmail result whose reading is cut short by Ctrl-C, after the server accepted the message."""

    def items(self):
        raise KeyboardInterrupt


def test_interrupt_after_the_server_accepted_is_uncertain(people, fake_smtp, monkeypatch, tmp_path):
    log = tmp_path / "log.jsonl"
    sendmail = fake_smtp.sendmail

    def accepted_then_interrupted(self, *args, **kwargs):
        sendmail(self, *args, **kwargs)
        return _InterruptedReply()

    monkeypatch.setattr(fake_smtp, "sendmail", accepted_then_interrupted)
    transport = gmail()
    with pytest.raises(KeyboardInterrupt):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=transport, log_path=log)
    assert transport.transmitted is True
    assert [(r.get("type"), r.get("to"), r.get("status")) for r in read_log(log, all_records=True)] == [
        ("run", None, None),
        ("sending", "ann@example.org", None),
        (None, "ann@example.org", "uncertain"),
        ("run_end", None, None),
    ]
    monkeypatch.setattr(fake_smtp, "sendmail", sendmail)
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["skipped", "sent", "sent", "sent"]
    assert [m["To"] for c in fake_smtp.instances for m in c.sent].count("ann@example.org") == 1


def test_interrupt_after_deliver_returned_is_never_failed(people, fake_smtp, monkeypatch, tmp_path):
    from email_merge_tool import merge

    log = tmp_path / "log.jsonl"
    deliver = merge._deliver

    def sent_then_interrupted(*args, **kwargs):
        deliver(*args, **kwargs)
        raise KeyboardInterrupt  # after the server took it, before mail_merge saw the result

    monkeypatch.setattr(merge, "_deliver", sent_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    ((to, status, detail),) = [(r["to"], r["status"], r["detail"]) for r in read_log(log)]
    assert (to, status) == ("ann@example.org", "uncertain") and "may have arrived" in detail
    monkeypatch.setattr(merge, "_deliver", deliver)
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["skipped", "sent", "sent", "sent"]
    assert [m["To"] for c in fake_smtp.instances for m in c.sent].count("ann@example.org") == 1


def test_interrupt_before_the_send_is_failed_and_resumed(people, fake_smtp, monkeypatch, tmp_path):
    from email_merge_tool import merge

    log = tmp_path / "log.jsonl"
    stamp_date = merge.stamp_date

    def interrupted(message):
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "stamp_date", interrupted)
    with pytest.raises(KeyboardInterrupt):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert [(r["to"], r["status"], r["detail"]) for r in read_log(log)] == [
        ("ann@example.org", "failed", "interrupted before the message was sent")
    ]
    monkeypatch.setattr(merge, "stamp_date", stamp_date)
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["sent"] * 4


def test_seed_with_index_is_logged_as_int(people, fake_smtp, tmp_path):
    class Seed:
        def __index__(self):
            return 7

    a = Template(subject="a", text="a", name="a")
    b = Template(subject="b", text="b", name="b")
    log = tmp_path / "log.jsonl"
    report = mail_merge([a, b], people, sender=SENDER, seed=Seed(), dry_run=False, transport=gmail(), log_path=log)
    assert report.sent == 4
    assert {r["seed"] for r in read_log(log)} == {7}
    assert report.assignments == mail_merge([a, b], people, sender=SENDER, seed=7).assignments


def test_log_write_failure_after_send_stops_and_resume_skips(people, fake_smtp, monkeypatch, tmp_path):
    from email_merge_tool.sendlog import SendLog

    log = tmp_path / "log.jsonl"
    write = SendLog.write

    def disk_full_on_outcomes(self, **fields):
        if "status" in fields:
            raise OSError(28, "No space left on device")
        write(self, **fields)

    monkeypatch.setattr(SendLog, "write", disk_full_on_outcomes)
    with pytest.raises(FatalSendError, match="could not record that ann@example.org is sent .*uncertain") as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert [r.status for r in info.value.report.results] == ["sent"]
    monkeypatch.setattr(SendLog, "write", write)
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [(r.status, r.detail) for r in again.results][0] == (
        "skipped",
        "may have been sent when an earlier run stopped (no outcome was logged)",
    )
    assert [m["To"] for c in fake_smtp.instances for m in c.sent].count("ann@example.org") == 1


def test_failed_sending_write_sends_nothing(people, fake_smtp, monkeypatch, tmp_path):
    from email_merge_tool.sendlog import SendLog

    def disk_full(self, **fields):
        if fields.get("type") == "sending":
            raise OSError(28, "No space left on device")
        write(self, **fields)

    write = SendLog.write
    monkeypatch.setattr(SendLog, "write", disk_full)
    with pytest.raises(FatalSendError, match="could not write to the send log .*ann@example.org was not sent") as info:
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "log.jsonl")
    assert info.value.report.results == []
    assert [c.sent for c in fake_smtp.instances] == [[]]


def test_surrogate_detail_is_logged(people, tmp_path):
    from email_merge_tool import PermanentSendError

    class Refusing:
        def open(self):
            pass

        def send(self, message):
            raise PermanentSendError("bad \udc80 name")

        def close(self):
            pass

    log = tmp_path / "log.jsonl"
    report = mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=Refusing(), log_path=log)
    assert report.failed == 1
    assert [r["detail"] for r in read_log(log)] == ["bad \udc80 name"]
    assert b"\\udc80" in log.read_bytes() and log.read_bytes().decode("utf-8")


def test_a_sending_record_without_an_outcome_is_uncertain(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    sending = {"type": "sending", "to": "ann@example.org", "variant": None, "message_id": "<x@example.org>"}
    log.write_text(json.dumps(sending) + "\n", encoding="utf-8")
    with pytest.raises(DataError, match="already records 1 sent or uncertain"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    preview = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)
    assert [(r.status, r.detail) for r in preview.results][0] == (
        "skipped",
        "may have been sent when an earlier run stopped (no outcome was logged)",
    )
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    closed = [r for r in read_log(log) if r["to"] == "ann@example.org"]
    assert [(r["status"], r["message_id"]) for r in closed] == [("uncertain", "<x@example.org>")]
    assert "ann@example.org" not in [m["To"] for c in fake_smtp.instances for m in c.sent]


def test_a_resume_with_nothing_left_opens_no_connection_and_writes_nothing(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    before = log.read_bytes()
    seen = []
    report = mail_merge(
        TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True, progress=seen.append
    )
    assert [(r.status, r.detail) for r in report.results] == [("skipped", "already in the send log")] * 4
    assert len(seen) == 4 and len(fake_smtp.instances) == 1  # only the first run connected
    assert log.read_bytes() == before


def test_skipped_rows_are_counted_in_run_end_not_logged(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, limit=2)
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r["status"] for r in read_log(log)] == ["sent"] * 4  # no 'skipped' lines
    first_end, second_end = [r for r in read_log(log, all_records=True) if r.get("type") == "run_end"]
    assert first_end["skipped"] == {"limit reached": 2}
    assert second_end["skipped"] == {"already in the send log": 2} and second_end["counts"] == {"sent": 2, "skipped": 2}


def _two_courses():
    return [
        {"email": "ann@example.org", "first_name": "Ann", "course": "Biology"},
        {"email": "ann@example.org", "first_name": "Ann", "course": "Chemistry"},
        {"email": "bo@example.org", "first_name": "Bo", "course": "Biology"},
    ]


COURSE = Template(subject="Your {course} grade", text="Dear {first_name}, here is your {course} grade.")


def test_resume_with_duplicates_sends_the_rows_that_were_not_sent(fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    rows = _two_courses()
    fake_smtp.failures = [None, smtplib.SMTPSenderRefused(550, b"5.4.5 Daily user sending limit exceeded", "t")]
    with pytest.raises(AccountRefusedError):
        mail_merge(COURSE, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, allow_duplicates=True)
    assert len({r["row_key"] for r in read_log(log)}) == 2

    again = mail_merge(
        COURSE, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True, allow_duplicates=True
    )
    assert [(r.status, r.detail) for r in again.results] == [
        ("skipped", "already in the send log"),
        ("sent", ""),
        ("sent", ""),
    ]
    subjects = [m["Subject"] for c in fake_smtp.instances for m in c.sent]
    assert subjects == ["Your Biology grade", "Your Chemistry grade", "Your Biology grade"]  # Ann's Biology once


def test_an_edited_duplicate_row_skips_all_rows_of_that_address(fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    rows = _two_courses()
    mail_merge(COURSE, rows[:1], sender=SENDER, dry_run=False, transport=gmail(), log_path=log, allow_duplicates=True)
    rows[0] = dict(rows[0], first_name="Annie")  # the Biology row was edited after it was sent
    report = mail_merge(COURSE, rows, sender=SENDER, log_path=log, resume=True, allow_duplicates=True)
    assert [r.status for r in report.results] == ["skipped", "skipped", "dry_run"]
    assert [i.message for i in report.issues if "rows are skipped" in i.message] == [
        "the log records a message to ann@example.org for a row that is not in the data any more (edited or "
        "removed), so all its rows are skipped; check them"
    ]


def test_an_identical_duplicate_row_is_sent_on_resume(fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    rows = [_two_courses()[0]] * 2
    mail_merge(
        COURSE, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, allow_duplicates=True, limit=1
    )
    again = mail_merge(
        COURSE, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True, allow_duplicates=True
    )
    assert [r.status for r in again.results] == ["skipped", "sent"]
    keys = [r["row_key"] for r in read_log(log)]
    assert keys[1] == keys[0] + "-2"


def test_an_older_record_without_a_row_skips_every_row_of_its_address(fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({"to": "ann@example.org", "status": "sent"}) + "\n", encoding="utf-8")
    report = mail_merge(COURSE, _two_courses(), sender=SENDER, log_path=log, resume=True, allow_duplicates=True)
    assert [r.status for r in report.results] == ["skipped", "skipped", "dry_run"]  # an older record names no row
    assert any("without naming its row" in i.message for i in report.issues)


def test_limit_counts_failed_attempts(people, fake_smtp, tmp_path):
    rows = [*people, {"email": "ed@example.org", "first_name": "Ed", "dept": "bio", "id": "5"}]
    fake_smtp.failures = [smtplib.SMTPRecipientsRefused({"ann@example.org": (550, b"5.7.1 policy")})]
    report = mail_merge(TPL, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "l", limit=3)
    assert [r.status for r in report.results] == ["failed", "sent", "sent", "skipped", "skipped"]
    assert [r.detail for r in report.results][3:] == ["limit reached"] * 2
    assert len(fake_smtp.instances[0].sent) == 2


def _log_line(hours_ago, **record):
    from datetime import datetime, timedelta, timezone

    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return json.dumps({"timestamp": when.isoformat(timespec="seconds"), **record}) + "\n"


def test_daily_limit_counts_the_last_24_hours_with_cc(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text(
        _log_line(1, to="ann@example.org", status="sent", cc=["lee@example.org"])  # 2 recipients
        + _log_line(25, to="bo@example.org", status="sent"),  # more than a day ago
        encoding="utf-8",
    )
    rows = [*people, {"email": "ed@example.org", "first_name": "Ed", "dept": "bio", "id": "5"}]
    preview = mail_merge(TPL, rows, sender=SENDER, log_path=log, resume=True, daily_limit=4)
    assert [(r.status, r.detail) for r in preview.results][2:] == [
        ("dry_run", ""),
        ("dry_run", ""),
        ("skipped", "daily limit reached"),
    ]
    assert [i.message for i in preview.issues if i.where == "daily limit"] == [
        "2 of 4 recipients used in the last 24 hours; 2 left, so 1 message(s) wait for a later run "
        "(counts this log only)"
    ]
    report = mail_merge(
        TPL, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True, daily_limit=4
    )
    assert [r.status for r in report.results] == ["skipped", "skipped", "sent", "sent", "skipped"]
    cc = Template(subject="s", text="t", headers={"Cc": "lee@example.org"})
    again = mail_merge(cc, rows, sender=SENDER, log_path=log, resume=True, daily_limit=5)
    assert [r.detail for r in again.results][4] == "daily limit reached"  # 4 used, 1 left, and ed's costs 2
    assert [r.status for r in mail_merge(cc, rows, sender=SENDER, log_path=log, resume=True, daily_limit=6).results][
        4
    ] == "dry_run"


def test_daily_limit_needs_a_log(people):
    with pytest.raises(ValueError, match="daily_limit needs log_path"):
        mail_merge(TPL, people, sender=SENDER, daily_limit=10)


def test_should_stop_ends_the_run_between_messages(people, fake_smtp, tmp_path):
    from email_merge_tool import RunStoppedError

    log = tmp_path / "log.jsonl"
    asked = []
    with pytest.raises(RunStoppedError, match="stopped on request after 1 of 4 recipient") as info:
        mail_merge(
            TPL,
            people,
            sender=SENDER,
            dry_run=False,
            transport=gmail(),
            log_path=log,
            progress=asked.append,
            should_stop=lambda: bool(asked),
        )
    assert [(r.to, r.status) for r in info.value.report.results] == [("ann@example.org", "sent")]
    end = list(read_log(log, all_records=True))[-1]
    assert end["type"] == "run_end" and end["stopped"].startswith("stopped on request")
    again = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in again.results] == ["skipped", "sent", "sent", "sent"]


def test_exclude_sources_are_unioned_and_counted(people, tmp_path):
    optouts = tmp_path / "optouts.txt"
    optouts.write_text("ann@example.org\nbo@example.org\n", encoding="utf-8")

    class FakeFrame:
        columns = ["email"]

        def to_dict(self, orient):
            return [{"email": "di@example.org"}, {"email": "bo@example.org"}]

    report = mail_merge(TPL, people, sender=SENDER, exclude=[optouts, ["cy@example.org"], FakeFrame()])
    assert [(r.to, r.detail) for r in report.results if r.status == "skipped"] == [
        ("ann@example.org", f"excluded ({optouts})"),
        ("bo@example.org", f"excluded ({optouts})"),  # the first list holding it is named
        ("cy@example.org", "excluded (list 2)"),
        ("di@example.org", "excluded (DataFrame 3)"),
    ]
    assert report.skip_counts() == {f"excluded ({optouts})": 2, "excluded (list 2)": 1, "excluded (DataFrame 3)": 1}
    loose = mail_merge(TPL, people, sender=SENDER, exclude=["cy@example.org", optouts, "di@example.org"])
    assert loose.skip_counts() == {f"excluded ({optouts})": 2, "excluded (exclude= list)": 2}


def test_each_exclusion_list_is_checked_on_its_own(people, tmp_path):
    empty = tmp_path / "optouts.txt"
    empty.write_text("# nobody yet\n", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, exclude=[empty, ["zed@example.org"], ["ann@example.org"]])
    assert [i.message for i in report.issues] == [
        f"{empty}: it holds no addresses, so nobody is excluded",
        "list 2: none of its 1 address(es) is in the recipient data",
    ]
    with pytest.raises(DataError) as caught:
        mail_merge(TPL, people, sender=SENDER, exclude=[tmp_path / "missing.txt", ["ann@example.org, responded"]])
    assert [str(i).split("\n")[0] for i in caught.value.issues] == [
        f"error: exclude list: address list not found: {tmp_path / 'missing.txt'}",
        "error: exclude list: 1 address list entry matches nobody:",
    ]


def _with_certificates(people, tmp_path):
    rows = []
    for p in people:
        cert = tmp_path / f"cert{p['id']}.txt"
        cert.write_text("certificate\n", encoding="utf-8")
        rows.append(dict(p, cert=str(cert)))
    return rows


def test_resume_does_not_need_files_of_people_already_sent(people, fake_smtp, tmp_path):
    rows = _with_certificates(people, tmp_path)
    log = tmp_path / "log.jsonl"
    options = dict(sender=SENDER, dry_run=False, transport=gmail(), log_path=log, attachment_field="cert")
    assert mail_merge(TPL, rows, limit=1, **options).sent == 1
    (tmp_path / "cert1.txt").unlink()  # tidied up after Ann's message went out
    report = mail_merge(TPL, rows, resume=True, **options)
    assert [(r.to, r.status) for r in report.results] == [
        ("ann@example.org", "skipped"),
        ("bo@example.org", "sent"),
        ("cy@example.org", "sent"),
        ("di@example.org", "sent"),
    ]


def test_an_excluded_row_does_not_block_the_run(people, tmp_path):
    rows = _with_certificates(people, tmp_path)
    rows[1]["cert"] = str(tmp_path / "gone.txt")
    rows[1]["first_name"] = ""  # no empty-value warning either: the row is not sent
    report = mail_merge(TPL, rows, sender=SENDER, attachment_field="cert", exclude=["bo@example.org"])
    assert [r.status for r in report.results] == ["dry_run", "skipped", "dry_run", "dry_run"]
    assert report.issues == []
    rows.append(dict(rows[2], first_name="Cy again"))  # an excluded row still counts as a duplicate
    with pytest.raises(DataError, match="row 5: duplicate address 'cy@example.org'"):
        mail_merge(TPL, rows, sender=SENDER, attachment_field="cert", exclude=["cy@example.org"])


def test_errors_keep_their_data_row_numbers(people, tmp_path):
    rows = _with_certificates(people, tmp_path)
    rows[0]["cert"] = rows[2]["cert"] = str(tmp_path / "gone.txt")
    with pytest.raises(DataError) as caught:
        mail_merge(TPL, rows, sender=SENDER, attachment_field="cert", exclude=["ann@example.org"])
    assert [str(i) for i in caught.value.issues] == [f"error: row 3: attachment not found: {tmp_path / 'gone.txt'}"]


def test_a_row_skipped_at_validation_is_never_sent_later(people, fake_smtp, tmp_path, monkeypatch):
    import email_merge_tool.merge as merge_module

    log = tmp_path / "log.jsonl"
    assert mail_merge(TPL, people[:1], sender=SENDER, dry_run=False, transport=gmail(), log_path=log).sent == 1
    scans = []
    real_scan = merge_module._scan

    def scan(path):  # the log loses Ann's record between validation and the locked re-read
        scans.append(path)
        return real_scan(path) if len(scans) == 1 else merge_module._LogState()

    monkeypatch.setattr(merge_module, "_scan", scan)
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert len(scans) == 2
    assert [(r.to, r.status) for r in report.results][0] == ("ann@example.org", "skipped")  # no message was built
    assert [m["To"] for m in fake_smtp.instances[-1].sent] == ["bo@example.org", "cy@example.org", "di@example.org"]


def _wave_log(path):
    from email_merge_tool.sendlog import SendLog

    with SendLog(path) as log:
        log.write(to="ann@example.org", status="sent")
        log.write(to="bo@example.org", status="failed", smtp_code=554, enhanced_status="5.7.1")
        log.write(to="cy@example.org", status="uncertain")
    return path


def test_include_keeps_people_sent_in_the_earlier_wave(people, fake_smtp, tmp_path):
    invite = _wave_log(tmp_path / "invite.jsonl")
    report = mail_merge(TPL, people, sender=SENDER, include=invite)
    assert [(r.to, r.status, r.detail) for r in report.results] == [
        ("ann@example.org", "dry_run", ""),
        ("bo@example.org", "skipped", f"not in the earlier wave ({invite})"),
        ("cy@example.org", "dry_run", ""),
        ("di@example.org", "skipped", f"not in the earlier wave ({invite})"),
    ]
    log = tmp_path / "reminder.jsonl"
    reminder = mail_merge(
        TPL,
        people,
        sender=SENDER,
        include=[invite],
        exclude=["cy@example.org"],
        dry_run=False,
        transport=gmail(),
        log_path=log,
    )
    assert [m["To"] for m in fake_smtp.instances[0].sent] == ["ann@example.org"]
    assert reminder.skip_counts() == {f"not in the earlier wave ({invite})": 2, "excluded (exclude= list)": 1}
    run = next(read_log(log, all_records=True))
    assert run["options"]["include_sources"] == [str(invite)] and run["options"]["exclude_sources"] == ["exclude= list"]


def test_include_that_matches_nobody_is_an_error(people, tmp_path):
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"to": "zed@example.org", "status": "sent"}) + "\n", encoding="utf-8")
    with pytest.raises(
        DataError, match="none of its 1 address\\(es\\) is in the recipient data; check that it is the log"
    ):
        mail_merge(TPL, people, sender=SENDER, include=other)
    failed = tmp_path / "failed.jsonl"
    failed.write_text(json.dumps({"to": "ann@example.org", "status": "failed"}) + "\n", encoding="utf-8")
    with pytest.raises(DataError, match="it records nobody as sent, so nobody would get this message"):
        mail_merge(TPL, people, sender=SENDER, include=failed)


def test_exclude_field_names_the_column(people, tmp_path):
    responded = tmp_path / "responded.csv"
    responded.write_text("Address,when\nbo@example.org,May\n", encoding="utf-8")
    with pytest.raises(DataError) as caught:
        mail_merge(TPL, people, sender=SENDER, exclude=responded)
    assert "name the address column with exclude_field= (--exclude-field). Columns: Address, when" in str(caught.value)
    report = mail_merge(TPL, people, sender=SENDER, exclude=responded, exclude_field="Address")
    assert report.skip_counts() == {f"excluded ({responded})": 1}
    cased = tmp_path / "cased.csv"
    cased.write_text("Email,when\nbo@example.org,May\n", encoding="utf-8")
    report = mail_merge(TPL, people, sender=SENDER, exclude=cased)
    assert report.skip_counts() == {f"excluded ({cased})": 1}
    assert [i.message for i in report.issues] == [f"{cased}: addresses read from column 'Email'"]


def test_exclude_a_log_by_status(people, tmp_path):
    invite = _wave_log(tmp_path / "invite.jsonl")
    report = mail_merge(TPL, people, sender=SENDER, exclude=invite)
    assert [r.to for r in report.results if r.status == "skipped"] == ["ann@example.org", "cy@example.org"]
    report = mail_merge(TPL, people, sender=SENDER, exclude=invite, exclude_statuses={"failed"})
    assert [r.to for r in report.results if r.status == "skipped"] == ["bo@example.org"]
    for statuses, message in [
        ({"delivered"}, "exclude_statuses \\(--exclude-status\\): unknown status 'delivered'"),
        (set(), "names no status"),
    ]:
        with pytest.raises(ValueError, match=message):
            mail_merge(TPL, tmp_path / "missing.csv", sender=SENDER, exclude=invite, exclude_statuses=statuses)
    with pytest.raises(ValueError, match="applies to send logs in exclude="):
        mail_merge(TPL, people, sender=SENDER, exclude_statuses={"bounced"})
    with pytest.raises(ValueError, match="exclude_field \\(--exclude-field\\) names the address column"):
        mail_merge(TPL, people, sender=SENDER, exclude_field="Address")


def test_where_filters_rows_and_counts_them(people):
    report = mail_merge(TPL, people, sender=SENDER, where="dept=bio")
    assert [r.to for r in report.results] == ["ann@example.org", "bo@example.org"] and report.filtered == 2
    report = mail_merge(TPL, people, sender=SENDER, where=["dept!=bio"])
    assert [r.to for r in report.results] == ["cy@example.org", "di@example.org"]
    report = mail_merge(TPL, people, sender=SENDER, where=lambda row: row["id"] in ("1", "3"))
    assert [r.to for r in report.results] == ["ann@example.org", "cy@example.org"] and report.filtered == 2
    rows = [dict(p, first_name="" if p["id"] == "4" else p["first_name"]) for p in people]
    rows[0]["email"] = "not an address"  # left out, so only a warning
    report = mail_merge(TPL, rows, sender=SENDER, where="dept=chem")
    assert [str(i) for i in report.issues if i.where != "where"] == [
        "warning: row 1: invalid email address 'not an address' (no @ sign); not sent this run (left out by where)",
        "warning: row 4: empty value for {first_name}",
    ]


def test_where_ignores_case_and_spaces(people):
    rows = [dict(p, dept=" BIO ") if p["id"] == "2" else p for p in people]
    report = mail_merge(TPL, rows, sender=SENDER, where=" dept = Bio")
    assert [r.to for r in report.results] == ["ann@example.org", "bo@example.org"]
    rows = [{k: v for k, v in p.items() if k != "dept"} if p["id"] == "4" else p for p in people]
    report = mail_merge(TPL, rows, sender=SENDER, where="dept=")  # a missing cell is empty
    assert [r.to for r in report.results] == ["di@example.org"]


def test_where_unknown_column_suggests(people):
    with pytest.raises(DataError) as caught:
        mail_merge(TPL, people, sender=SENDER, where=["dept=bio", "frist_name=Ann"])
    assert [i.message for i in caught.value.issues] == [
        "frist_name=Ann: no column 'frist_name'; did you mean 'first_name'?"
    ]
    with pytest.raises(ValueError, match="where \\(--where\\) needs COLUMN=VALUE or COLUMN!=VALUE, got 'dept'"):
        mail_merge(TPL, "missing.csv", sender=SENDER, where="dept")  # checked before the data is read


def test_where_that_keeps_no_rows_is_an_error(people):
    with pytest.raises(DataError, match="dept=physics matches none of the 4 rows"):
        mail_merge(TPL, people, sender=SENDER, where="dept=physics")


def test_where_lists_the_values_it_compared(people):
    consent = ["withdrawn", "Withdrawn 2024", "", "express"]
    rows = [dict(p, consent=c) for p, c in zip(people, consent, strict=True)]
    report = mail_merge(TPL, rows, sender=SENDER, where="consent!=withdrawn")
    assert [r.to for r in report.results] == ["bo@example.org", "cy@example.org", "di@example.org"]
    assert [str(i) for i in report.issues] == [
        "warning: where: consent!=withdrawn: kept Withdrawn 2024 (1), (empty) (1), express (1); left out withdrawn (1)"
    ]


def test_where_does_not_hide_a_duplicate(people, fake_smtp, tmp_path):
    rows = [dict(p, consent="express") for p in people]
    rows[1]["consent"] = "withdrawn"
    rows.append(dict(rows[1], consent="express", id="7"))  # bo again, on row 5
    log = tmp_path / "log.jsonl"
    with pytest.raises(DataError) as caught:
        mail_merge(TPL, rows, sender=SENDER, where="consent=express", dry_run=False, transport=gmail(), log_path=log)
    assert [str(i) for i in caught.value.issues] == [
        "error: row 5: duplicate address 'bo@example.org' (first seen in row 2)"
    ]
    assert fake_smtp.instances == []
    report = mail_merge(TPL, rows, sender=SENDER, where="consent=express", allow_duplicates=True)
    assert [r.to for r in report.results] == ["ann@example.org", "cy@example.org", "di@example.org", "bo@example.org"]
    assert "bo@example.org is left out by where on row 2 but sent on row 5" in [i.message for i in report.issues]


def test_where_keeps_data_row_numbers_in_experiment_errors(people):
    tpls = {"a": TPL, "b": TPL}
    rows = [dict(p, arm="a") for p in people]
    rows[2]["arm"] = "c"
    with pytest.raises(DataError) as caught:
        mail_merge(tpls, rows, sender=SENDER, variant_field="arm", where="dept=chem")
    assert [str(i) for i in caught.value.issues] == ["error: row 3: arm='c' is not one of ['a', 'b']"]


def test_where_keeps_each_rows_id(people):
    rows = [dict(p, pid=f"p{p['id']}") for p in people]
    report = mail_merge({"a": TPL, "b": TPL}, rows, sender=SENDER, seed=1, id_field="pid", where="dept=chem")
    assert [(r.to, r.id) for r in report.results] == [("cy@example.org", "p3"), ("di@example.org", "p4")]


def test_semicolon_separated_cc_is_accepted(people, fake_smtp, tmp_path):
    tpl = Template(subject="Hi", text="Hi {first_name}\n", headers={"Cc": "{advisors}"})
    rows = [dict(people[0], advisors="lee@example.org; Dean <dean@example.org>;")]
    report = mail_merge(tpl, rows, sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "log.jsonl")
    assert report.sent == 1
    sent = fake_smtp.instances[0]
    assert sent.sent[0]["Cc"] == "lee@example.org, Dean <dean@example.org>"
    assert sent.envelopes[0][1] == ["ann@example.org", "lee@example.org", "dean@example.org"]
    constant = Template(subject="Hi", text="Hi\n", headers={"Bcc": "audit@example.org; archive@example.org"})
    assert (
        mail_merge(constant, people[:1], sender=SENDER).messages[0]["Bcc"] == "audit@example.org, archive@example.org"
    )


def test_bad_cc_names_the_bad_part(people):
    tpl = Template(subject="Hi", text="Hi\n", headers={"Cc": "{advisors}"})
    rows = [dict(p, advisors="lee@example.org") for p in people]
    rows[1]["advisors"] = "lee@example.org; dean"
    rows[2]["advisors"] = "Advisors: lee@example.org;"
    with pytest.raises(DataError) as caught:
        mail_merge(tpl, rows, sender=SENDER)
    assert [str(i) for i in caught.value.issues] == [
        "error: row 2: invalid address in Cc: 'lee@example.org; dean': 'dean' is not a valid address (no @ sign); "
        "separate addresses with commas",
        "error: row 3: invalid address in Cc: 'Advisors: lee@example.org;': group syntax ('Team: a@example.org;') is "
        "not supported; list the addresses separated by commas",
    ]


def test_strict_exclude_makes_an_excluded_cc_an_error(people, fake_smtp, tmp_path):
    tpl = Template(subject="Hi", text="Hi\n", headers={"Cc": "{advisor}"})
    rows = [dict(p, advisor="lee@example.org") for p in people]
    rows[2]["advisor"] = "optout@example.org"
    options = dict(sender=SENDER, dry_run=False, transport=gmail(), log_path=tmp_path / "log.jsonl")
    with pytest.raises(DataError) as caught:
        mail_merge(tpl, rows, exclude=["optout@example.org"], strict_exclude=True, **options)
    assert [str(i) for i in caught.value.issues] == [
        "error: row 3: Cc holds optout@example.org, which is excluded (exclude= list); remove it from the data, "
        "or drop strict_exclude (--strict-exclude)"
    ]
    assert fake_smtp.instances == []


def test_an_exclusion_matched_only_in_cc_does_not_warn_it_matches_nobody(people):
    tpl = Template(subject="Hi", text="Hi\n", headers={"Bcc": "audit@example.org"})
    report = mail_merge(tpl, people[:1], sender=SENDER, exclude=[["audit@example.org"], ["zed@example.org"]])
    assert [i.message for i in report.issues] == [
        "Bcc: left out audit@example.org, which is excluded (list 1)",
        "list 2: none of its 1 address(es) is in the recipient data",
    ]
    assert "Bcc" not in report.messages[0]


def test_the_envelope_is_checked_against_the_exclusion_lists(people, monkeypatch):
    import email_merge_tool.merge as merge_module

    monkeypatch.setattr(merge_module, "_without_excluded", lambda name, value, skip, strict: (value, []))
    tpl = Template(subject="Hi", text="Hi\n", headers={"Cc": "optout@example.org"})
    with pytest.raises(DataError) as caught:
        mail_merge(tpl, people[:1], sender=SENDER, exclude=["optout@example.org"])
    assert [str(i) for i in caught.value.issues] == [
        "error: row 1: the message would reach optout@example.org, which is excluded (exclude= list)"
    ]
