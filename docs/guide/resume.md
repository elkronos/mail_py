# Resume, limits and reminders

## The send log

With `log_path=` (`--log`), every message a real send tries gets one JSON
line: `timestamp`, `to`, `status` (`sent`, `failed`, `bounced` or
`uncertain`), `variant`, `message_id`, `detail`, `smtp_code`,
`enhanced_status`, `seed`, `run_id`, `cc` and `bcc`. `smtp_code` and
`enhanced_status` hold the server's reply behind a failure or bounce, such as
`550` and `"5.1.1"`, and are `null` otherwise. `cc` and `bcc` list the
message's `Cc` and `Bcc` addresses, and `accepted` lists the recipients the
server took (it is left out when that is unknown, as for `uncertain`): after
a refused `To`, it shows which `Cc` or `Bcc` got the message anyway.
`variant` is the name of the template the message was made from, with one
template or several (`-t NAME=FILE` and `load_template(..., name=...)` set
it; by default it is the file name without its extension). With
`id_field=` (`--id-field`), each line also has the row's participant `id`.

Each run that sends starts with a `run` line and ends with a `run_end` line,
both with the run's `run_id`. The `run` line records what decides who gets
which message: the package version, a SHA-256 fingerprint of each template
and of the data, the size and fingerprint of the exclusion list, the sender,
the server, and the options (`seed`, `strata`, `weights`, `limit`, `resume`
and the like); never a password or the command line. `run_end` counts the
results by status and the skipped rows by reason, and says what stopped the
run, if anything. On resume, the preview warns when a template differs from
the one the last run used.

Skipped rows get no line of their own; `run_end` counts them. When a resume
finds nothing left to send, it doesn't connect to the server or write to the
log, and the command line says `Nothing to send` with the reasons, before
asking for a password. Dry runs don't write to the log.

Before each message goes out, the log gets a `sending` line (`"type":
"sending"`, with `to`, `variant` and `message_id`), and the outcome line
follows once the server has answered. Every line is `fsync`-ed as it is
written. If the run is killed or the machine loses power in between, the
`sending` line has no outcome, and the message may have arrived: resume
skips that address ("may have been sent when an earlier run stopped") and
logs it as `uncertain`. Readers that look only at lines with a
`status` (or without a `type`) see the same records as before. Each message
costs two writes to disk, which only shows on a fast local relay with
`--rate 0`.

If writing to the log fails (a full disk, say), the run stops: before a send,
nothing is sent to that person; after it, the `sending` line already makes
resume treat the person as `uncertain`. When you press Ctrl-C, the message
being sent is logged as `failed` only if nothing went out to its `To` address;
otherwise it is `uncertain`.

The log names everyone you mailed, so a new log is created readable by you
only (mode `0600` on Linux and macOS, in a new folder with mode `0700`), and a
log path that is a symbolic link is refused. The dry run's `.eml` files and
the assignment table are created the same way. On Windows the folder's
permissions decide who can read them.

A crash can cut the last line short. The next run that sends repairs it once
it holds the log: when the line names a recipient, that address is logged as
`uncertain` in its place, since the message may have gone out. A damaged line
in the middle of the log that names an address counts as `uncertain` too, and
the preview warns about it. A damaged line that names nobody stops the run
with its line number; check who was sent the message around it before you
remove it.

**Use one log file per mailing.** The log records *who has received this
mailing*. Reusing it for a different mailing would skip everyone from the
first one.

A send that names a log which already records sent messages is refused
unless you add `--resume` (`resume=True`), so repeating a command with the
same log file cannot email everyone a second time. The preview prints the
log's full path and says whether it is a new file, which shows when a
relative path points somewhere unexpected.

