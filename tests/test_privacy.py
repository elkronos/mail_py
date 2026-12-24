"""Pseudonyms and erasure for logs and assignment tables."""

import json
import os
import stat

import pytest

from email_merge_tool import (
    DataError,
    SMTPConfig,
    SMTPTransport,
    erase_person,
    log_table,
    mail_merge,
    parse_template,
    pseudonym,
    pseudonymize_file,
    read_assignments,
    read_log,
    sent_addresses,
)
from email_merge_tool.cli import main
from email_merge_tool.sendlog import SendLog

KEY = b"k" * 32
PEOPLE = [{"email": f"{name}@Example.org", "id": f"P{i}"} for i, name in enumerate(["ann", "bo", "cy", "di"])]


@pytest.fixture
def run(tmp_path, fake_smtp, monkeypatch):
    """A finished two-arm run with a log and a table; Bo is a Cc of everyone."""
    monkeypatch.chdir(tmp_path)
    templates = [parse_template(f"Subject: {n}\nCc: bo@example.org\n\nHi\n", name=n) for n in "ab"]
    transport = SMTPTransport(SMTPConfig("h", 25, "none"))
    mail_merge(
        templates,
        PEOPLE,
        sender="lab@example.org",
        seed=1,
        assignments_path="table.csv",
        log_path="log.jsonl",
        dry_run=False,
        transport=transport,
    )
    with open("log.jsonl", "a") as handle:
        detail = "550 5.1.1 <cy@example.org>: unknown; ask 'bo@example.org'."
        handle.write(json.dumps({"to": "cy@example.org", "status": "bounced", "detail": detail}) + "\n")
    return tmp_path


def test_pseudonyms_are_keyed_and_stable():
    assert pseudonym("Ann@Example.org", KEY) == pseudonym(" ann@example.org", KEY)
    assert pseudonym("ann@example.org", KEY) != pseudonym("ann@example.org", b"x" * 32)
    with pytest.raises(ValueError, match="at least 16 bytes"):
        pseudonym("ann@example.org", b"short")


def test_a_pseudonymized_log_and_table_can_be_joined_and_name_nobody(run):
    pseudonymize_file("log.jsonl", "shared.jsonl", KEY)
    pseudonymize_file("table.csv", "shared.csv", KEY)
    original = [r["row_key"] for r in read_log("log.jsonl") if r.get("row_key")]
    header = next(iter(read_log("log.jsonl", all_records=True)))
    for name in ("shared.jsonl", "shared.csv"):
        text = (run / name).read_text(encoding="utf-8").lower()
        assert "example.org" not in text
        assert not any(key in text for key in original) and header["data"]["sha256"] not in text
    addresses = {row["address"] for row in read_assignments("shared.csv")}
    assert addresses == {pseudonym(p["email"], KEY) for p in PEOPLE} == sent_addresses("shared.jsonl")
    assert len(log_table("shared.jsonl")) == 4
    with pytest.raises(FileExistsError):
        pseudonymize_file("log.jsonl", "shared.jsonl", KEY)
    with open("log.jsonl", "a") as handle:
        handle.write('{"to": "ann@exa\n')
    with pytest.raises(DataError, match="damaged"):
        pseudonymize_file("log.jsonl", "other.jsonl", KEY)
    assert not (run / "other.jsonl").exists()


def test_erasing_a_person(run):
    before = len(list(read_log("log.jsonl")))
    assert erase_person("log.jsonl", "BO@example.org") > 0
    text = (run / "log.jsonl").read_text(encoding="utf-8")
    assert "bo@example.org" not in text.lower() and "erased@erased.invalid" in text
    assert len(list(read_log("log.jsonl"))) == before - 1
    assert sent_addresses("log.jsonl") == {"ann@example.org", "cy@example.org", "di@example.org"}
    if os.name == "posix":
        assert stat.S_IMODE((run / "log.jsonl").stat().st_mode) == 0o600
    assert erase_person("table.csv", "bo@example.org") == 1
    assert {r["address"].lower() for r in read_assignments("table.csv")} == sent_addresses("log.jsonl")
    unchanged = (run / "table.csv").read_bytes()
    assert erase_person("table.csv", "nobody@example.org") == 0
    assert (run / "table.csv").read_bytes() == unchanged


