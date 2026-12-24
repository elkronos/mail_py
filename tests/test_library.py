"""Preflight, cancellation, notebooks, shared attachments and the public names."""

import re
import threading
import time
from pathlib import Path

import pytest

import email_merge_tool
from email_merge_tool import (
    PermanentSendError,
    RunStoppedError,
    SMTPConfig,
    SMTPTransport,
    build_message,
    mail_merge,
    parse_template,
    preflight,
    wire_bytes,
)
from email_merge_tool.templates import RenderedMessage

ROOT = Path(__file__).parent.parent
TPL = parse_template("Subject: Hi {name}\n\nHello {name}\n", name="invite")
PEOPLE = [{"email": f"p{i}@example.org", "name": f"N{i}"} for i in range(4)]


class Accepts:
    def __init__(self):
        self.sent = []

    def open(self):
        pass

    def close(self):
        pass

    def send(self, message):
        self.sent.append(message)
        return {}


def test_preflight_returns_problems_instead_of_raising():
    good = preflight(TPL, PEOPLE, sender="me@example.org")
    assert good.ok and len(good.report.messages) == 4 and good.errors == []
    rows = [{"email": "not-an-address", "name": "A"}, {"email": "b@example.org", "name": ""}]
    bad = preflight(TPL, rows, sender="me@example.org")
    assert not bad.ok and bad.report is None
    assert "row 1" in str(bad.errors[0]) and any("empty value" in i.message for i in bad.warnings)
    assert preflight("missing.txt", PEOPLE, sender="me@example.org").errors
    with pytest.raises(TypeError, match="never sends"):
        preflight(TPL, PEOPLE, sender="me@example.org", dry_run=False)


def test_an_event_ends_the_wait_between_messages():
    stop, transport = threading.Event(), Accepts()
    threading.Timer(0.2, stop.set).start()
    began = time.monotonic()
    with pytest.raises(RunStoppedError) as caught:
        mail_merge(
            TPL, PEOPLE, sender="me@example.org", dry_run=False, transport=transport, min_interval=30, should_stop=stop
        )
    assert time.monotonic() - began < 10
    assert len(transport.sent) == 1 and caught.value.report.sent == 1


def test_a_stop_ends_the_wait_between_retries(fake_smtp):
    import smtplib

    stop = threading.Event()
    transport = SMTPTransport(SMTPConfig("h", 25, "none"), backoff=30)
    transport.open()
    transport.should_stop = stop
    message = build_message(
        RenderedMessage(to="a@example.org", subject="s", text="t", html=None, headers={}), sender="me@example.org"
    )
    fake_smtp.failures = [smtplib.SMTPDataError(451, b"4.3.0 try later")]
    threading.Timer(0.2, stop.set).start()
    began = time.monotonic()
    with pytest.raises(PermanentSendError, match="stopped on request"):
        transport.send(message)
    assert time.monotonic() - began < 10


@pytest.mark.parametrize("interval", [-1, float("nan"), float("inf")])
def test_min_interval_is_checked(interval):
    with pytest.raises(ValueError, match="min_interval"):
        mail_merge(TPL, PEOPLE, sender="me@example.org", min_interval=interval)


def test_shared_attachments_are_read_once_and_leave_the_bytes_alone(tmp_path, monkeypatch):
    names = ["a.pdf", "ünïcode name.txt"]
    for name in names:
        (tmp_path / name).write_bytes(b"data " * 1000)
    reads = []
    read_bytes = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self.name) or read_bytes(self))
    files = [tmp_path / name for name in names]
    report = mail_merge(TPL, PEOPLE, sender="me@example.org", attachments=files)
    assert sorted(reads) == sorted(names)
    first, last = report.messages[0], report.messages[-1]
    assert [p.get_filename() for p in last.iter_attachments()] == names

    def normalized(message):
        text = wire_bytes(message).decode("ascii")
        return re.sub(r"(?m)^(Date|Message-ID): .*\r$|N\d|p\d@|=====+\d+==", "", text)

    assert normalized(first) == normalized(last)
    first_part = next(first.iter_attachments())
    first_part["X-Mine"] = "1"
    assert all("X-Mine" not in part for part in last.iter_attachments())


def test_notebook_table_is_escaped():
    report = mail_merge(TPL, [{"email": "a@example.org", "name": "x"}], sender="me@example.org")
    report.results[0].detail = "<script>"
    page = report._repr_html_()
    assert "&lt;script&gt;" in page and "<script>" not in page and "a@example.org" in page


def test_every_public_name_is_in_the_api_page():
    page = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    listed = set(re.findall(r"^::: email_merge_tool\.(\w+)$", page, re.M))
    # Constants and type names are described in the text of the page.
    missing = [n for n in email_merge_tool.__all__ if n not in listed and f"`{n}`" not in page and n != "__version__"]
    assert not missing
    assert all(hasattr(email_merge_tool, name) for name in listed | set(email_merge_tool.__all__))
