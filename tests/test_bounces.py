"""Collecting bounce messages (RFC 3464) into an exclusion list."""

import mailbox

import pytest

from email_merge_tool import DataError, load_address_list, read_bounces
from email_merge_tool.cli import main


def dsn(address, status="5.1.1", reply="550 5.1.1 No such user", action="failed", original=""):
    return (
        "From: MAILER-DAEMON@mx.example.org\nTo: lab@example.org\nSubject: Undelivered\nMIME-Version: 1.0\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\n\n'
        "--b\nContent-Type: text/plain\n\nIt did not arrive.\n"
        "--b\nContent-Type: message/delivery-status\n\nReporting-MTA: dns; mx.example.org\n\n"
        f"{original}Final-Recipient: rfc822; {address}\nAction: {action}\nStatus: {status}\n"
        f"Diagnostic-Code: smtp; {reply}\n\n"
        "--b\nContent-Type: message/rfc822\n\nMessage-ID: <1@example.org>\nSubject: Hi\n\nHello\n--b--\n"
    ).encode()


@pytest.mark.parametrize(
    ("status", "reply", "action", "permanent"),
    [
        ("5.1.1", "550 5.1.1 No such user", "failed", True),
        ("5.0.0", "550 User unknown", "failed", True),
        ("5.1.1", "", "failed", True),
        ("5.2.2", "552 5.2.2 Mailbox full", "failed", False),
        ("5.7.1", "550 5.7.1 Rejected as spam", "failed", False),
        ("4.4.1", "timed out", "delayed", False),
        ("2.0.0", "250 OK", "delivered", False),
    ],
)
def test_only_dead_mailboxes_are_permanent(tmp_path, status, reply, action, permanent):
    (tmp_path / "b.eml").write_bytes(dsn("Ann@Example.org", status, reply, action))
    (bounce,) = read_bounces(tmp_path / "b.eml")
    assert (bounce.address, bounce.permanent, bounce.action) == ("ann@example.org", permanent, action)
    assert bounce.message_id == "<1@example.org>"


def test_the_original_recipient_is_the_address_mailed(tmp_path):
    (tmp_path / "b.eml").write_bytes(
        dsn("forwarded@example.net", original="Original-Recipient: rfc822;ann@example.org\n")
    )
    assert [b.address for b in read_bounces(tmp_path)] == ["ann@example.org"]


def test_mbox_and_other_mail(tmp_path):
    box = mailbox.mbox(tmp_path / "box")
    for raw in (dsn("ann@example.org"), b"Subject: Re: Hi\n\nThanks!\n", dsn("bo@example.org")):
        box.add(raw)
    box.close()
    assert [b.address for b in read_bounces(tmp_path / "box")] == ["ann@example.org", "bo@example.org"]
    with pytest.raises(DataError, match="not found"):
        read_bounces(tmp_path / "none")


def test_bounces_command_adds_new_addresses_that_were_mailed(tmp_path, capsys):
    (tmp_path / "1.eml").write_bytes(dsn("ann@example.org"))
    (tmp_path / "2.eml").write_bytes(dsn("stranger@example.org"))
    (tmp_path / "log.jsonl").write_text('{"to": "ann@example.org", "status": "sent"}\n')
    out = tmp_path / "bounced.txt"
    out.write_text("# by hand\nold@example.org")
    args = ["bounces", str(tmp_path), "--log", str(tmp_path / "log.jsonl"), "-o", str(out)]
    assert main(args) == 0
    assert "1 not in the log left out; 1 added" in capsys.readouterr().err
    assert out.read_text().startswith("# by hand\nold@example.org\nann@example.org  # 550 5.1.1")
    assert load_address_list(out) == {"ann@example.org", "old@example.org"}
    before = out.read_text()
    assert main(args) == 0
    assert out.read_text() == before
    assert main(["bounces", str(tmp_path / "none")]) == 2
