"""The command line's server, password, test-send, settings and report options."""

import csv
import io
import json
import os
import subprocess
import sys

import pytest

import email_merge_tool.cli as cli
from email_merge_tool import DataError, SMTPTransport, log_table, mail_merge, send_test
from email_merge_tool._console import printable, say
from email_merge_tool.cli import main

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions and shell")


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EMAIL_MERGE_PASSWORD", raising=False)
    (tmp_path / "invite.txt").write_text("Subject: Hi {first_name}\nCc: boss@example.org\n\nHello {first_name}\n")
    (tmp_path / "people.csv").write_text("email,first_name\nann@example.org,Ann\nbo@example.org,Bo\n")
    return tmp_path


BASE = ["-t", "invite.txt", "-d", "people.csv", "--from", "Me <me@example.org>"]
SEND = [*BASE, "--host", "localhost", "--send", "--yes", "--log", "log.jsonl"]


def fails(argv, capsys):
    """The message of a usage or settings error: exit code 2, however it is raised."""
    try:
        code = main(argv)
    except SystemExit as exc:
        code = exc.code
    assert code == 2
    return capsys.readouterr().err


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        (["--rate", "-1"], "--rate"),
        (["--rate", "nan"], "--rate"),
        (["--port", "0"], "1 to 65535"),
        (["--limit", "x"], "whole number"),
        (["--timeout", "0"], "above 0"),
        (["--service", "gmail"], "--service or --host, not both"),
        (["--password-file", "p", "--password-command", "c"], "give one of"),
        (["--no-auth", "--username", "me"], "together with --no-auth"),
        (["--security", "none", "--password-file", "p"], "never sends a password"),
        (["--dkim-key", "k.pem"], "used together"),
        (["--test-to", "me@example.org"], "sends only a test"),
        (["-q", "-v"], "cannot be used together"),
        (["--log", "people.csv"], "--log and --data name the same file"),
        (["--assignments", "invite.txt", "--seed", "1"], "--assignments and --template name the same file"),
        ([], "no terminal to ask for it"),
    ],
)
def test_contradictions_are_refused_before_any_work(files, fake_smtp, capsys, options, problem):
    before = (files / "people.csv").read_text()
    assert problem in fails([*SEND, *options], capsys)
    assert fake_smtp.instances == [] and (files / "people.csv").read_text() == before


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["--host", "h"], ("h", 587, "starttls", "me@example.org")),
        (["--host", "h", "--port", "465"], ("h", 465, "ssl", "me@example.org")),
        (["--host", "h", "--security", "none"], ("h", 25, "none", None)),
        (["--host", "h", "--no-auth"], ("h", 587, "starttls", None)),
        (["--service", "gmail", "--port", "587", "--security", "starttls"], ("smtp.gmail.com", 587, "starttls", "me@")),
        (["--service", "gmail", "--security", "starttls"], ("smtp.gmail.com", 587, "starttls", "me@")),
        (["--service", "sendgrid"], ("smtp.sendgrid.net", 587, "starttls", "apikey")),
        (
            ["--service", "ses:eu-west-1", "--username", "K"],
            ("email-smtp.eu-west-1.amazonaws.com", 587, "starttls", "K"),
        ),
    ],
)
def test_server_settings(options, expected):
    server = cli._server(cli.build_parser().parse_args([*BASE, *options]), [])
    login = "me@example.org" if expected[3] == "me@" else expected[3]
    assert (server.host, server.port, server.security, server.login) == (*expected[:3], login)


def test_a_sending_service_needs_its_own_user_name(files, capsys):
    argv = [*BASE, "--service", "brevo", "--send", "--log", "log.jsonl"]
    assert "needs --username" in fails(argv, capsys)


def test_the_login_comes_from_the_template_from(files, fake_smtp, monkeypatch):
    monkeypatch.setenv("EMAIL_MERGE_PASSWORD", "pw")
    (files / "invite.txt").write_text("Subject: Hi\nFrom: Lab <lab@example.org>\n\nHello\n")
    argv = ["-t", "invite.txt", "-d", "people.csv", "--host", "h", "--send", "--yes", "--no-log", "--rate", "0"]
    assert main(argv) == 0
    assert fake_smtp.instances[0].logged_in == ("lab@example.org", "pw")


