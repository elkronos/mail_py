"""Reading a send log strictly but without losing a sent message, and repairing it under the lock."""

import json

import pytest

from email_merge_tool import (
    DataError,
    FatalSendError,
    SMTPConfig,
    SMTPTransport,
    Template,
    mail_merge,
    read_log,
    sent_addresses,
)
from email_merge_tool.sendlog import RECOVERED, SendLog, _scan
from email_merge_tool.templates import template_sha256

TPL = Template(subject="Hello {first_name}", text="Dear {first_name},\nWelcome.\n")
SENDER = "Study Team <team@example.org>"


def gmail():
    return SMTPTransport(SMTPConfig.from_service("gmail", "team@example.org", "app-pass"))


def line(**record):
    return (json.dumps(record) + "\n").encode()


def sent_to(fake_smtp):
    return [m["To"] for c in fake_smtp.instances for m in c.sent]


def test_a_byte_order_mark_does_not_hide_the_first_record(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(
        b"\xef\xbb\xbf" + line(to="ann@example.org", status="sent") + line(to="bo@example.org", status="sent")
    )
    assert sent_addresses(log) == {"ann@example.org", "bo@example.org"}


def test_a_damaged_line_mid_file_that_names_nobody_stops_with_its_number(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(to="ann@example.org", status="sent") + b'{"st\xff\xfe": 1\n' + line(to="bo@example.org"))
    with pytest.raises(DataError, match=r"line 2 is damaged \(not UTF-8\)"):
        sent_addresses(log)


def test_lines_that_are_not_objects_are_counted(people, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(to="ann@example.org", status="sent") + b"[1, 2]\n\n")
    assert _scan(log).ignored == 1
    report = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "dry_run", "dry_run", "dry_run"]
    assert f"1 line(s) of {log} are not records and were ignored" in [i.message for i in report.issues]


def test_a_record_glued_to_a_torn_line_is_read(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(b'{"to": "ann@example.org", "status": "se' + line(to="bo@example.org", status="sent"))
    assert [(r["to"], r["status"]) for r in read_log(log)] == [
        ("ann@example.org", "uncertain"),
        ("bo@example.org", "sent"),
    ]
    assert sent_addresses(log) == {"ann@example.org", "bo@example.org"}


def test_a_torn_tail_is_repaired_by_lock_only(tmp_path):
    log = tmp_path / "log.jsonl"
    whole = line(timestamp="2026-11-20T10:00:00+00:00", run_id="ab12", to="ann@example.org", status="sent")
    log.write_bytes(whole + b'{"timestamp": "2026-1')
    with SendLog(log):
        pass
    assert log.read_bytes() == whole + b'{"timestamp": "2026-1'  # opening the log changes nothing
    assert [r["to"] for r in read_log(log)] == ["ann@example.org"]
    with SendLog(log) as repaired:
        repaired.lock()
    assert log.read_bytes() == whole
    assert all(json.loads(raw) for raw in log.read_bytes().splitlines())


def test_a_whole_last_record_without_its_newline_is_kept(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(to="ann@example.org", status="sent") + line(to="bo@example.org", status="sent")[:-1])
    with SendLog(log) as repaired:
        repaired.lock()
        repaired.write(to="cy@example.org", status="sent")
    assert [r["to"] for r in read_log(log)] == ["ann@example.org", "bo@example.org", "cy@example.org"]


def test_the_lock_is_held_for_the_whole_run(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    refused = []

    def try_to_share(result):
        with SendLog(log) as other, pytest.raises(DataError, match="in use by another run") as info:
            other.lock()
        refused.append(str(info.value))

    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, progress=try_to_share)
    assert len(refused) == 4
    with SendLog(log) as after:
        after.lock()  # free once the run returned


def test_the_lock_names_the_run_that_holds_it(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(timestamp="2026-11-20T10:00:00+00:00", type="run", run_id="ab12", pid=4242))
    with SendLog(log) as holder:
        holder.lock()
        with SendLog(log) as other, pytest.raises(DataError, match=r"started 2026-11-20T10:00:00\+00:00, process 4242"):
            other.lock()


def test_a_torn_outcome_from_an_old_version_is_kept_as_uncertain(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    torn = b'{"timestamp": "2026-11-20T10:00:00+00:00", "to": "ann@example.org", "status": "se'
    log.write_bytes(line(to="bo@example.org", status="sent") + torn)

    preview = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)
    assert [r.status for r in preview.results] == ["skipped", "skipped", "dry_run", "dry_run"]
    assert f"{log} line 2 is damaged; it names ann@example.org, which is counted as uncertain" in [
        i.message for i in preview.issues
    ]

    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "skipped", "sent", "sent"]
    assert "ann@example.org" not in sent_to(fake_smtp)
    records = list(read_log(log))
    assert (records[1]["to"], records[1]["status"], records[1]["detail"]) == ("ann@example.org", "uncertain", RECOVERED)
    assert all(json.loads(raw) for raw in log.read_bytes().splitlines())


