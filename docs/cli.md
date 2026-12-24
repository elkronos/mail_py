# Command line

```text
email-merge -t TEMPLATE [-t TEMPLATE ...] -d DATA [options]
```

Without `--send`, the command validates everything, prints the first message
of each template (`--preview N` for more), and optionally saves all of them with
`--output-dir`. With `--send`, it runs the same validation, asks you to type
`yes` (unless `--yes`), and then sends.

## Options

| Option | Meaning |
| --- | --- |
| `-t, --template FILE` | Template (`.txt`, `.html`, or `.md` with the `markdown` extra). `NAME=FILE` names it, as in `-t control=invite.txt`; the default name is the file name without its extension. Repeat it for experimental variants. The name is recorded in the send log's `variant` field and the assignments table. |
| `--html FILE` | HTML version of the matching `-t`. Give it once per `-t`, in the same order. |
| `-d, --data FILE` | Recipients: `.csv`, `.tsv`, `.xlsx` (with the `xlsx` extra) or `.json`. See [recipient data](guide/data.md). |
| `--encoding NAME` | Encoding of `--data`, such as `cp1252`. By default UTF-8, and Windows-1252 with a warning for a CSV file that isn't. |
| `--delimiter CHAR` | What separates the fields of a CSV `--data` file: one character, or `tab`. Detected by default. |
| `--sheet NAME` | Sheet of an Excel `--data` file (default: the first). |
| `--to-field COLUMN` | Address column (default `email`). |
| `--from ADDRESS` | Sender, e.g. `"Lab <lab@example.org>"`. Not needed if the template has `From:`, which replaces it (with a warning when they differ). |
| `--envelope-from ADDRESS` | Envelope sender (`MAIL FROM`), where bounces go, e.g. `bounces+{id}@example.org`. Placeholders are allowed. Also spelled `--return-path`. |
| `--list-unsubscribe VALUE` | `List-Unsubscribe` header: `https`, `http` or `mailto` URIs in angle brackets, separated by commas, e.g. `"<https://example.org/u?id={id}>"`. Placeholder values are percent-encoded, except a placeholder right after `<` or `<mailto:`. See [deliverability](guide/deliverability.md). |
| `--one-click` | Add the RFC 8058 `List-Unsubscribe-Post` header (needs an `https` URI). |
| `--header 'NAME: VALUE'` | Add a header to every message, such as `Feedback-ID` or an `X-` header. Placeholders are allowed. Repeatable. See [provider and custom headers](guide/templates.md#provider-and-custom-headers). |
| `--attach FILE` | Attach a file to every message. Repeatable. |
| `--attachment-field COLUMN` | Column with per-recipient file path(s), `;`-separated. Placeholders are allowed. |
| `--attachment-root DIR` | Folder those paths are read from and must stay in (default: the folder of `--data`). |
| `--allow-duplicates` | Permit an address on several rows. |
| `--allow-literal-braces` | Send brace text such as `{ name }` or `{{name}}` as written, without the placeholder-syntax check. See [coming from other tools](guide/templates.md#coming-from-other-tools). |
| `--max-size MB` | Largest message allowed, measured as sent, in MB of 1,000,000 bytes (default 25; `0` for no limit). A larger message fails validation, naming its attachments. |
| `--exclude FILE` | Addresses to skip: `.txt` (one per line), `.csv`, `.xlsx` or `.json`, or a `.jsonl` send log (its `sent` and `uncertain` addresses). Repeatable; every list applies, and the preview counts the rows each one skips. Every entry must be one valid address; see [reminder waves](guide/resume.md#reminder-waves). |
| `--exclude-field COLUMN` | Address column of `--exclude` and `--only-sent-in` `.csv`/`.json` files. By default the column named like `--to-field` in any letter case, or a file's only column. |
| `--exclude-status LIST` | The statuses an `--exclude` send log contributes, comma-separated: `sent`, `uncertain`, `failed`, `bounced` (default `sent,uncertain`). |
| `--strict-exclude` | Make an excluded address in a row's `Cc` or `Bcc` an error. By default it is left out of the message, with a warning naming the row. |
| `--where EXPR` | Send only to rows where `COLUMN=VALUE` (or `COLUMN!=VALUE`), ignoring letter case and surrounding spaces. Repeatable; every condition must hold. Rows left out get no result; see [choosing recipients](guide/data.md#choosing-recipients). |
| `--only-sent-in LOG` | Send only to addresses LOG records as `sent` or `uncertain`, such as the people the first wave reached; other rows are skipped as `not in the earlier wave`. Repeatable. |
| `--seed SEED` | Randomly assign templates, reproducibly. |
| `--strata COLUMN` | Stratify the assignment on this column. Repeatable. |
| `--weights 2,1` | Allocation ratio between templates, in their order (default equal). Numbers or fractions, such as `2,1` or `1/3,2/3`; only the ratio matters. |
| `--variant-field COLUMN` | Use a column naming each row's template, instead of `--seed`. |
| `--assignments FILE` | The assignment table (CSV), with its design record in `FILE.json`. If FILE exists, its arms are kept: its settings must match this run's, and people not in it are randomized as a new block and added. It is written after validation, on dry runs too. A new file is readable by you only; a symbolic link at FILE is replaced, not followed. |
| `--holdout-weight W` | With `--seed`, add a no-contact arm named `holdout` with weight W next to the templates' (`1` each unless `--weights` says otherwise). Its people are assigned and recorded in the table, and never sent anything. With it, `--seed` works with one template. |
| `--cluster-field COLUMN` | With `--seed`, randomize clusters (teams, households, classes) named in COLUMN instead of people: every row of a cluster gets the same arm, and the arms are balanced by clusters. The table gets a `cluster` column. |
| `--id-field COLUMN` | A participant id column. With `--seed` the id is the unit instead of the address, so rows with one id get one arm, and the table holds ids and no addresses. The id is written to every log record. |
| `--exclude-before-assignment` | With `--seed`, leave people whose every address `--exclude` lists out of the random assignment and the table, as for an eligibility screen. Without it they are assigned, and the table records them as `excluded` when a send skips them. |
| `--variants-from FILE` | Take each row's arm from this assignment table instead of `--seed`, for example to send a reminder that matches each arm. The table is only read, and every row must be in it. |
| `--variant-map ARM=TEMPLATE` | With `--variants-from`, send the table's arm ARM the template TEMPLATE (the template's file name without its suffix); `ARM=` sends that arm nothing in this run. Give one for every arm of the table. Repeatable. |
| `--send` | Send for real. Requires `--log FILE` or `--no-log`. |
| `-y, --yes` | Skip the confirmation prompt. |
| `--service NAME` | A [provider preset](guide/sending.md#providers): `gmail`, `outlook`, `office365`, `brevo`, `mailgun`, `mailgun-eu`, `postmark`, `sendgrid`, or `ses:REGION`. `--port` and `--security` replace the preset's. |
| `--host`, `--port`, `--security` | A custom SMTP server. `--security` is `ssl`, `starttls` (default) or `none`. The port defaults to 587, or 465 with `ssl` and 25 with `none`. |
| `--username` | SMTP login (default: the address in `--from`, or in the template's `From`). Sending services need their own. |
| `--no-auth` | Don't log in (for example, an internal relay). |
| `--password-file FILE` | Read the SMTP password from the first line of FILE. |
| `--password-command CMD` | Run this shell command and use the first line it prints as the password. |
| `--oauth2-token-command CMD` | Log in with the [OAuth2 token](guide/sending.md#oauth2-tokens) this shell command prints. It runs for every connection. |
| `--ca-file FILE` | Also trust the certificate authorities in this PEM file. |
| `--dkim-key FILE`, `--dkim-selector NAME`, `--dkim-domain DOMAIN` | [Sign messages](guide/sending.md#dkim-signatures) with this private key (needs the `dkim` extra). Used together. |
| `--timeout SECONDS` | How long to wait for the server to connect or answer (default 30). |
| `--retries N` | Tries after a temporary failure of one message (default 3). |
| `--check` | Connect, start TLS and log in, then stop. Needs no template or data. |
| `--test-to ADDRESS` | Send the first message of each template to ADDRESS only, marked `[TEST]`, and stop. Repeatable. See [Test first](#test-first). |
| `--smtp-debug` | Print the conversation with the server, without passwords and message contents. It shows addresses. |
| `--log FILE` | JSON Lines send log. Required with `--send`. If the file already records sent messages, the run is refused unless you add `--resume`. |
| `--no-log` | Send without a log. An interrupted run then cannot be resumed, and a repeated run is not refused. |
| `--resume` | Skip addresses the log records as `sent`, `uncertain` or `bounced`. Needs `--log`; the log must exist and belong to this mailing. |
| `--retry-bounced` | With `--resume`, send again to addresses the log records as `bounced` (unknown user or disabled mailbox). |
| `--limit N` | Attempt at most N messages this run. Failed, bounced and `uncertain` messages count, so a run never tries more than N. |
| `--daily-limit N` | Send to at most N recipients in any 24 hours, counting `To`, `Cc` and `Bcc` of the messages `--log` records in the last 24 hours. Rows that don't fit wait for a later run. Needs `--log`. |
| `--max-failures N` | Stop after N failed messages in a row (default 5; `0` never stops). Unknown or disabled addresses and full mailboxes don't count, with or without an enhanced status code (`5.1.1`, `5.2.2`, a plain `550 User unknown`). |
| `--rate PER_MIN` | Maximum send rate (default 20 per minute; `0` for no limit). |
| `--output-dir DIR` | Dry run: save every message as a `.eml` file. HTML messages also get an `.html` file for a browser, and `email-merge-index.html` lists them all. The `.eml` files an earlier dry run wrote to DIR are deleted first; other files are left alone. New files and a new DIR are readable by you only, and a symbolic link in place of a file stops the dry run. |
| `--preview N` | Print the first N messages (default: the first of each template). |
| `--config FILE` | [Settings file](#settings-file). |
| `-q, --quiet` | Print problems and totals, not each message. |
| `-v, --verbose` | Also print retries, and details of unexpected errors. |
| `--version` | Print the version and exit. |

The SMTP password comes from the `EMAIL_MERGE_PASSWORD` environment variable,
or an interactive prompt.

## Test first

Three steps before `--send`:

```bash
# 1. Read the messages: open outbox/email-merge-index.html in a browser
email-merge -t invite.txt -d people.csv --from me@example.org --output-dir outbox

# 2. Check the server and login; nothing is sent
email-merge --check --service gmail --username me@example.org

# 3. Send yourself the first message of each template
email-merge -t invite.txt -d people.csv --service gmail --from me@example.org --test-to me@example.org
```

A test message goes to the test address only: `Cc` and `Bcc` are left out, and
so is `List-Unsubscribe`, because its link would unsubscribe the real
recipient. Links in the body are still that person's, so don't click an
unsubscribe or survey link in a test. Tests are not written to the log.

## Passwords

The password comes from the first of these that is given: `--password-file`,
`--password-command`, the variable `EMAIL_MERGE_PASSWORD`, or a prompt. To set
the variable without leaving the password in your shell's history, have the
shell ask for it:

```bash
read -rs EMAIL_MERGE_PASSWORD && export EMAIL_MERGE_PASSWORD
```

```powershell
$env:EMAIL_MERGE_PASSWORD = [Net.NetworkCredential]::new("", (Read-Host "Password" -AsSecureString)).Password
```

A password file should be readable by you only (`chmod 600 FILE`); the run
warns when it isn't. Without a terminal, as under cron, a run with no password
stops before doing anything. Add `--yes` there too, since nobody can confirm.

## Settings file

Options you repeat can go in a file, given with `--config FILE` or saved as
`~/.config/email-merge/config.ini` (`%APPDATA%\email-merge\config.ini` on
Windows). `email-merge init DIR` writes one to start from.

```ini
[email-merge]
from = Lab <lab@example.org>
service = office365
password-command = pass show smtp
rate = 20
```

It accepts these option names, without the dashes: `from`, `envelope-from`,
`service`, `host`, `port`, `security`, `username`, `no-auth`,
`password-file`, `password-command`, `oauth2-token-command`, `ca-file`,
`dkim-selector`, `dkim-domain`, `dkim-key`, `timeout`, `retries`, `rate`,
`daily-limit`, `max-failures` and `max-size`. Everything that decides who gets
mail stays on the command line, and a password in the file is an error.
Options on the command line win; a `--service` or `--host` there also turns
off the file's other server and login settings. File paths in it are relative
to the settings file. The run prints which file it used.

## Command: report

`email-merge report LOG` lists each person in a send log with their latest
status, and totals.

```bash
email-merge report log.jsonl --status failed,bounced -o problems.csv
```

| Argument | Meaning |
| --- | --- |
| `LOG` | Send log of an earlier run. |
| `-o, --output FILE` | Write the table to this CSV file, which opens in Excel. |
| `--status LIST` | Only these statuses, comma-separated. |

Someone who was sent the message stays `sent` when a later attempt failed.

## Command: init

`email-merge init DIR` writes a sample template, recipient file and settings
file to a folder. It never replaces a file.

## Command: pseudonymize

`email-merge pseudonymize FILE -o COPY --key-file KEY` copies a send log or
assignment table with a pseudonym in place of every address, for sharing or
archiving. Use one key for files that should still be joined. See
[Privacy](guide/privacy.md#sharing-files).

| Argument | Meaning |
| --- | --- |
| `FILE` | Send log (`.jsonl`) or assignment table (`.csv`). |
| `-o, --output FILE` | The copy. It must not exist yet. |
| `--key-file KEY` | File with the secret key, created with a random key if it is missing. |

## Command: erase

`email-merge erase PERSON FILE ...` removes one person's records from send
logs and assignment tables, by address or participant id. It asks first;
`-y, --yes` skips the question. See [Privacy](guide/privacy.md#erasing-a-person).

## Command: bounces

```bash
email-merge bounces bounce-mail/ --log invite.jsonl -o bounced.txt
```

It reads bounce messages and adds the addresses whose mailboxes don't exist or
are disabled to a list for `--exclude`. See
[bounces that arrive by email](guide/resume.md#bounces-that-arrive-by-email).

| Option | Meaning |
| --- | --- |
| `PATH ...` | `.eml` files, mbox files, or folders of messages. |
| `-o, --output FILE` | Add the addresses that are not in this `.txt` list yet. Without it they are printed. |
| `--log LOG` | Keep only addresses LOG records as `sent` or `uncertain`. Repeatable. |

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success (a dry run, or every message sent) |
| 1 | Some messages failed, bounced or are `uncertain`, or you declined the confirmation |
| 2 | Validation, template or connection error (nothing was sent by this invocation, or it stopped early; it prints how far it got, and the log has the details) |
| 3 | Unexpected error, a defect in this program; add `--verbose` for the details |
| 129 | Stopped by SIGHUP (the terminal closed) after the message in flight; re-run with `--resume` |
| 130 | Stopped with Ctrl-C (SIGINT, or Ctrl-Break on Windows); re-run with `--resume` |
| 143 | Stopped by SIGTERM (`kill`, a service manager) after the message in flight; re-run with `--resume` |

## Stopping a run

Press Ctrl-C once while a run sends, or send it SIGTERM, and it stops after
the message in flight: that message finishes, its outcome is logged, and the
command prints how far it got and the command that continues, the same one
with `--resume`. A second Ctrl-C stops at once; the message being sent is
then logged as `failed` if nothing went out to its `To` address, or as
`uncertain` otherwise.

## Recipes

```bash
# Preview five messages and save all of them for inspection
email-merge -t invite.txt -d people.csv --from me@example.org --preview 5 --output-dir outbox

# Send through Gmail, logging, 450 per day
email-merge -t invite.txt -d people.csv --from me@gmail.com --service gmail \
    --send --log invite.jsonl --limit 450      # add --resume from the second day on

# Institutional relay on port 25 without a login; the relay must offer STARTTLS
email-merge -t invite.txt -d people.csv --from me@example.edu --host smtp.example.edu --port 25 --no-auth \
    --send --log invite.jsonl

# A relay on a network you trust that offers no TLS (port 25 by default; nothing is encrypted)
email-merge -t invite.txt -d people.csv --from me@example.edu --host relay.lab.local --security none --no-auth \
    --send --log invite.jsonl

# Two-arm experiment stratified by department, 2:1 allocation
email-merge -t long.txt -t short.txt -d panel.csv --from me@example.edu \
    --seed 7 --strata department --weights 2,1 --assignments assign.csv

# Two templates that share a file name, named on the command line
email-merge -t formal=en/invite.txt -t casual=de/invite.txt -d panel.csv --from me@example.edu --seed 7

# Only the people who gave express consent (name the values that allow contact)
email-merge -t news.txt -d members.csv --from me@example.edu --where consent=express --send --log news.jsonl

# Reminder to the people the first wave reached, except those who responded
email-merge -t reminder.txt -d panel.csv --from me@example.edu --only-sent-in invite.jsonl --exclude responded.txt \
    --send --log reminder1.jsonl

# Reminder to non-responders who have not opted out, with a certificate attached per person
email-merge -t reminder.txt -d panel.csv --from me@example.edu --exclude responded.txt --exclude optouts.txt \
    --attachment-field certificate_path
```

### Scheduled runs

A mailing larger than the daily limit can continue every day until everyone
has it. Do the first run by hand, then schedule the same command with
`--resume`. It needs `--yes` and a password source, because nobody is there to
answer.

With cron, at 08:05 every day (`crontab -e`):

```text
5 8 * * * cd /home/me/mailing && /home/me/mail/bin/email-merge -t invite.txt -d people.csv --config mail.ini --daily-limit 450 --log invite.jsonl --resume --send --yes >> run.txt 2>&1
```

With Task Scheduler, save this as `run.cmd` in the mailing's folder:

```bat
cd /d C:\Users\me\mailing
C:\Users\me\mail\Scripts\email-merge.exe -t invite.txt -d people.csv --config mail.ini --daily-limit 450 --log invite.jsonl --resume --send --yes >> run.txt 2>&1
```

and schedule it from the Command Prompt:

```bat
schtasks /create /tn "Invite mailing" /tr C:\Users\me\mailing\run.cmd /sc daily /st 08:05
```

`mail.ini` is a [settings file](#settings-file) that names the server, the
sender and a `password-file`. When everyone has the message, the run sends
nothing and exits with code 0; remove the schedule then.