`--resume` checks the log too. A log that doesn't exist is an error (a
mistyped name would otherwise skip nobody), and so is a log whose addresses
are all missing from the recipient data (probably another mailing's log).
While a run sends, it holds a lock on the log, so a second run with the same
log stops with an error instead of emailing the same people.

## Resume

```bash
email-merge ... --send --log invite.jsonl --resume
```

Recipients with a `sent` or `uncertain` line are skipped, and `failed` ones
are tried again. Addresses with a `bounced` line are skipped too: mailing a
mailbox that doesn't exist again harms the sender's reputation. Add
`--retry-bounced` (`retry_bounced=True`) to send to them anyway, for example
after the recipients' server was fixed.
Matching is by (normalized) **address**, not by row number, so resume stays
correct even if you've sorted, filtered or appended to the CSV in the
meantime. Tools that resume "from row N" can silently skip or repeat people
when the file changes. An experiment keeps everyone's arm across such changes
only with its assignments table (`--assignments`), which a resumed run reuses;
see [freezing the assignment](experiments.md#freezing-the-assignment).

Rows a run skips, because the log records them or an exclusion list names
them, are not validated or rendered: a certificate deleted after its message
went out, or an empty cell in an excluded row, does not stop the run. Every
row is still checked for a duplicate address.

With `--allow-duplicates` (`allow_duplicates=True`), one address can have
several rows, such as one message per course. Each log line then carries a
`row_key`, a fingerprint of the row's contents, and resume skips only the
rows the log records, so a run that stopped after Ann's Biology message sends
her Chemistry one next time. Sorting or adding rows keeps the keys. If a row
the log records was edited or removed since, its key matches nothing, and
resume skips every row of that address with a warning, so check them.

A message is logged `uncertain` when the connection drops, the reply is
garbled, or you press Ctrl-C after its content was sent but before the server
confirmed it. The server may have delivered it,
so it is not retried and `--resume` skips it. Check those recipients yourself,
for example in your provider's Sent folder.

A message is logged `bounced` when the server refuses the recipient's
mailbox for good: enhanced status `5.1.1`, `5.1.2`, `5.1.3`, `5.1.6` or
`5.1.10` (an unknown, invalid or moved address), `5.2.1` (a disabled
mailbox), or a `550` reply without an enhanced status, or with `5.1.0`, that
says the user is unknown. Other permanent refusals, such as a full mailbox
(`5.2.2`), a policy or spam refusal (`5.7.x`) or an account limit that
borrows a `5.1.x` code (Microsoft's `5.1.90`), are `failed`, and resume tries
them again. Resume checks `bounced` lines written by earlier versions with
the same rule, and those that no longer qualify, such as `5.1.90`, are tried
again, with a warning in the preview. Bounces reported
later by email (after the server accepted the message) never reach the log;
collect them [from the mailbox](#bounces-that-arrive-by-email).

### What resume guarantees

With a send log and `--resume`, and one run per log at a time (the lock sees
to that), nobody in `To` is sent the same mailing twice by this tool. Each
message is recorded on disk as being sent before it goes out, so after a
crash, a `kill -9` or a power loss, resume treats it as `uncertain` and skips
it. The limits:

- An `uncertain` message may not have arrived. Check those recipients
  yourself, for example in your provider's Sent folder.
- When the server refuses a row's `To` but takes its `Cc` or `Bcc`, resume
  sends the row again, so the `Cc` and `Bcc` get a second copy. The preview
  warns before it happens.
- Runs without a log (`--no-log`), runs with another log file, and one person
  on two addresses are not covered.

## Bounces that arrive by email

Many servers accept a message first and report an unknown mailbox later, in a
bounce message to the [envelope sender](sending.md#bounce-address-envelope-sender).
Save those messages as `.eml` files in a folder, or export the mailbox as an
mbox file (Thunderbird and Google Takeout write one), and collect the
addresses:

```bash
email-merge bounces bounce-mail/ --log invite.jsonl -o bounced.txt
email-merge -t reminder.txt -d panel.csv --exclude bounced.txt --send --log reminder1.jsonl
```

Only mailboxes refused for good are listed, by the same rule as the log's
`bounced` status. Full mailboxes, spam refusals and delays are counted and
left out. Running it again adds the new addresses only, and lines you wrote
in the file are kept. Anyone can send a forged bounce, so pass `--log`: an
address the log doesn't record as sent is then ignored.

It reads standard bounce messages (RFC 3464). A server that answers with
plain text only is passed over, so look through what is left in the mailbox.
In Python, `read_bounces(path)` returns every reported recipient with its
status and the `Message-ID` of the message that bounced.

## Limits (daily quotas)

```bash
email-merge ... --send --log big.jsonl --limit 450            # day 1
email-merge ... --send --log big.jsonl --limit 450 --resume   # each later day
```

This tries at most 450 messages a run, and the rest are skipped (`limit
reached`). Every attempt counts, including messages that fail, bounce or are
logged `uncertain`, so a run never tries more than 450.

Providers count recipients over a rolling 24 hours, `Cc` and `Bcc` included,
and runs don't always start at the same time. `--daily-limit N`
(`daily_limit=` in Python) counts that way: it adds up the `To`, `Cc` and
`Bcc` addresses of every message the log records as sent or `uncertain` in
the last 24 hours, and this run sends only the rows that fit in what is
left. The first row that doesn't fit, and every row after it, wait for a
later run (`daily limit reached`), and the preview says how many. It counts
this log only, so messages sent from the same account by other mailings or
by hand aren't included; set it below the provider's limit. It needs
`--log`. To work through a long list, run the same command with `--resume`
every few hours from cron or Task Scheduler:

```bash
email-merge ... --send --yes --log big.jsonl --daily-limit 450 --resume
```

If the provider's own daily limit runs out first, its refusal (such as
Gmail's `550 5.4.5 Daily user sending limit exceeded`) stops the run at once.
The message that met it is logged as `failed`, and the next day's `--resume`
sends it along with the rest.

## Reminder waves

Multiple contacts reliably increase survey response (Dillman et al., 2014).
To remind only non-responders:

```bash
email-merge -t reminder.txt -d panel.csv --exclude responded.txt --send --log reminder1.jsonl
```

`--exclude` accepts a `.txt` file with one address per line, a `.csv`,
`.xlsx` or `.json` file with an address column, or a `.jsonl` send log. In a `.txt`
file, blank lines, `#` comment lines, trailing `# comments`, and trailing
commas or semicolons left by spreadsheet exports are ignored. Every other
entry must be one valid address: a line such as `ann@example.org,
responded` stops the run with its line number, because an entry that
matches nobody would exclude nobody.

In a `.csv` or `.json` file, the address column is the one named like
`--to-field` (`email`), in any letter case, or the only column of the file.
Otherwise name it with `--exclude-field COLUMN` (`exclude_field=`); the
error lists the file's columns. A column found by its letter case gets a
warning, so you can see which one was read.

A send log excludes the addresses it records as `sent` or `uncertain`, the
same ones `--resume` skips; a message whose outcome was never logged counts
as `uncertain`. `--exclude-status` (`exclude_statuses=`) picks other
statuses, for example the addresses that bounced in another mailing:

```bash
email-merge -t news.txt -d members.csv --exclude spring.jsonl --exclude-status bounced ...
```

Give `--exclude` once per list; every list applies. Also honor opt-outs:
keep a suppression list of people who unsubscribed or asked not to be
contacted, and pass it on every mailing:

```bash
email-merge -t reminder.txt -d panel.csv --exclude optouts.txt --exclude responded.csv \
    --send --log reminder1.jsonl
```

Each skipped row names the list that excluded it, and the preview and the
end of the run count them per list:

```text
Skipped: 12 excluded (optouts.txt), 40 excluded (responded.csv)
```

An address on several lists counts for the first one given. A list that is
empty, or holds nobody in the recipient data, gets a warning naming it.

Exclusion lists cover `Cc` and `Bcc` too: an excluded address is left out of
a row's `Cc` or `Bcc` header and is not sent a copy, and a warning names the
row. `--strict-exclude` makes it an error, for a mailing where a copy to an
excluded person means the data is wrong.

In Python, `exclude=` takes one source or a list of them: file paths,
DataFrames, lists, addresses and records (dicts), as in
`exclude=["optouts.txt", "responded.csv"]`. A string that ends in `.txt`,
`.csv`, `.json` or `.jsonl`, or names an existing file, is read as a file,
never as an address. `MergeReport.skip_counts()` gives the same counts as a
dict. Use a *new* log for each wave.

A reminder often goes only to the people the first wave reached.
`--only-sent-in LOG` (`include=` in Python) sends to the addresses that log
records as `sent` or `uncertain`, and skips every other row as `not in the
earlier wave`:

```bash
email-merge -t reminder.txt -d panel.csv --only-sent-in invite.jsonl --exclude responded.txt \
    --send --log reminder1.jsonl
```

It is repeatable, and `include=` takes the same kinds of lists as
`exclude=`. An include list that records nobody, or nobody in the recipient
data (probably another mailing's log), stops the run.