def test_password_sources(files, fake_smtp, capsys):
    (files / "pw.txt").write_text("from file\nsecond line\n")
    (files / "pw.txt").chmod(0o644)
    assert main([*SEND, "--rate", "0", "--password-file", "pw.txt"]) == 0
    assert fake_smtp.instances[-1].logged_in[1] == "from file"
    if os.name == "posix":
        assert "chmod 600 pw.txt" in capsys.readouterr().err
    command = f'"{sys.executable}" -c "print(\'from-command\')"'
    assert main([*SEND[:-1], "b.jsonl", "--rate", "0", "--password-command", command]) == 0
    assert fake_smtp.instances[-1].logged_in[1] == "from-command"
    failing = f'"{sys.executable}" -c "raise SystemExit(3)"'
    assert "exit code 3" in fails([*SEND[:-1], "c.jsonl", "--password-command", failing], capsys)


def test_no_terminal_to_confirm_on(files, fake_smtp, monkeypatch, capsys):
    monkeypatch.setenv("EMAIL_MERGE_PASSWORD", "pw")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    argv = [a for a in SEND if a != "--yes"]
    assert "add --yes" in fails(argv, capsys)
    assert fake_smtp.instances == []


def test_summary_before_the_confirmation(files, fake_smtp, capsys):
    (files / "b.txt").write_text("Subject: B\n\nB\n")
    (files / "flyer.pdf").write_bytes(b"x" * 1000)
    argv = [*SEND, "-t", "b.txt", "--seed", "1", "--attach", "flyer.pdf", "--no-auth", "--rate", "0"]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "Messages: 2 (invite: 1, b: 1)" in out and "Server:   localhost:587 (STARTTLS), no login" in out
    assert "Attached: 2 file(s)" in out and out.count("Subject:") == 2  # one preview per template


def test_test_to_mails_only_the_test_address(files, fake_smtp, capsys):
    argv = [*BASE, "--host", "h", "--no-auth", "--yes", "--test-to", "me@example.org", "--log", "log.jsonl"]
    assert main([*argv, "--list-unsubscribe", "<https://example.org/u?{email}>"]) == 0
    sent = fake_smtp.instances[0].sent
    assert len(sent) == 1
    message, recipients = str(sent[0]), sent[0]
    assert "[TEST] Hi Ann" in message and "boss@example.org" not in message
    assert "ist-unsubscribe" not in message.lower() and recipients is not None
    assert not (files / "log.jsonl").exists()


def test_send_test_leaves_the_report_alone(files, fake_smtp):
    from email_merge_tool import SMTPConfig

    report = mail_merge("invite.txt", "people.csv", sender="me@example.org")
    before = [m.as_bytes() for m in report.messages]
    transport = SMTPTransport(SMTPConfig("h", 25, "none"))
    results = send_test(report, transport, ["me@example.org", "you@example.org"])
    assert [(r.to, r.status) for r in results] == [("me@example.org", "sent"), ("you@example.org", "sent")]
    assert [m.as_bytes() for m in report.messages] == before
    with pytest.raises(DataError, match="invalid test address"):
        send_test(report, transport, "nobody")


def test_check_sends_nothing(files, fake_smtp, capsys):
    assert main(["--check", "--host", "h", "--no-auth"]) == 0
    assert fake_smtp.instances and fake_smtp.instances[0].sent == []
    assert "OK: h:587 (STARTTLS), no login" in capsys.readouterr().out


def test_settings_file(files, fake_smtp, capsys):
    (files / "sub").mkdir()
    (files / "sub" / "s.ini").write_text(
        "[email-merge]\nfrom = Lab <lab@example.org>\nhost = relay\npassword-file = pw\nrate = 0\n"
    )
    (files / "sub" / "pw").write_text("secret\n")
    argv = ["-t", "invite.txt", "-d", "people.csv", "--config", "sub/s.ini", "--send", "--yes", "--log"]
    assert main([*argv, "a.jsonl"]) == 0
    assert fake_smtp.instances[-1].logged_in == ("lab@example.org", "secret")
    assert main([*argv, "b.jsonl", "--host", "other", "--no-auth"]) == 0  # the file's login goes with its server
    assert fake_smtp.instances[-1].logged_in is None


