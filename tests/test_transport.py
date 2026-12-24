import sys

import pytest

from email_merge_tool import (
    DKIMConfig,
    EmailMergeError,
    FatalSendError,
    PermanentSendError,
    Secret,
    SMTPConfig,
    SMTPTransport,
)
from email_merge_tool.message import build_message
from email_merge_tool.templates import RenderedMessage as Rendered
from email_merge_tool.transport import (
    _account_refusal,
    _bounced,
    _enhanced_status,
    _noted,
    _recipient_problem,
    _size_limit,
)


@pytest.mark.parametrize(
    ("code", "text", "account"),
    [
        (550, "5.4.5 Daily user sending limit exceeded.", True),
        (554, "5.2.0 STOREDRV.Submission.Exception:SubmissionQuotaExceededException", True),
        (530, "5.7.0 Authentication Required", True),
        (535, "5.7.8 Username and Password not accepted", True),
        (451, "4.7.1 Rate limit exceeded", True),
        (550, "5.7.1 Daily sending quota exceeded", True),
        (421, "4.7.0 Too many messages from this account", True),
        (451, "4.7.1 Greylisted, please try again later", False),
        (550, "5.7.1 Relaying denied", False),
        (554, "5.7.1 Rejected: inaccurate or separate headers", False),  # "rate" inside other words
        (550, "5.1.1 No such user", False),
        (452, "4.2.2 Mailbox over quota", False),  # the recipient's mailbox, not the account
        (552, "5.3.4 Message size exceeds fixed limit", False),
        (250, "2.0.0 OK quota", False),
    ],
)
def test_account_level_replies(code, text, account):
    assert (_account_refusal(code, text) is not None) is account


@pytest.mark.parametrize(
    ("code", "text", "account", "bounce", "recipient"),
    [
        (550, "5.1.1 No such user", False, True, True),
        (550, "User unknown", False, True, True),
        (550, "Unknown user", False, True, True),
        (552, "5.2.2 Mailbox full", False, False, True),
        (452, "4.2.2 The email account that you tried to reach is over quota", False, False, True),
        (550, "5.2.1 Mailbox disabled", False, True, True),
        (
            554,
            "5.2.0 STOREDRV.Submission.Exception:SendAsDeniedException.MapiExceptionSendAsDenied; "
            "Cannot submit message.",
            True,
            False,
            False,
        ),
        (
            554,
            "5.2.0 STOREDRV.Submission.Exception:OutboundSpamException; WASCL UserAction verdict is not None. "
            "Actual verdict is Suspend",
            True,
            False,
            False,
        ),
        (
            550,
            "5.1.90 Your message can't be sent because you've reached your daily limit for message recipients",
            True,
            False,
            False,
        ),
        (550, "5.4.5 Daily user sending limit exceeded.", True, False, False),
        (552, "5.3.4 Message size exceeds fixed limit", False, False, False),
        (552, "5.2.3 Message length exceeds administrative limit", False, False, False),
        (450, "4.2.1 The user you are trying to contact is receiving mail too quickly", False, False, True),
        (421, "4.7.28 unusual rate of unsolicited mail", True, False, False),
        (550, "5.7.1 Message rejected as spam", False, False, False),
        (550, "5.1.0 <x@y>: Recipient address rejected: User unknown in local recipient table", False, True, True),
        (550, "5.1.0 Sender rejected", False, False, False),
        (554, "5.6.0 Message content rejected", False, False, False),
    ],
)
def test_reply_classification(code, text, account, bounce, recipient):
    assert (_account_refusal(code, text) is not None) is account
    assert _bounced(code, text) is bounce
    assert _recipient_problem(code, text) is recipient
    assert not bounce or recipient  # every bounce is a recipient problem, so it never counts toward the stop


@pytest.mark.parametrize(
    ("code", "text", "bounce"),
    [
        (550, "5.1.1 The email account that you tried to reach does not exist.", True),  # Gmail
        (550, "5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found by SMTP address lookup", True),  # Microsoft
        (553, "5.1.3 Bad recipient address syntax", True),
        (550, "5.2.1 The email account that you tried to reach is disabled.", True),
        (550, "User unknown", True),
        (550, "Recipient address rejected: unknown user", True),
        (550, "no such user here", True),
        (552, "5.2.2 Mailbox full", False),  # exists, may take mail later
        (550, "5.1.7 Bad sender address", False),  # about the sender
        (550, "5.7.1 Message rejected as spam", False),
        (550, "Requested action not taken: mailbox unavailable", False),  # also used for policy refusals
        (553, "sorry, that domain isn't in my list of allowed rcpthosts", False),
        (450, "4.1.1 Recipient address verification in progress", False),  # temporary
        (550, "4.1.1 inconsistent", False),
        (None, "5.1.1 no such user", False),
    ],
)
def test_bounces(code, text, bounce):
    assert _bounced(code, text) is bounce


def test_enhanced_status():
    assert _enhanced_status("5.1.10 RESOLVER.ADR.RecipientNotFound") == "5.1.10"
    assert _enhanced_status("  4.7.1 Greylisted") == "4.7.1"
    assert _enhanced_status("User unknown") is None
    assert _enhanced_status("") is None


