import re
import signal
import smtplib
import sys

import pytest

from email_merge_tool import cli
from email_merge_tool.cli import main


@pytest.fixture
def files(tmp_path):
    (tmp_path / "invite.txt").write_text("Subject: Hi {first_name}\n\nDear {first_name}\n", encoding="utf-8")
    (tmp_path / "people.csv").write_text("email,first_name\nann@example.org,Ann\nbo@example.org,Bo\n", encoding="utf-8")
    return tmp_path


def test_dry_run_prints_preview(files, capsys, fake_smtp):
    code = main(["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Subject: Hi Ann" in out and "Dear Ann" in out and "Nothing was sent" in out
    assert fake_smtp.instances == []


def test_send_with_env_password(files, capsys, fake_smtp, monkeypatch):
    monkeypatch.setenv("EMAIL_MERGE_PASSWORD", "app-pass")
    code = main(
        [
            "-t",
            str(files / "invite.txt"),
            "-d",
            str(files / "people.csv"),
            "--from",
            "t@gmail.com",
            "--service",
            "gmail",
            "--send",
            "--yes",
            "--log",
            str(files / "log.jsonl"),
        ]
    )
    assert code == 0
    assert fake_smtp.instances[0].logged_in == ("t@gmail.com", "app-pass")
    assert len(fake_smtp.instances[0].sent) == 2
    assert "sent: 2" in capsys.readouterr().out


def test_send_confirmation_can_abort(files, fake_smtp, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    code = main(
        [
            "-t",
            str(files / "invite.txt"),
            "-d",
            str(files / "people.csv"),
            "--from",
            "t@example.org",
            "--host",
            "localhost",
            "--no-auth",
            "--send",
            "--log",
            str(files / "log.jsonl"),
        ]
    )
    assert code == 1 and fake_smtp.instances == []


def test_validation_error_exit_code(files, capsys):
    (files / "people.csv").write_text("mail,first_name\nann@example.org,Ann\n", encoding="utf-8")
    code = main(["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"])
    assert code == 2
    assert "address column 'email' not found" in capsys.readouterr().err


def test_experiment_cli(files, capsys):
    (files / "b.txt").write_text("Subject: Hello\n\nHello\n", encoding="utf-8")
    code = main(
        [
            "-t",
            str(files / "invite.txt"),
            "-t",
            str(files / "b.txt"),
            "-d",
            str(files / "people.csv"),
            "--from",
            "t@example.org",
            "--seed",
            "1",
            "--assignments",
            str(files / "a.csv"),
        ]
    )
    assert code == 0
    assert "Assignment: b=1, invite=1" in capsys.readouterr().out
    assert (files / "a.csv").exists()


def test_template_names_on_the_command_line(files, capsys):
    for folder in ("en", "de"):
        (files / folder).mkdir()
        (files / folder / "invite.txt").write_text(f"Subject: Hi ({folder})\n\nHello\n", encoding="utf-8")
    common = ["-d", str(files / "people.csv"), "--from", "t@example.org", "--seed", "1"]
    unnamed = ["-t", str(files / "en" / "invite.txt"), "-t", str(files / "de" / "invite.txt")]
    assert main(unnamed + common) == 2
    assert "two templates are named 'invite'; name them with -t NAME=FILE" in capsys.readouterr().err
    named = ["-t", f"formal={files / 'en' / 'invite.txt'}", "-t", f"casual={files / 'de' / 'invite.txt'}"]
    assert main(named + common) == 0
    assert "Assignment: casual=1, formal=1" in capsys.readouterr().out
    odd = files / "a=b.txt"  # a file whose name has '=' is a file, not NAME=FILE
    odd.write_text("Subject: S\n\nHello\n", encoding="utf-8")
    assert main(["-t", str(odd), *common[:4]]) == 0


def test_progress_shows_the_template_only_with_several(files, fake_smtp, capsys, monkeypatch):
    monkeypatch.setenv("EMAIL_MERGE_PASSWORD", "pw")
    (files / "b.txt").write_text("Subject: Hello\n\nHello\n", encoding="utf-8")
    send = ["-d", str(files / "people.csv"), "--from", "t@gmail.com", "--service", "gmail", "--send", "--yes"]
    assert main(["-t", str(files / "invite.txt"), *send, "--log", str(files / "one.jsonl")]) == 0
    out = capsys.readouterr().out
    assert re.search(r"sent  ann@example\.org$", out, re.MULTILINE) and "[invite]" not in out
    both = ["-t", str(files / "invite.txt"), "-t", f"second={files / 'b.txt'}", "--seed", "1"]
    assert main([*both, *send, "--log", str(files / "two.jsonl")]) == 0
    out = capsys.readouterr().out
    assert re.search(r"sent  ann@example\.org \[(invite|second)\]$", out, re.MULTILINE)


def test_no_auth_relay_does_not_prompt(files, fake_smtp, monkeypatch):
    monkeypatch.delenv("EMAIL_MERGE_PASSWORD", raising=False)
    monkeypatch.setattr("getpass.getpass", lambda prompt: pytest.fail("prompted for a password"))
    args = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    code = main([*args, "--host", "relay.example.org", "--port", "25", "--no-auth", "--send", "--yes", "--no-log"])
    assert code == 0
    conn = fake_smtp.instances[0]
    assert (conn.host, conn.port, conn.logged_in) == ("relay.example.org", 25, None)


def test_send_without_server_fails_before_anything(files, fake_smtp, capsys):
    with pytest.raises(SystemExit) as info:
        main(["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@x.org", "--send"])
    assert info.value.code == 2
    assert "--send needs --service or --host" in capsys.readouterr().err
    assert fake_smtp.instances == []


def _send_args(files, *extra):
    return [
        "-t",
        str(files / "invite.txt"),
        "-d",
        str(files / "people.csv"),
        "--from",
        "t@example.org",
        "--host",
        "relay.example.org",
        "--no-auth",
        "--send",
        "--yes",
        *extra,
    ]


def test_send_requires_a_log(files, fake_smtp, capsys):
    with pytest.raises(SystemExit) as info:
        main(_send_args(files))
    assert info.value.code == 2
    assert "--send needs --log FILE" in capsys.readouterr().err
    assert fake_smtp.instances == []
    with pytest.raises(SystemExit):
        main(_send_args(files, "--log", str(files / "l.jsonl"), "--no-log"))


def test_repeating_a_send_without_resume_sends_nothing(files, fake_smtp, capsys):
    log = str(files / "sent.jsonl")
    assert main(_send_args(files, "--log", log)) == 0
    assert len(fake_smtp.instances[0].sent) == 2
    capsys.readouterr()

    assert main(_send_args(files, "--log", log)) == 2  # the same command again
    assert "already records 2 sent or uncertain address(es)" in capsys.readouterr().err
    assert len(fake_smtp.instances) == 1  # never reconnected

    assert main(_send_args(files, "--log", log, "--resume")) == 0
    assert sum(len(c.sent) for c in fake_smtp.instances) == 2  # nobody got a second copy


def test_resume_needs_a_log_and_the_preview_shows_it(files, fake_smtp, capsys):
    with pytest.raises(SystemExit):
        main(_send_args(files, "--no-log", "--resume"))
    assert "--resume needs --log FILE" in capsys.readouterr().err
    log = files / "sent.jsonl"
    assert main(_send_args(files, "--log", str(log))) == 0
    assert f"Send log: {log.resolve()} (new file)" in capsys.readouterr().out
    assert main(_send_args(files, "--log", str(log), "--resume")) == 0
    assert "(2 address(es) recorded as sent or uncertain)" in capsys.readouterr().out


def test_failures_in_a_row_stop_the_run_with_resume_advice(files, fake_smtp, capsys):
    fake_smtp.failures = [smtplib.SMTPDataError(554, b"5.7.1 rejected")] * 2
    log = str(files / "sent.jsonl")
    assert main(_send_args(files, "--log", log, "--max-failures", "2")) == 2
    err = capsys.readouterr().err
    assert "stopped after 2 failed messages in a row" in err
    assert "Re-run with --resume (and the same --log) to continue." in err

    fake_smtp.failures = [smtplib.SMTPDataError(554, b"5.7.1 rejected")] * 2
    assert main(_send_args(files, "--log", log, "--resume", "--max-failures", "0")) == 1  # failed, not stopped
    with pytest.raises(SystemExit):
        main(_send_args(files, "--log", log, "--max-failures", "-1"))


def test_security_none_defaults_to_port_25(files, fake_smtp):
    args = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    assert (
        main([*args, "--host", "relay.example.org", "--security", "none", "--no-auth", "--send", "--yes", "--no-log"])
        == 0
    )
    assert [(c.port, c.tls) for c in fake_smtp.instances] == [(25, False)]


def test_starttls_not_offered_explains_and_closes_the_connection(files, fake_smtp, capsys):
    fake_smtp.features.discard("starttls")
    assert main(_send_args(files, "--no-log")) == 2
    err = capsys.readouterr().err
    assert "relay.example.org:587 does not offer STARTTLS" in err and "--security none" in err
    assert err.endswith("Nothing was sent.\n") and "--resume" not in err
    assert fake_smtp.instances[0].closed


def test_a_stop_mid_run_prints_what_was_done(files, fake_smtp, capsys):
    (files / "people.csv").write_text(
        "email,first_name\nann@example.org,Ann\nbo@example.org,Bo\ncy@example.org,Cy\n", encoding="utf-8"
    )
    fake_smtp.failures = [None, smtplib.SMTPSenderRefused(550, b"5.4.5 Daily user sending limit exceeded", "t")]
    assert main(_send_args(files, "--log", str(files / "sent.jsonl"))) == 2
    err = capsys.readouterr().err
    assert "Stopped after 2 of 3 recipient(s): sent: 1, failed: 1." in err
    assert err.index("Stopped after") < err.index("Re-run with --resume")


def test_bounces_exit_1_and_resume_skips_them_unless_asked(files, fake_smtp, capsys):
    log = str(files / "sent.jsonl")
    fake_smtp.failures = [smtplib.SMTPRecipientsRefused({"ann@example.org": (550, b"5.1.1 No such user")})]
    assert main(_send_args(files, "--log", log)) == 1
    captured = capsys.readouterr()
    assert "bounced  ann@example.org (recipient refused: ann@example.org (550 5.1.1 No such user))" in captured.out
    assert "Done: sent: 1, bounced: 1." in captured.out
    assert "1 address(es) bounced" in captured.err

    assert main(_send_args(files, "--log", log, "--resume")) == 0
    assert "(1 address(es) recorded as sent or uncertain, 1 as bounced)" in capsys.readouterr().out
    assert sum(len(c.sent) for c in fake_smtp.instances) == 1  # nobody was mailed again

    assert main(_send_args(files, "--log", log, "--resume", "--retry-bounced")) == 0
    assert [m["To"] for c in fake_smtp.instances for m in c.sent] == ["bo@example.org", "ann@example.org"]
    with pytest.raises(SystemExit):
        main(_send_args(files, "--log", log, "--retry-bounced"))
    assert "--retry-bounced needs --resume" in capsys.readouterr().err


def test_max_size_limits_messages(files, fake_smtp, capsys):
    (files / "big.bin").write_bytes(bytes(400_000))
    args = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    assert main([*args, "--attach", str(files / "big.bin"), "--max-size", "0.3"]) == 2
    err = capsys.readouterr().err
    assert "row 1 (line 2): the message is 0.5 MB as sent, over the 0.3 MB limit" in err and "big.bin (0.4 MB)" in err
    assert main([*args, "--attach", str(files / "big.bin"), "--max-size", "0"]) == 0
    with pytest.raises(SystemExit):
        main([*args, "--max-size", "-1"])


@pytest.mark.parametrize("option", ["--envelope-from", "--return-path"])
def test_envelope_from_option(files, fake_smtp, option):
    assert main(_send_args(files, "--no-log", option, "bounces@example.org")) == 0
    assert [e[0] for e in fake_smtp.instances[0].envelopes] == ["bounces@example.org"] * 2
    assert all(m["From"] == "t@example.org" for m in fake_smtp.instances[0].sent)


def test_bare_list_unsubscribe_url_is_one_error(files, capsys):
    code = main(
        [
            "-t",
            str(files / "invite.txt"),
            "-d",
            str(files / "people.csv"),
            "--from",
            "t@example.org",
            "--list-unsubscribe",
            "https://example.org/u?id={email}",
        ]
    )
    err = capsys.readouterr().err
    assert code != 0
    assert "write it in angle brackets: <https://example.org/u?id={email}>" in err
    assert "row 1" not in err


def test_allow_literal_braces_flag(files, capsys):
    (files / "invite.txt").write_text("Subject: Hi\n\nDear { first_name }\n", encoding="utf-8")
    args = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    assert main(args) != 0
    assert "did you mean {first_name}?" in capsys.readouterr().err
    assert main([*args, "--allow-literal-braces"]) == 0
    assert "Dear { first_name }" in capsys.readouterr().out


def test_preview_shows_the_html_part_size(files, capsys):
    (files / "invite.html").write_text(
        "<p>Dear {first_name}, welcome.</p>" + "<p>more text</p>" * 100, encoding="utf-8"
    )
    args = ["-t", str(files / "invite.txt"), "--html", str(files / "invite.html"), "-d", str(files / "people.csv")]
    assert main([*args, "--from", "t@example.org"]) == 0
    assert "(HTML part: 1.6 KB)" in capsys.readouterr().out


def test_the_preview_shows_bcc(files, capsys):
    (files / "invite.txt").write_text("Subject: Hi\nBcc: archive@example.org\n\nDear {first_name}\n", encoding="utf-8")
    assert main(["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]) == 0
    assert "Bcc: archive@example.org" in capsys.readouterr().out


def test_nothing_to_send_stops_before_the_prompt(files, fake_smtp, capsys, monkeypatch):
    log = str(files / "sent.jsonl")
    assert main(_send_args(files, "--log", log)) == 0
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked to confirm"))
    monkeypatch.setattr("getpass.getpass", lambda prompt: pytest.fail("asked for a password"))
    send = [a for a in _send_args(files, "--log", log, "--resume") if a != "--yes"]
    assert main(send) == 0
    assert "Nothing to send: skipped: 2 (already in the send log: 2)." in capsys.readouterr().out
    assert len(fake_smtp.instances) == 1  # never connected again


def test_daily_limit_needs_a_log(files, capsys):
    with pytest.raises(SystemExit) as info:
        main(_send_args(files, "--no-log", "--daily-limit", "100"))
    assert info.value.code == 2
    assert "--daily-limit needs --log" in capsys.readouterr().err


posix = pytest.mark.skipif(not hasattr(signal, "SIGTERM") or sys.platform == "win32", reason="POSIX signals")


@posix
def test_sigterm_stops_after_the_current_message(files, fake_smtp, capfd, monkeypatch):
    from email_merge_tool import cli, read_log

    log = files / "sent.jsonl"
    show = cli._print_progress

    def then_terminate(result, **kwargs):
        show(result, **kwargs)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(cli, "_print_progress", then_terminate)
    before = signal.getsignal(signal.SIGTERM)
    assert main(_send_args(files, "--log", str(log))) == 143
    err = capfd.readouterr().err  # the signal handler writes to file descriptor 2
    assert "Stopping after the current message" in err
    assert "Stopped by SIGTERM after 1 of 2 recipient(s): sent: 1." in err
    assert err.rstrip().endswith("--log " + str(log) + " --resume")
    assert [r["to"] for r in read_log(log)] == ["ann@example.org"]
    assert [r.get("type") for r in read_log(log, all_records=True)][-1] == "run_end"
    assert fake_smtp.instances[0].closed and signal.getsignal(signal.SIGTERM) == before


@posix
def test_a_second_ctrl_c_stops_at_once_and_logs_the_message(files, fake_smtp, capsys, monkeypatch):
    from email_merge_tool import SMTPTransport, read_log

    log = files / "sent.jsonl"
    send = SMTPTransport.send

    def interrupted_twice(self, message, **kwargs):
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGINT)
        return send(self, message, **kwargs)

    monkeypatch.setattr(SMTPTransport, "send", interrupted_twice)
    assert main(_send_args(files, "--log", str(log))) == 130
    assert [(r["to"], r["status"], r["detail"]) for r in read_log(log)] == [
        ("ann@example.org", "failed", "interrupted before the message was sent")
    ]
    assert "--resume" in capsys.readouterr().err
    assert fake_smtp.instances[0].sent == []


def test_ctrl_c_before_sending_says_nothing_was_sent(files, capsys, monkeypatch):
    def interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    send = [a for a in _send_args(files, "--log", str(files / "sent.jsonl")) if a != "--yes"]
    assert main(send) == 130
    assert capsys.readouterr().err.endswith("Interrupted; nothing was sent.\n")


def _two_arms(files, rows):
    (files / "b.txt").write_text("Subject: Hello\n\nHello\n", encoding="utf-8")
    text = "email,first_name,dept,arm\n" + "".join(f"p{i}@example.org,P{i},{d},{a}\n" for i, (d, a) in enumerate(rows))
    (files / "people.csv").write_text(text, encoding="utf-8")
    return ["-t", str(files / "invite.txt"), "-t", str(files / "b.txt"), "-d", str(files / "people.csv")]


def test_cli_prints_balance_by_stratum(files, capsys):
    args = _two_arms(files, [("Bio", "b")] * 4 + [("Chem", "b")] * 2)
    code = main([*args, "--from", "t@example.org", "--seed", "1", "--strata", "dept", "--weights", "1/2,0.5"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Assignment: b=3, invite=3\n  dept=Bio: b=2, invite=2\n  dept=Chem: b=1, invite=1\n" in out


def test_cli_lists_arms_with_nobody_and_marks_a_variant_field(files, capsys):
    args = _two_arms(files, [("Bio", "b")])
    assert main([*args, "--from", "t@example.org", "--seed", "1"]) == 0
    assert re.search(r"Assignment: b=(0, invite=1|1, invite=0)\n", capsys.readouterr().out)
    assert main([*args, "--from", "t@example.org", "--variant-field", "arm"]) == 0
    assert "Assignment: b=1, invite=0 (from --variant-field arm)" in capsys.readouterr().out


def test_cli_seed_with_one_template_exits_2(files, capsys):
    code = main(
        ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@x.example", "--seed", "1"]
    )
    assert code == 2
    assert "seed (--seed) randomizes between several templates" in capsys.readouterr().err


def test_every_exclude_file_applies(files, fake_smtp, capsys):
    (files / "unsub.txt").write_text("ann@example.org\n", encoding="utf-8")
    (files / "resp.txt").write_text("bo@example.org\n", encoding="utf-8")
    lists = ["--exclude", str(files / "unsub.txt"), "--exclude", str(files / "resp.txt")]
    code = main(["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org", *lists])
    out = capsys.readouterr().out
    assert code == 0 and "Dry run: 0 message(s) ready, 2 skipped." in out
    assert f"Skipped: 1 excluded ({files / 'unsub.txt'}), 1 excluded ({files / 'resp.txt'})" in out
    assert main(_send_args(files, "--log", str(files / "log.jsonl"), *lists)) == 0
    assert fake_smtp.instances == []  # nobody left to send to, so no connection


def test_cli_variants_from(files, capsys):
    args = _two_arms(files, [("Bio", "b")] * 4)
    table = files / "a.csv"
    assert main([*args, "--from", "t@example.org", "--seed", "1", "--assignments", str(table)]) == 0
    capsys.readouterr()
    (files / "r1.txt").write_text("Subject: Reminder one\n\nHi\n", encoding="utf-8")
    (files / "r2.txt").write_text("Subject: Reminder two\n\nHi\n", encoding="utf-8")
    reminder = ["-t", str(files / "r1.txt"), "-t", str(files / "r2.txt"), "-d", str(files / "people.csv")]
    maps = ["--variant-map", "invite=r1", "--variant-map", "b=r2"]
    code = main([*reminder, "--from", "t@example.org", "--variants-from", str(table), *maps, "--preview", "4"])
    out = capsys.readouterr().out
    assert code == 0
    assert f"Assignment: b=2, invite=2 (from --variants-from {table})" in out
    assert out.count("Subject: Reminder one") == 2 and out.count("Subject: Reminder two") == 2
    with pytest.raises(SystemExit) as info:
        main([*reminder, "--from", "t@example.org", "--variants-from", str(table), "--variant-map", "invite"])
    assert info.value.code == 2
    assert "--variant-map needs ARM=TEMPLATE" in capsys.readouterr().err


def test_cli_exclude_before_assignment_needs_exclude(files, capsys):
    args = _two_arms(files, [("Bio", "b")] * 4)
    code = main([*args, "--from", "t@example.org", "--seed", "1", "--exclude-before-assignment"])
    assert code == 2
    assert "exclude_before_assignment (--exclude-before-assignment)" in capsys.readouterr().err


def test_cli_cluster_and_id_fields(files, capsys):
    rows = "".join(f"p{i}@example.org,P{i},T{i // 2},id{i}\n" for i in range(8))
    (files / "people.csv").write_text("email,first_name,team,pid\n" + rows, encoding="utf-8")
    (files / "b.txt").write_text("Subject: Hello\n\nHello\n", encoding="utf-8")
    table = files / "a.csv"
    args = ["-t", str(files / "invite.txt"), "-t", str(files / "b.txt"), "-d", str(files / "people.csv")]
    code = main([*args, "--from", "t@example.org", "--seed", "3", "--cluster-field", "team", "--id-field", "pid"])
    assert code == 0 and "Assignment: b=4, invite=4" in capsys.readouterr().out
    code = main([*args, "--from", "t@example.org", "--seed", "3", "--id-field", "pid", "--assignments", str(table)])
    assert code == 0 and table.read_text(encoding="utf-8").startswith("id,variant,seed,block,status")


def test_cli_holdout_weight(files, capsys):
    rows = "".join(f"p{i}@example.org,P{i}\n" for i in range(6))
    (files / "people.csv").write_text("email,first_name\n" + rows, encoding="utf-8")
    args = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    code = main([*args, "--seed", "1", "--holdout-weight", "1/2"])
    out = capsys.readouterr().out
    assert code == 0 and "Assignment: invite=4, holdout=2" in out
    assert "Dry run: 4 message(s) ready, 2 skipped." in out


def test_only_sent_in_and_exclude_status(files, fake_smtp, capsys, monkeypatch):
    import email_merge_tool.cli as cli_module

    calls = []
    real = cli_module.mail_merge

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli_module, "mail_merge", spy)
    invite = files / "invite.jsonl"
    invite.write_text('{"to": "ann@example.org", "status": "sent"}\n', encoding="utf-8")
    bounced = files / "other.jsonl"
    bounced.write_text('{"to": "bo@example.org", "status": "failed"}\n', encoding="utf-8")
    base = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    code = main(
        [*base, "--only-sent-in", str(invite), "--exclude", str(bounced), "--exclude-status", "failed, bounced"]
    )
    assert code == 0
    assert calls[0]["include"] == [invite] and calls[0]["exclude_statuses"] == ["failed", "bounced"]
    assert f"Skipped: 1 excluded ({bounced})" in capsys.readouterr().out
    calls.clear()
    for extra, message in [
        (["--exclude", str(bounced), "--exclude-status", "sent,delivered"], "--exclude-status takes sent, uncertain"),
        (["--exclude-status", "bounced"], "--exclude-status applies to send logs given with --exclude"),
        (["--exclude-field", "Address"], "--exclude-field names the address column"),
    ]:
        with pytest.raises(SystemExit) as info:
            main([*base, *extra])
        assert info.value.code == 2 and message in capsys.readouterr().err
    assert calls == []  # refused before any file was read


def test_where_option(files, capsys):
    (files / "people.csv").write_text(
        "email,first_name,consent\nann@example.org,Ann,express\nbo@example.org,Bo,withdrawn\n", encoding="utf-8"
    )
    code = main(
        ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
        + ["--where", "consent=express"]
    )
    captured = capsys.readouterr()
    assert code == 0 and "Dry run: 1 message(s) ready." in captured.out
    assert "Left out by --where consent=express: 1 row(s)" in captured.out
    assert "warning: where: consent=express: kept express (1); left out withdrawn (1)" in captured.err


def test_bad_where_syntax_exits_2(files, capsys):
    with pytest.raises(SystemExit) as info:
        main(["-t", str(files / "invite.txt"), "-d", str(files / "missing.csv"), "--where", "consent"])
    assert info.value.code == 2
    assert "where (--where) needs COLUMN=VALUE or COLUMN!=VALUE, got 'consent'" in capsys.readouterr().err


def test_strict_exclude_option(files, capsys):
    (files / "invite.txt").write_text("Subject: Hi\nCc: optout@example.org\n\nHi\n", encoding="utf-8")
    (files / "optouts.txt").write_text("optout@example.org\n", encoding="utf-8")
    base = ["-t", str(files / "invite.txt"), "-d", str(files / "people.csv"), "--from", "t@example.org"]
    assert main([*base, "--exclude", str(files / "optouts.txt")]) == 0
    assert "warning: row 1 (line 2): Cc: left out optout@example.org" in capsys.readouterr().err
    assert main([*base, "--exclude", str(files / "optouts.txt"), "--strict-exclude"]) == 2
    assert "row 1 (line 2): Cc holds optout@example.org, which is excluded" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
def test_a_signal_ignored_at_startup_stays_ignored():
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as nohup does
    try:
        with cli._StopOnSignal() as stop:
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
            signal.raise_signal(signal.SIGHUP)
        assert not stop()
    finally:
        signal.signal(signal.SIGHUP, before)
