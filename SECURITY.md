# Security policy

## Supported versions

Security fixes go into the newest release. Until the first release on PyPI,
that is the `main` branch.

## Reporting a vulnerability

Report it privately through GitHub: on the repository's Security tab, choose
"Report a vulnerability", or open
<https://github.com/elkronos/mail_py/security/advisories/new>. Do not report it
in a public issue, pull request or discussion.

Include:

- the version (`email-merge --version`) or commit, your Python version and
  operating system;
- the steps to reproduce it, with made-up data: addresses at `example.org`,
  and no real names, passwords or message bodies;
- the impact: what an attacker gains, or what recipients receive that they
  should not.

The maintainer acknowledges reports within 7 days and follows up in the
private advisory.

## Scope

Reports in these areas are in scope:

- header injection through template or data values;
- HTML escaping of merged values in HTML bodies;
- TLS and STARTTLS: certificate and host name checks, and downgrades;
- password handling: the `EMAIL_MERGE_PASSWORD` variable, the prompt, and a
  password that ends up in a log, a file or the terminal;
- personal data written to disk: send logs, assignment tables and the `.eml`
  files of dry runs;
- attachment paths taken from recipient data;
- duplicate sends, where a resume, retry or reconnect mails someone twice;
- spreadsheet formulas in exported tables (CSV injection).

Out of scope: spam filtering and deliverability, the sending limits of email
providers, and bugs in SMTP servers.
