"""Reading a send log strictly but without losing a sent message, and repairing it under the lock."""

import json

import pytest

from email_merge_tool import DataError, SMTPConfig, SMTPTransport, Template, mail_merge, read_log, sent_addresses
from email_merge_tool.sendlog import RECOVERED, SendLog, _scan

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