def test_a_torn_sending_record_is_dropped(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    done = line(timestamp="2026-11-20T10:00:00+00:00", run_id="ab12", to="ann@example.org", status="sent")
    torn = (
        b'{"timestamp": "2026-11-20T10:00:01+00:00", "type": "sending", "run_id": "ab12", "to": "bo@example.org", "var'
    )
    log.write_bytes(done + torn)
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "sent", "sent", "sent"]
    assert sent_to(fake_smtp) == ["bo@example.org", "cy@example.org", "di@example.org"]


def test_a_damaged_line_mid_file_that_names_someone_is_uncertain(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(
        line(to="ann@example.org", status="sent")
        + b'{"to": "cy@example.org", "status": "sent", "detail": "\xff"}\n'
        + line(to="bo@example.org", status="failed")
    )
    report = mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, resume=True)
    assert [r.status for r in report.results] == ["skipped", "sent", "skipped", "sent"]
    assert f"{log} line 2 is damaged; it names cy@example.org, which is counted as uncertain" in [
        i.message for i in report.issues
    ]


def test_a_torn_tail_naming_nobody_in_an_old_log_is_left_alone(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(to="ann@example.org", status="sent") + b'{"timestamp": "2026-11-2')
    before = log.read_bytes()
    with SendLog(log) as damaged, pytest.raises(DataError, match="line 2 is damaged"):
        damaged.lock()
    assert log.read_bytes() == before
    with pytest.raises(DataError, match="line 2 is damaged"):
        mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)  # the preview stops too


def test_records_name_the_run_and_every_recipient(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    tpl = Template(subject="Hi", text="t", headers={"Cc": "Lee <lee@example.org>", "Bcc": "archive@example.org"})
    mail_merge(tpl, people[:2], sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    records = list(read_log(log, all_records=True))
    assert [r.get("type", "message") for r in records] == ["run", "sending", "message", "sending", "message", "run_end"]
    run, sending, message = records[:3]
    run_id = run["run_id"]
    assert {r["run_id"] for r in records} == {run_id} and len(run_id) == 16
    assert "to" not in run and "status" not in run
    assert run["templates"] == {"default": template_sha256(tpl)}
    assert run["data"] == {"source": "list", "rows": 2, "sha256": run["data"]["sha256"]}
    assert run["transport"] == {"type": "SMTPTransport", "host": "smtp.gmail.com", "port": 465}
    assert run["options"]["resume"] is False and run["planned"] == 2 and run["exclude"] is None
    assert (sending["to"], sending["cc"], sending["bcc"]) == (
        "ann@example.org",
        ["lee@example.org"],
        ["archive@example.org"],
    )
    assert message["accepted"] == ["ann@example.org", "archive@example.org", "lee@example.org"]
    assert records[-1]["counts"] == {"sent": 2} and records[-1]["stopped"] is None
    assert [r["to"] for r in read_log(log)] == ["ann@example.org", "bo@example.org"]  # message records only


def test_the_run_end_says_what_stopped_the_run(people, fake_smtp, tmp_path):
    import smtplib

    log = tmp_path / "log.jsonl"
    fake_smtp.failures = [None, smtplib.SMTPSenderRefused(550, b"5.4.5 Daily user sending limit exceeded", "t")]
    with pytest.raises(FatalSendError):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    end = list(read_log(log, all_records=True))[-1]
    assert end["type"] == "run_end" and end["counts"] == {"sent": 1, "failed": 1}
    assert "5.4.5" in end["stopped"]


def test_a_changed_template_is_named_on_resume(people, fake_smtp, tmp_path):
    log = tmp_path / "log.jsonl"
    mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log, limit=2)
    same = mail_merge(TPL, people, sender=SENDER, log_path=log, resume=True)
    assert not [i for i in same.issues if "differs" in i.message]
    edited = Template(subject="Hello again {first_name}", text=TPL.text)
    report = mail_merge(edited, people, sender=SENDER, log_path=log, resume=True)
    assert [i.message for i in report.issues if "differs" in i.message] == [
        f"template 'default' differs from the one the last run with {log} used; people the log records were "
        "sent the earlier version"
    ]


def test_the_template_fingerprint_leaves_out_the_name():
    renamed = Template(subject=TPL.subject, text=TPL.text, name="other")
    assert template_sha256(renamed) == template_sha256(TPL)
    assert template_sha256(Template(subject="Hello", text=TPL.text)) != template_sha256(TPL)


def test_a_torn_line_is_kept_when_its_replacement_cannot_be_written(tmp_path, monkeypatch):
    log = tmp_path / "log.jsonl"
    content = line(to="ann@example.org", status="sent") + b'{"to": "bo@example.org", "sta'
    log.write_bytes(content)

    def full(self, **fields):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(SendLog, "write", full)
    with SendLog(log) as opened, pytest.raises(OSError, match="No space"):
        opened.lock()
    assert log.read_bytes() == content


def test_a_last_line_of_spaces_is_accepted(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_bytes(line(to="ann@example.org", status="sent") + b"  ")
    with SendLog(log) as opened:
        opened.lock()
        opened.write(to="bo@example.org", status="sent")
    assert sent_addresses(log) == {"ann@example.org", "bo@example.org"}