def test_the_users_settings_file_is_read(files, monkeypatch, capsys):
    folder = files / "conf" / "email-merge"
    folder.mkdir(parents=True)
    (folder / "config.ini").write_text("[email-merge]\nfrom = lab@example.org\n")
    monkeypatch.setenv("APPDATA" if sys.platform == "win32" else "XDG_CONFIG_HOME", str(files / "conf"))
    assert main(["-t", "invite.txt", "-d", "people.csv"]) == 0
    out = capsys.readouterr().out
    assert "Settings from" in out and "lab@example.org" in out


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[email-merge]\npassword = x\n", "holds a password"),
        ("[email-merge]\nsend = yes\n", "send cannot be set in a file"),
        ("[email-merge]\nport = 0\n", "port: needs"),
        ("[email-merge]\nsecurity = tls\n", "security: invalid choice"),
        ("[other]\n", "no [email-merge] section"),
        ("password = hunter2\n", "line 1 is not"),
        ("[email-merge]\npassword hunter2\n", "line 2 is not"),
        (None, "not found"),
    ],
)
def test_bad_settings_files(files, capsys, text, problem):
    if text is not None:
        (files / "s.ini").write_text(text)
    error = fails([*BASE, "--config", "s.ini"], capsys)
    assert problem in error and "hunter2" not in error


def test_init_writes_files_that_work(files, capsys):
    assert main(["init", "new"]) == 0
    names = ["-t", "new/invite.txt", "-d", "new/people.csv", "--config", "new/email-merge.ini"]
    assert main(names) == 0
    assert "An invitation, Ann" in capsys.readouterr().out
    assert main(["init", "new"]) == 2


