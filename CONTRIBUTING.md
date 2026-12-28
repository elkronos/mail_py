# Contributing

## Setup

Python 3.10 or newer. In a clone of the repository:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,docs]"
```

On Windows, in PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev,docs]"
```

The `dev` extra pins ruff and mypy to the versions CI runs, so formatting and
type checks give the same answer on every machine.

## Checks

CI runs all of these:

```bash
pytest                           # a warning, such as an unclosed file, fails the test
pytest --cov=email_merge_tool    # fails below 90% branch coverage (fail_under in pyproject.toml)
ruff check . && ruff format --check .
mypy                             # strict, settings in pyproject.toml
for target in examples/*/ examples/*.py; do case $target in */__pycache__/) continue ;; esac; mypy "$target"; done
mkdocs build --strict
```

The examples are type-checked one directory at a time because several of them
have a `run.py`.

## Tests

Every change in behavior comes with a test that fails without it. The suite
has three harnesses:

- `tests/conftest.py`: `FakeSMTP` replaces `smtplib.SMTP` (the `fake_smtp`
  fixture) and records what would have been sent, for unit tests of the send
  loop.
- `tests/test_smtp_integration.py`: a real SMTP server (aiosmtpd) on
  localhost, with STARTTLS and implicit TLS from a test certificate authority
  (trustme). Its `serve` fixture scripts the server's replies command by
  command. Use it for anything that depends on what goes over the wire.
- `tests/test_docs.py`: Python blocks in the docs import real names and pass
  real keyword arguments, `email-merge` command lines use existing options,
  every option is in `docs/cli.md`, and every `--8<--` include points to a
  file.

To watch a real send without mailing anyone, start aiosmtpd, which prints each
message it receives, and send to it from another terminal:

```bash
python -m aiosmtpd -n            # listens on localhost:8025
email-merge -t examples/01_quickstart/invite.txt -d examples/01_quickstart/people.csv \
    --from me@example.org --host localhost --port 8025 --security none --no-auth --send --no-log --yes
```

## Personal data

Examples, tests and docs use made-up people at example.org, example.com,
example.net (RFC 2606), example.edu or a name ending in `.example`. Never
commit a real address, name, password or message body.

The examples run as dry runs and write their output (`outbox*/`,
`assignments.csv`) next to themselves. Git ignores those files, and send logs
(`*.jsonl`), because a real run puts personal data in them. To try an example
as a real send to yourself, copy it outside the repository first.

## Documentation

Pages are Markdown under `docs/`, built with MkDocs and Material for MkDocs. A
new page goes in the `nav` of `mkdocs.yml`; `mkdocs build --strict` fails on a
page missing from it, a dead link or a dead anchor. Pages include files from
the repository with `--8<-- "path"` lines. ruff does not format Markdown, so it
cannot rewrite those markers.

Material for MkDocs reaches the end of its maintenance on 2027-05-05. The
`docs` extra stays on `mkdocs-material<10` until then, and a trial build with
Zensical, its successor, is planned before that date.

Every command-line option has a row in `docs/cli.md`, and `--help` says the
same thing.

## CHANGELOG

Changes a user can notice go in `CHANGELOG.md` under `## Unreleased`, in
Added, Changed, Fixed or Removed. Say what changed and, for a fix, what
happened before.

## Provider presets

A preset is one entry in `transport.PRESETS` (host, port, security). If its user
name is not the sender's address, describe it in `transport.SERVICE_LOGINS` too. Add a test
that connects with it, a row in the provider table of
`docs/guide/sending.md`, and the name in the `--service` row of `docs/cli.md`.

## Releasing

1. Set `__version__` in `src/email_merge_tool/__init__.py`.
2. In `CHANGELOG.md`, rename `## Unreleased` to `## X.Y.Z - YYYY-MM-DD` and add
   a new, empty `## Unreleased` above it.
3. Merge to `main` once the `all-green` check passes. The macOS tests are not
   part of it: start them from **Actions > macOS > Run workflow**. If GitHub
   has no macOS runner free, the run is cancelled; start it again later.
4. Tag and push: `git tag -a vX.Y.Z -m X.Y.Z && git push origin vX.Y.Z`.
5. Watch the Release workflow. It checks that the tag matches `__version__`
   and the CHANGELOG (with nothing left under `## Unreleased`), builds and tests the wheel, publishes to PyPI once the
   `pypi` environment's reviewer approves, and creates the GitHub release with
   the CHANGELOG section as its notes.
6. In a fresh virtual environment, check `pip install email-merge-tool==X.Y.Z`.

After the first release, switch the install lines in `README.md`,
`docs/index.md` and `docs/getting-started.md` from `git+https://...` to
`pip install email-merge-tool`.

To try the workflow without publishing, run it from Actions > Release > Run
workflow; without a tag it builds and tests only.

One-time setup by the repository owner:

- On PyPI, a pending trusted publisher for the project `email-merge-tool`:
  owner `elkronos`, repository `mail_py`, workflow `release.yml`, environment
  `pypi`.
- On GitHub, an environment named `pypi`, limited to `v*` tags, with a
  required reviewer.
