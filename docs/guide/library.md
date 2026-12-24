# Using it from Python

[`mail_merge`](../api.md) does what the command line does. This page covers
what matters when it runs inside your own program: showing problems, stopping
a run, notebooks and tests.

## Show problems instead of raising them

`mail_merge` raises `DataError` with every problem in `.issues`. A form or a
scheduled check usually wants a list to show, which `preflight` returns:

```python
from email_merge_tool import preflight

check = preflight("invite.txt", "people.csv", sender="Lab <lab@example.org>")
for issue in check.issues:
    print(issue.severity, issue.row, issue.message)
if check.ok:
    print(len(check.report.messages), "messages are ready")
```

## Send yourself a test

```python
from email_merge_tool import SMTPConfig, SMTPTransport, mail_merge, send_test

transport = SMTPTransport(SMTPConfig("smtp.example.org", 587, username="lab", password="..."))
preview = mail_merge("invite.txt", "people.csv", sender="lab@example.org")
send_test(preview, transport, "me@example.org")
```

## Stop a run from another thread

A run at 20 messages a minute spends most of its time waiting. Pass an event,
and set it from a button or a web request: the wait ends, the message being
sent is finished and logged, and `mail_merge` raises `RunStoppedError`.

```python
import threading

from email_merge_tool import RunStoppedError, mail_merge

stop = threading.Event()


def run(transport):
    try:
        return mail_merge(
            "invite.txt",
            "people.csv",
            sender="lab@example.org",
            transport=transport,
            dry_run=False,
            log_path="invite.jsonl",
            min_interval=3,
            should_stop=stop,
        )
    except RunStoppedError as exc:
        return exc.report  # resume=True continues later
```

`progress=` is called with each `Result`, for a progress bar.

## Notebooks

A report shows as a table when it is the last value of a cell. For anything
else, load the rows into a DataFrame:

```python
import pandas as pd

from email_merge_tool import mail_merge

report = mail_merge("invite.txt", "people.csv", sender="lab@example.org")
pd.DataFrame(report.rows())
```

`report.to_csv("results.csv")` and `report.to_json()` export the same rows.

## Test your own code

`DryRunTransport` collects messages and sends nothing, so a test can
check what would go out:

```python
from email_merge_tool import DryRunTransport, mail_merge


def test_invitations_name_the_person():
    outbox = DryRunTransport()
    people = [{"email": "ann@example.org", "first_name": "Ann"}]
    mail_merge("invite.txt", people, sender="lab@example.org", transport=outbox)
    assert "Dear Ann" in outbox.messages[0].get_content()
```

To see how your code handles failures, write a transport that fails on
purpose. Any object with `open`, `close` and `send` works:

```python
from email_merge_tool import PermanentSendError, mail_merge


class Scripted:
    """Raises the exception given for an address, and accepts the others."""

    def __init__(self, failures):
        self.failures = failures
        self.sent = []

    def open(self):
        pass

    def close(self):
        pass

    def send(self, message):
        if message["To"] in self.failures:
            raise self.failures[message["To"]]
        self.sent.append(message)


def test_a_refused_address_is_reported():
    transport = Scripted({"bo@example.org": PermanentSendError("no such user", smtp_code=550)})
    people = [{"email": "ann@example.org"}, {"email": "bo@example.org"}]
    report = mail_merge("news.txt", people, sender="lab@example.org", transport=transport, dry_run=False)
    assert [r.status for r in report.results] == ["sent", "failed"]
```

`PermanentSendError` fails one message, `UncertainSendError` marks it as
possibly delivered, and `FatalSendError` stops the run. For a test with
a real SMTP conversation, run [aiosmtpd](https://pypi.org/project/aiosmtpd/) on
`127.0.0.1` and connect with `SMTPConfig("127.0.0.1", port, "none")`.