def test_report_command(files, capsys):
    records = [
        {"type": "sending", "to": "ann@example.org", "message_id": "1"},
        {"to": "ann@example.org", "status": "sent", "message_id": "1"},
        {"to": "ann@example.org", "status": "failed", "message_id": "2", "detail": "later"},
        {"to": "bo@example.org", "status": "failed", "message_id": "3", "detail": "=1+1"},
        {"type": "sending", "to": "cy@example.org", "message_id": "4"},
    ]
    (files / "log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    assert [(r["address"], r["status"], r["attempts"]) for r in log_table("log.jsonl")] == [
        ("ann@example.org", "sent", 2),
        ("bo@example.org", "failed", 1),
        ("cy@example.org", "uncertain", 1),
    ]
    assert main(["report", "log.jsonl", "-o", "out.csv", "--status", "failed"]) == 0
    with open("out.csv", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [(r["address"], r["detail"]) for r in rows] == [("bo@example.org", "'=1+1")]
    assert main(["report", "log.jsonl"]) == 0
    assert "sent: 1, uncertain: 1, failed: 1" in capsys.readouterr().err
    assert "name" in fails(["report", "log.jsonl", "-o", "log.jsonl"], capsys)
    assert "not found" in fails(["report", "missing.jsonl"], capsys)


def test_report_exports(files):
    report = mail_merge("invite.txt", "people.csv", sender="me@example.org")
    report.to_csv("r.csv")
    assert (files / "r.csv").read_text(encoding="utf-8-sig").splitlines()[0].startswith("to,status,variant")
    assert json.loads(report.to_json("r.json"))[1]["to"] == "bo@example.org"
    assert json.loads((files / "r.json").read_text(encoding="utf-8")) == report.rows()


def test_browser_preview(files):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    (files / "logo.png").write_bytes(png)
    (files / "p.html").write_text('<p>Dear {first_name}</p><img src="logo.png">')
    people = [{"email": "ann@example.org", "first_name": "<Ann>"}]
    from email_merge_tool import load_template

    mail_merge(load_template("invite.txt", html_path="p.html"), people, sender="me@example.org", output_dir="out")
    page = (files / "out" / "00001_ann@example.org.html").read_text(encoding="utf-8-sig")
    assert "data:image/png;base64," in page and "cid:" not in page
    index = (files / "out" / "email-merge-index.html").read_text(encoding="utf-8")
    assert "Hi &lt;Ann&gt;" in index and 'href="00001_ann@example.org.html"' in index


def test_output_is_escaped_and_never_fails():
    assert printable("a\x1b[2Jb\u202ec\ttab\n") == "a\\x1b[2Jb\\u202ec\ttab\n"
    assert printable("👨\u200d👩 \u200f") == "👨\u200d👩 \u200f"
    narrow = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    say("café", file=narrow)
    assert narrow.buffer.getvalue().strip() == b"caf\\xe9"
    narrow.close()
    say("closed", file=narrow)
    say("x", file=None)


@posix
def test_a_closed_pipe_does_not_stop_the_run(files):
    code = (
        "import sys, email_merge_tool.cli as c\n"
        "class Accepts:\n"
        "    def open(self): pass\n"
        "    def close(self): pass\n"
        "    def send(self, message): return {}\n"
        "c._transport = lambda *a: Accepts()\n"
        "sys.exit(c.main())\n"
    )
    argv = [sys.executable, "-c", code, *SEND, "--no-auth", "--rate", "0"]
    run = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    run.stdout.close()
    err = run.stderr.read().decode()
    run.stderr.close()
    assert run.wait(30) == 0, err
    assert [r["status"] for r in log_table("log.jsonl")] == ["sent", "sent"]


def test_an_unexpected_error_is_one_line(files, monkeypatch, capsys):
    monkeypatch.setattr(cli, "mail_merge", lambda *a, **k: {}["x"])
    assert main(BASE) == 3
    err = capsys.readouterr().err
    assert "unexpected error: KeyError" in err and "Traceback" not in err
    assert main([*BASE, "-v"]) == 3
    assert "Traceback" in capsys.readouterr().err


def test_the_postmark_token_is_not_shown(files, fake_smtp, capsys):
    argv = [*BASE, "--service", "postmark", "--send", "--yes", "--log", "log.jsonl", "--rate", "0"]
    (files / "pw").write_text("SECRET-TOKEN\n")
    assert main([*argv, "--password-file", "pw"]) == 0
    assert fake_smtp.instances[0].logged_in == ("SECRET-TOKEN", "SECRET-TOKEN")
    shown = capsys.readouterr()
    assert "SECRET" not in shown.out + shown.err and "login with the server API token" in shown.out
    assert "takes no --username" in fails([*argv, "--username", "SECRET-TOKEN"], capsys)


def test_settings_that_suit_only_sending_do_not_block_the_rest(files, fake_smtp, capsys):
    (files / "pw").write_text("pw\n")
    (files / "s.ini").write_text("[email-merge]\nhost = h\npassword-file = pw\ndaily-limit = 10\n")
    assert main([*BASE, "--config", "s.ini"]) == 0
    assert main([*BASE, "--config", "s.ini", "--check"]) == 0
    assert main([*BASE, "--config", "s.ini", "--check", "--no-auth"]) == 0
    assert fake_smtp.instances[-1].logged_in is None
    assert "--daily-limit needs --log" in fails([*BASE, "--daily-limit", "5"], capsys)
    assert "--daily-limit needs --log" in fails([*BASE, "--config", "s.ini", "--send", "--no-log"], capsys)


def test_it_starts_without_a_home_directory(files, monkeypatch, capsys):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("APPDATA")
    monkeypatch.setattr("pathlib.Path.home", no_home)
    assert main(BASE) == 0
    monkeypatch.setenv("APPDATA" if sys.platform == "win32" else "XDG_CONFIG_HOME", "/a/100%zz")
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0


def test_a_closed_input_is_no_confirmation(files, fake_smtp, monkeypatch, capsys):
    def lost(prompt):
        raise RuntimeError("input(): lost sys.stdin")

    monkeypatch.setattr("builtins.input", lost)
    argv = [a for a in [*SEND, "--no-auth"] if a != "--yes"]
    assert "add --yes" in fails(argv, capsys)
    assert fake_smtp.instances == []


@posix
def test_a_signal_with_closed_stderr_does_not_write_into_the_log(files):
    code = (
        "import os, signal, sys\n"
        "os.close(2); sys.stderr = None\n"
        "import email_merge_tool.cli as c\n"
        "class Stops:\n"
        "    def open(self): pass\n"
        "    def close(self): pass\n"
        "    def send(self, message): os.kill(os.getpid(), signal.SIGINT); return {}\n"
        "c._transport = lambda *a: Stops()\n"
        "sys.exit(c.main())\n"
    )
    argv = [sys.executable, "-c", code, *SEND, "--no-auth", "--rate", "0"]
    assert subprocess.run(argv, stdout=subprocess.DEVNULL, timeout=30).returncode == 130
    assert "Stopping" not in (files / "log.jsonl").read_text()
    assert [r["status"] for r in log_table("log.jsonl")] == ["sent"]