@pytest.mark.parametrize(
    ("features", "limit"),
    [({"size": "35882577"}, 35882577), ({"size": "0"}, None), ({"size": ""}, None), ({}, None), ({"size": "x"}, None)],
)
def test_size_limit_from_ehlo(features, limit):
    class Connection:
        esmtp_features = features

    assert _size_limit(Connection()) == limit


def test_an_interrupt_during_the_last_write_leaves_the_message_unconfirmed(fake_smtp):
    transport = SMTPTransport(SMTPConfig("smtp.example.org", 587))
    transport.open()
    fake_smtp.failures = [("payload", KeyboardInterrupt())]
    with pytest.raises(KeyboardInterrupt):
        transport.send(build_message(Rendered("ann@example.org", "Hi", "Body\n"), sender="t@example.org"))
    assert transport.unconfirmed and transport.transmitted


@pytest.mark.parametrize(
    ("reply", "refused"),
    [
        ("4.4.2 mx.example.org Error: timeout exceeded", False),
        ("4.4.2 Message submission rate for this client has exceeded the configured limit", True),
    ],
)
def test_an_idle_timeout_is_not_a_sending_limit(reply, refused):
    assert (_account_refusal(421, reply) is not None) is refused


def test_the_note_about_other_recipients_follows_one_mark():
    assert str(_noted(PermanentSendError("Try later."), True)) == (
        "Try later; the other recipients were sent the message"
    )


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ({"host": "smtp example"}, "host must be"),
        ({"port": 0}, "port must be"),
        ({"port": "587"}, "port must be"),
        ({"timeout": 0}, "timeout must be"),
        ({"oauth2_token": "t"}, "needs username"),
        ({"oauth2_token": "t", "username": "u", "password": "p"}, "not both"),
        ({"oauth2_token": "t", "username": "u", "security": "none"}, "unencrypted"),
        ({"password": Secret("p"), "username": "u", "security": "none"}, "unencrypted"),
    ],
)
def test_smtp_settings_are_checked(options, problem):
    with pytest.raises(ValueError, match=problem):
        SMTPConfig(**{"host": "smtp.example.org", "port": 587, **options})


def test_retry_settings_are_checked():
    config = SMTPConfig("smtp.example.org", 587)
    for options in ({"max_retries": -1}, {"max_retries": 1.5}, {"backoff": float("nan")}, {"data_timeout": 0}):
        with pytest.raises(ValueError, match=next(iter(options))):
            SMTPTransport(config, **options)


def test_sending_services():
    ses = SMTPConfig.from_service("ses:eu-west-1", "u", "p", timeout=5)
    assert (ses.host, ses.port, ses.timeout) == ("email-smtp.eu-west-1.amazonaws.com", 587, 5)
    assert SMTPConfig.from_service("SendGrid", "apikey", "p").host == "smtp.sendgrid.net"
    for name, problem in (("ses", "needs its region"), ("ses:evil.example/", "region"), ("nope", "unknown service")):
        with pytest.raises(ValueError, match=problem):
            SMTPConfig.from_service(name)


def test_a_secret_is_masked():
    secret = Secret("hunter2")
    assert "hunter2" not in f"{secret} {secret!r} {[secret]}" and secret.reveal() == "hunter2"
    assert secret == Secret("hunter2") and secret != Secret("x") and secret != "hunter2" and not Secret("")
    with pytest.raises(TypeError):
        Secret(None)


def test_dkim_settings(monkeypatch):
    with pytest.raises(ValueError, match="not a DNS name"):
        DKIMConfig("mail", "example.org; x", "key.pem")
    with pytest.raises(EmailMergeError, match="cannot be read"):
        DKIMConfig("mail", "example.org", "missing.pem").sign(b"From: a@x.org\r\n\r\n")
    monkeypatch.setitem(sys.modules, "dkim", None)
    with pytest.raises(EmailMergeError, match=r"email-merge-tool\[dkim\]"):
        DKIMConfig("mail", "example.org", "key.pem").sign(b"")


def test_the_dkim_key_itself_is_not_taken_for_a_path():
    with pytest.raises(ValueError, match="pass Secret") as caught:
        DKIMConfig("mail", "example.org", "-----BEGIN RSA PRIVATE KEY-----\nMIISECRET")
    assert "MIISECRET" not in str(caught.value)


def test_a_user_name_that_is_the_password_is_masked():
    assert "TOKEN" not in repr(SMTPConfig.from_service("postmark", "TOKEN", "TOKEN"))


def test_a_password_the_login_cannot_carry(fake_smtp, monkeypatch):
    def login(self, user, password):
        password.encode("ascii")

    monkeypatch.setattr(fake_smtp, "login", login)
    transport = SMTPTransport(SMTPConfig("h", 587, username="u", password="gehéim"))
    with pytest.raises(FatalSendError, match="other than ASCII") as caught:
        transport.open()
    assert "geh" not in str(caught.value) and fake_smtp.instances[0].closed
