# Recipient data

## Accepted sources

| Source | Notes |
| --- | --- |
| `.csv` file | First row is the header. UTF-8, with or without a BOM (Excel's "CSV UTF-8" works). Blank lines are skipped. Quoting is strict: an unbalanced double quote is an error that names the line, instead of silently merging the rows below it into one cell. |
| `.json` file | A top-level array of objects: `[{"email": "...", ...}, ...]`. Nested objects or arrays are rejected. |
| bytes, or an open file | The contents of a `.csv` or `.json` file, such as an upload from a web form, read once. Text or binary mode both work. Read as CSV or JSON by the file's name when it ends in `.csv` or `.json`, otherwise as JSON when the content starts with `[` and as CSV otherwise; `format="csv"` or `format="json"` says which. CSV gets the same strict checks as a file, and errors name the file, or "uploaded data" for bytes. |
| list of dicts | e.g. rows you built in Python. |
| pandas `DataFrame` | Converted with `to_dict("records")`. `NaN` becomes an empty string. |

File extensions are case-insensitive. All values become strings, and missing
or `null` values become `""`. Column names have surrounding spaces removed.

If your file isn't UTF-8 (for example, an older Excel export in Windows-1252),
pass `load_recipients(path, encoding="cp1252")`, or better, re-save it as
UTF-8. A file whose name does not end in `.csv` or `.json`, such as an export
called `report.txt`, loads with `format="csv"` (or `"json"`).

An open file can be read only once, so to preview and then send from an
upload, load it once and pass the list to both runs:

```python
import io

from email_merge_tool import load_recipients, mail_merge

upload = io.BytesIO(b"email,first_name\nann@example.org,Ann\n")  # e.g. request.files["data"]
people = load_recipients(upload)
preview = mail_merge("invite.txt", people, sender="Lab <lab@example.org>")
```

A string with a line break is taken for CSV text rather than a file name, and
`load_recipients` says to pass `io.StringIO(text)` or the bytes instead.

## What validation checks

Before any message is built or sent, every row is checked:

| Check | Severity |
| --- | --- |
| The address column exists | error |
| Every placeholder in every template (and the unsubscribe header, strata and variant columns) is a column | error, with a "did you mean" suggestion |
| Each address is present and syntactically valid | error |
| No address appears twice (case-insensitive, display names ignored) | error, unless `allow_duplicates=True` |
| Attachment files exist | error |
| Every message can be written out exactly as it will be sent | error |
| Every message's `From` is exactly one valid address, and its `Subject` is not blank once filled in | error |
| A template's `From` replaces a different `sender=` (`--from`) | warning |
| Rows with an unquoted comma have more cells than the header | error when loading |
| An unbalanced double quote, a line break inside a column name, or a cell with a line that looks like another recipient's row (commas without spaces after them, and an address as one field) | error when loading |
| A placeholder's value is empty | warning |

Errors raise `DataError`. Its `.issues` attribute lists every problem, not
just the first, so you can fix them all in one pass.

Rows the run skips (an exclusion list names them, or the send log records
them on resume) are checked for duplicate addresses only, and an empty or
invalid address there is a warning. Error and warning row numbers are the
rows of the data file.

!!! note "What address validation can and can't do"
    The check is **syntactic**. The value is parsed the way the message's
    `To` header will be, and must contain exactly one mailbox with a dotted
    domain and nothing else. It catches the typos that matter in practice
    (`ann@gmail`, `ann gmail.com`, `ann@gmail,com`), and it rejects values
    whose message would reach a different address than the one written:
    trailing text (`ann@x.org extra`), an unquoted comma in a name
    (`Lee, Ann <ann@x.org>`; write `"Lee, Ann" <ann@x.org>`) and group
    syntax. Non-ASCII characters before the `@` are rejected because sending
    them needs SMTPUTF8. The part after the `@` must be a domain name made of
    letters, digits and hyphens, so `ann@x.org|2024` and `'ann@x.org'` (Excel's
    text prefix) are rejected, as are invisible characters such as a
    zero-width space and control characters such as ESC or U+0085. It can't tell whether a mailbox exists. Only delivery (and bounces) can,
    and "verifying" addresses by probing mail servers is unreliable and
    frowned upon by providers.

## Choosing recipients

`--where COLUMN=VALUE` (`where=` in Python) sends only to the rows whose
cell equals VALUE, and `--where COLUMN!=VALUE` to the other rows. The
comparison ignores letter case and spaces around the cell, and a missing
cell counts as empty. Repeat `--where` to require several conditions:

```bash
email-merge -t invite.txt -d panel.csv --from lab@example.org --where dept=Biology --where wave=2
```

Rows left out get no result: the preview prints `Left out by --where
dept=Biology, wave=2: 40 row(s)`, and `MergeReport.filtered` counts them.
They are not validated, except that an address may still appear only once
in the data (unless `--allow-duplicates`), so a row left out cannot hide a
second row for the same person. For each condition, a warning lists the
values the column holds and how many rows each kept or left out, so a value
spelled another way (`Bio`, `biology `) shows up before anything is sent.

In Python, `where=` also takes a function that gets each row as a dict and
keeps it when it returns true:

```python
from email_merge_tool import mail_merge


def recent(row):
    return row["joined"] >= "2024-01-01"


report = mail_merge("invite.txt", "panel.csv", sender="lab@example.org", where=recent)
```

Rows left out are not randomized, so with `--seed` a different `--where`
gives a different assignment. Use the same `--where` on every run of a
mailing, `--resume` included.

## Consent records

Keep each person's consent in the data, for example a `consent` column with
the basis (`express`, `implied`, `withdrawn`) and a `consent_date` column,
and send only to rows that allow it:

```bash
email-merge -t news.txt -d members.csv --from lab@example.org --where consent=express \
    --send --log news.jsonl
```

Name the values that allow contact; do not filter out the ones that
withdraw it. `--where consent!=withdrawn` keeps every row whose cell is
empty, missing or written another way (`Withdrawn 2024-03`, `opt-out`) and
mails those people. The warning that lists the column's values shows what
each condition kept. Rules that depend on dates, such as implied consent
that lapses after two years, need a `where=` function in Python. Keep the
data file and the send logs: together they record who was contacted and on
what basis. Opt-outs belong in a suppression list too (see
[deliverability](deliverability.md)). This is not legal advice; the rules
depend on where you and the recipients are.

## Address normalization

For de-duplication, exclusion lists and resume, addresses are compared after
removing any display name and lower-casing, using the same parser as the
outgoing message, so the key is always the mailbox the message reaches: `"Ann Lee" <Ann.Lee@Example.org>`
matches `ann.lee@example.org`. The email standard technically allows
case-sensitive local parts, but no mainstream provider uses them, and treating
two spellings as two people risks the worse error, a duplicate send.

Plus-addressing (`ann+news@`) and Gmail dots are **not** folded, because
these can be genuinely different mailboxes on other providers.