def test_erasing_drops_a_damaged_line_that_names_the_person(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text('{"to": "ann@example.org", "status": "sent"}\n{"to": "bo@example.org", "sta\n')
    assert erase_person(log, "bo@example.org") == 1
    assert sent_addresses(log) == {"ann@example.org"}


def test_a_log_in_use_is_not_rewritten(run):
    with SendLog("log.jsonl") as log:
        log.lock()
        with pytest.raises(DataError):
            erase_person("log.jsonl", "ann@example.org")
    assert "ann@example.org" in sent_addresses("log.jsonl")


def test_privacy_commands(run, capsys, monkeypatch):
    assert main(["pseudonymize", "log.jsonl", "-o", "a.jsonl", "--key-file", "key"]) == 0
    assert main(["pseudonymize", "table.csv", "-o", "a.csv", "--key-file", "key"]) == 0  # the same key again
    assert {r["address"] for r in read_assignments("a.csv")} == sent_addresses("a.jsonl")
    assert main(["pseudonymize", "log.jsonl", "-o", "a.jsonl", "--key-file", "key"]) == 2
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert main(["erase", "ann@example.org", "log.jsonl"]) == 1
    assert main(["erase", "ann@example.org", "log.jsonl", "missing.csv", "--yes"]) == 2
    assert "ann@example.org" in sent_addresses("log.jsonl")  # every file is looked for before any is changed
    assert main(["erase", "ann@example.org", "log.jsonl", "table.csv", "--yes"]) == 0
    assert "ann@example.org" not in sent_addresses("log.jsonl")


def write_log(path, *records):
    path.write_text("".join(r if isinstance(r, str) else json.dumps(r) + "\n" for r in records))
    return path


def test_erasing_keeps_what_damaged_lines_say_about_others(tmp_path):
    damaged = '{"timestamp": "2026-01-07T07:07:07+00:00", "to": "joann@example.org", "status": "sen\n'
    for who in ("ann@example.org", "7"):
        mine = {"to": "ann@example.org", "id": "7", "status": "sent", "message_id": "1"}
        log = write_log(tmp_path / "log.jsonl", mine, damaged)
        assert erase_person(log, who) == 1
        assert sent_addresses(log) == {"joann@example.org"}


def test_erasing_refuses_a_file_that_is_no_log(tmp_path):
    listed = "ann@example.org\njoann@example.org\nbob@example.org"
    (tmp_path / "optouts.txt").write_text(listed)
    with pytest.raises(DataError):
        erase_person(tmp_path / "optouts.txt", "ann@example.org")
    assert (tmp_path / "optouts.txt").read_text() == listed


def test_erasing_by_id_takes_the_sending_records_and_mentions(tmp_path):
    log = write_log(
        tmp_path / "log.jsonl",
        {"type": "sending", "to": "ann@example.org", "message_id": "1"},
        {"to": "ann@example.org", "id": "P1", "status": "sent", "message_id": "1"},
        {"type": "sending", "to": "home@example.org", "message_id": "2"},
        {"to": "home@example.org", "id": "P1", "status": "sent", "message_id": "2"},
        {"to": "home@example.org", "id": "P2", "status": "sent", "message_id": "3"},
        {"to": "bo@example.org", "id": "P3", "status": "failed", "message_id": "4", "detail": "rcpt=ann@example.org"},
    )
    erase_person(log, "P1")
    assert "ann@" not in log.read_text()
    assert [(r["to"], r["id"]) for r in read_log(log)] == [("home@example.org", "P2"), ("bo@example.org", "P3")]


def test_addresses_inside_replies(tmp_path):
    detail = "rcpt=ann@x.org to=<Ann@x.org> bounces+ann=x.org@lab.org e=%3Cann%40x.org%3E joann@x.org ann@x.org.uk"
    log = write_log(
        tmp_path / "log.jsonl", {"to": "bo@y.org", "status": "failed", "cc": ["ann@x.org"], "detail": detail}
    )
    pseudonymize_file(log, tmp_path / "copy.jsonl", KEY)
    copy = (tmp_path / "copy.jsonl").read_text()
    assert not any(part in copy for part in ("ann", "x.org", "y.org", "jo", "\\u0000"))
    assert copy.count(pseudonym("ann@x.org", KEY)) == 3 and pseudonym("joann@x.org", KEY) in copy
    erase_person(log, "ann@x.org")
    text = log.read_text()
    assert "joann@x.org ann@x.org.uk" in text and text.count("ann") == 2


@pytest.mark.skipif(os.name != "posix", reason="an open file cannot be replaced on Windows")
def test_a_run_does_not_write_to_a_log_that_was_replaced(run):
    with SendLog("log.jsonl") as log:
        assert erase_person("log.jsonl", "ann@example.org")
        with pytest.raises(DataError, match="was replaced"):
            log.lock()


def test_a_run_does_not_bring_an_erased_person_back(tmp_path):
    table = tmp_path / "table.csv"

    class Erases:
        def open(self):
            pass

        def close(self):
            pass

        def send(self, message):
            if table.exists() and "ann" in table.read_text():
                erase_person(table, "ann@example.org")

    templates = [parse_template(f"Subject: {n}\n\nHi\n", name=n) for n in "ab"]
    options = dict(sender="lab@example.org", seed=1, assignments_path=table, dry_run=False, transport=Erases())
    mail_merge(templates, PEOPLE, log_path=tmp_path / "log.jsonl", **options)
    rows = read_assignments(table)
    assert {r["address"] for r in rows} == {"bo@example.org", "cy@example.org", "di@example.org"}
    assert {r["status"] for r in rows} == {"sent"}
