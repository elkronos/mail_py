# Privacy

Recipient files, logs and previews hold personal data. This page lists what
the tool writes, who can read it, and how to share or delete it.

The tool sends data to your mail server and nowhere else.

## What is written

| Output | Personal data in it | Written when |
| --- | --- | --- |
| Send log (`--log`) | Address, `Cc` and `Bcc` addresses, participant id, template, time, outcome, and the server's reply. The first record of a run has your sender address, the path of the data file and its hash. No message text. | You send with `--log`. Every message adds records at once. |
| Assignment table (`--assignments`) and its `.json` record | Address or participant id, cluster, strata, template and contact status | With `--seed`, in dry runs too |
| `--output-dir` files | Whole messages, every merged value and attachment included | Dry runs only |
| Exclusion list of `email-merge bounces -o` | Addresses and why they bounced | When you run it |
| Screen output | Addresses, and the messages of the preview | Every run. Schedulers and shells may keep it. |

New files are readable by you only, and so are new folders (modes `0600` and
`0700` on Linux and macOS; on Windows they take the folder's permissions).
Files that exist keep their permissions. Data files, templates and copies in
your backups are outside the tool's control.

## Keep less

- Leave columns out of the data file that no template, stratum or filter uses.
- Use `--id-field` with a study id, so the assignment table holds the id
  instead of the address.
- Delete the `--output-dir` folder after checking the messages.
- Keep a log for as long as you may resume the mailing, exclude its
  recipients from another one, or have to show who was contacted. Then delete
  it, or keep only a pseudonymized copy.

Deleting a file does not remove it from backups, synced folders or version
control. Keep outputs out of Git: add them to `.gitignore`.

## Sharing files

```bash
email-merge pseudonymize log.jsonl -o shared-log.jsonl --key-file project.key
email-merge pseudonymize assignments.csv -o shared-table.csv --key-file project.key
```

Each address becomes a keyed hash (HMAC-SHA256), such as
`p3f2a...@pseudonym.invalid`. The same address and key give the same
pseudonym, so the two files can still be joined. A plain hash would not be
enough, because anyone can hash a list of addresses and compare.

The copies are still personal data under the GDPR for whoever can get the
key, and other columns can identify someone in a small group. Check them.
Participant ids, clusters and strata are copied as they are. Deleting the key
ends the link to the addresses.

In Python, use `pseudonymize_file()`, and `pseudonym()` for your own
data with the same key.

## Erasing a person

When someone asks for their data to be deleted:

1. Remove them from the recipient file.
2. Remove their records from the logs and tables:

    ```bash
    email-merge erase ann@example.org log.jsonl assignments.csv
    ```

3. Delete previews, exports and copies that hold them, and tell anyone you
   shared the files with.

Where another person's record names them, for example as a `Cc`, the address
becomes `erased@erased.invalid`. Erase by address and by participant id if you
use both.

A log without the person's record no longer stops a later run from
mailing them. If they also asked for no more mail, keep their address on an
exclusion list (`--exclude`): keeping it for that purpose alone is the usual
practice, and your data protection officer can confirm it for your case.

Before erasing someone from an experiment's assignment table, record how many
people were assigned to each arm, because you need that count to report the
experiment.
