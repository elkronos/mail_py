# Getting started

## Install

Python 3.10 or newer is required. There are no other dependencies. A virtual
environment keeps the tool apart from your other Python packages.

On Linux and macOS:

```bash
python3 -m venv mail
source mail/bin/activate
pip install https://github.com/elkronos/mail_py/archive/refs/heads/main.zip
email-merge --version
```

On Windows, in PowerShell:

```powershell
py -m venv mail
mail\Scripts\Activate.ps1
pip install https://github.com/elkronos/mail_py/archive/refs/heads/main.zip
email-merge --version
```

If PowerShell refuses to run `Activate.ps1`, use the Command Prompt and
`mail\Scripts\activate.bat`, or skip activation and call
`mail\Scripts\email-merge.exe` directly.

The address ends in `.zip`, so Git is not needed. Activate the environment
again in each new terminal. If `email-merge` is not found,
`python -m email_merge_tool` runs the same program.

!!! tip "Commands on Windows"
    The examples in these pages use `\` to continue a command on the next
    line. In PowerShell write a backtick (`` ` ``) there, in the Command Prompt
    a `^`, or put the command on one line. Quote values with double quotes.
    A `%` in a Command Prompt batch file is written `%%`.

## Five-minute dry run

1. Create a **template**, `invite.txt`. The optional header block at the top
   ends with a blank line:

    ```text
    Subject: See you on {date}, {first_name}!
    Reply-To: events@example.org

    Dear {first_name},

    You're invited to our open house on {date}.
    ```

2. Create the **data**, `people.csv`. Each `{placeholder}` needs a column, and
   the address column is called `email` by default:

    ```text
    email,first_name,date
    ann@example.org,Ann,12 March
    bo@example.org,Bo,12 March
    ```

3. Run a **dry run**. This is the default, so nothing is sent:

    ```bash
    email-merge -t invite.txt -d people.csv --from "Events <events@example.org>"
    ```

    You'll see the first message exactly as it would be sent:

    ```text
    ------------------------------------------------------------------------
    From: Events <events@example.org>
    To: ann@example.org
    Reply-To: events@example.org
    Subject: See you on 12 March, Ann!

    Dear Ann,

    You're invited to our open house on 12 March.

    Dry run: 2 message(s) ready. Nothing was sent; add --send to deliver.
    ```

    Add `--output-dir outbox` to save every message, then open
    `outbox/email-merge-index.html` in a browser to read them all.

4. **Send** once the preview looks right:

    ```bash
    email-merge -t invite.txt -d people.csv --from you@gmail.com --service gmail --send --log sent.jsonl
    ```

    You'll be asked for the password, then to confirm with `yes`. To send
    yourself a copy first, see [Test first](cli.md#test-first); to run without
    typing the password, see [Passwords](cli.md#passwords). Messages go out at up to 20 per
    minute by default (`--rate`).

!!! warning "Gmail and Microsoft accounts"
    Gmail only accepts an **app password** for SMTP, not your normal password.
    Microsoft is ending password logins for SMTP. See [Sending safely](guide/sending.md).

## The same thing in Python

```python
from email_merge_tool import load_template, mail_merge

report = mail_merge(load_template("invite.txt"), "people.csv",
                    sender="Events <events@example.org>")   # dry_run=True by default
print(report.summary())            # "dry_run: 2"
print(report.messages[0])          # the full MIME message
```

Next: the [first walkthrough](tutorials/first-merge.md) covers validation errors,
sending, and resuming.
