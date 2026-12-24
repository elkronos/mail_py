"""Command-line interface: ``email-merge``."""

from __future__ import annotations

import argparse
import getpass
import logging
import math
import os
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from . import __version__
from ._console import one_line, say
from ._dkim import DKIMConfig
from ._files import write_private
from ._secret import Secret
from ._settings import SettingsError, apply_settings, default_path, read_secret_file, run_secret_command, write_starter
from ._spreadsheet import write_table
from .bounces import read_bounces
from .data import DataError, _load_records, _parse_mailbox, _parse_where, is_valid_address, load_address_list
from .errors import EmailMergeError
from .experiment import HOLDOUT
from .merge import MergeReport, Result, mail_merge, send_test
from .privacy import erase_person, pseudonymize_file
from .sendlog import LOG_STATUSES, REPORT_COLUMNS, _scan, log_table, sent_addresses
from .templates import Template, TemplateError, load_template, placeholders
from .transport import (
    PRESETS,
    SERVICE_LOGINS,
    DryRunTransport,
    FatalSendError,
    RunStoppedError,
    SMTPConfig,
    SMTPTransport,
)

PASSWORD_ENV = "EMAIL_MERGE_PASSWORD"  # noqa: S105 (a variable name, not a secret)

EPILOG = f"""\
By default nothing is sent: messages are validated, the first one is printed,
and (with --output-dir) all are saved as .eml files. Add --send to deliver.

The SMTP password is read from ${PASSWORD_ENV}, --password-file or
--password-command, or prompted for. It is never accepted as a command-line
argument, where it would be visible to other users and saved in shell history.

--send needs --log FILE (or --no-log). If a run stops part-way (Ctrl-C, a daily limit,
a dropped connection), run the same command again with --resume added: people
the log records as sent are skipped. Without --resume, a log that already
records sent messages is refused, so repeating a command with the same log
cannot email everyone a second time.

other commands (each has its own --help):
  email-merge bounces      list the addresses that bounced, from mail files
  email-merge report       show who was sent what, from a send log
  email-merge init         write a sample template, recipients and settings
  email-merge pseudonymize copy a log or table with pseudonyms for addresses
  email-merge erase        remove one person from logs and tables

examples:
  email-merge -t invite.txt -d people.csv --from "Lab <lab@example.org>"
  email-merge -t invite.txt -d people.csv --from lab@gmail.com --service gmail --send --log sent.jsonl
  email-merge -t invite.txt -d people.csv --from lab@gmail.com --service gmail --send --log sent.jsonl --resume
  email-merge -t control.txt -t personal.txt -d people.csv --seed 2024 --strata dept \\
      --assignments assignments.csv --from lab@example.org
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="email-merge",
        usage="%(prog)s -t TEMPLATE [-t TEMPLATE ...] -d DATA [options]\n       %(prog)s --help",
        description="Personalized bulk email from a template and a CSV, Excel or JSON file, with validation, "
        "dry runs, resumable sending and randomized message experiments.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    g = p.add_argument_group("content")
    g.add_argument(
        "-t",
        "--template",
        action="append",
        metavar="FILE",
        help="template file (.txt, .html or .md); NAME=FILE names it (default: the file name without extension); "
        "repeat for experimental variants",
    )
    g.add_argument(
        "--html",
        action="append",
        metavar="FILE",
        help="HTML version of the matching --template (give once per --template)",
    )
    g.add_argument("-d", "--data", metavar="FILE", help="recipients (.csv, .tsv, .xlsx or .json)")
    g.add_argument(
        "--encoding",
        metavar="NAME",
        help="encoding of --data, e.g. cp1252 (default: UTF-8, else Windows-1252 with a warning)",
    )
    g.add_argument(
        "--delimiter",
        metavar="CHAR",
        help="what separates the fields of a CSV --data file: one character, or 'tab' (default: detected)",
    )
    g.add_argument("--sheet", metavar="NAME", help="sheet of an Excel --data file (default: the first)")
    g.add_argument("--to-field", default="email", metavar="COLUMN", help="address column (default: email)")
    g.add_argument("--from", dest="sender", metavar="ADDRESS", help='sender, e.g. "Lab <lab@example.org>"')
    g.add_argument(
        "--envelope-from",
        "--return-path",
        dest="envelope_from",
        metavar="ADDRESS",
        help="envelope sender (MAIL FROM) that receives bounces, e.g. bounces+{id}@example.org; placeholders allowed",
    )
    g.add_argument(
        "--list-unsubscribe",
        metavar="VALUE",
        help="List-Unsubscribe header: https, http or mailto URIs in angle brackets, separated by commas, e.g. "
        '"<https://example.org/u?id={id}>"; placeholder values are percent-encoded, except right after "<" '
        "(a column holding the whole URL)",
    )
    g.add_argument("--one-click", action="store_true", help="add RFC 8058 one-click unsubscribe header")
    g.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="'NAME: VALUE'",
        help="add a header to every message, e.g. 'Feedback-ID: {campaign}:lab'; repeatable",
    )
    g.add_argument("--attach", action="append", default=[], metavar="FILE", help="attach FILE to every message")
    g.add_argument("--attachment-field", metavar="COLUMN", help="column with per-recipient file path(s), ';'-separated")
    g.add_argument(
        "--attachment-root",
        metavar="DIR",
        help="folder --attachment-field paths are read from and must stay in (default: the folder of --data)",
    )
    g.add_argument("--allow-duplicates", action="store_true", help="allow an address on several rows")
    g.add_argument(
        "--allow-literal-braces",
        action="store_true",
        help="send brace text such as { name } or {{name}} as written, without the placeholder-syntax check",
    )
    g.add_argument(
        "--max-size",
        type=_number(float, 0),
        default=25.0,
        metavar="MB",
        help="largest message allowed, as sent, in MB of 1,000,000 bytes (default 25; 0 for no limit)",
    )

    g = p.add_argument_group("recipients")
    g.add_argument(
        "--exclude",
        action="append",
        metavar="FILE",
        help="addresses to skip: .txt, .csv, .json or a .jsonl send log; repeatable, all lists apply",
    )
    g.add_argument(
        "--exclude-field",
        metavar="COLUMN",
        help="address column of --exclude and --only-sent-in .csv/.json files (default: --to-field)",
    )
    g.add_argument(
        "--exclude-status",
        metavar="LIST",
        help="statuses a --exclude send log contributes, comma-separated: sent, uncertain, failed, bounced "
        "(default: sent,uncertain)",
    )
    g.add_argument(
        "--strict-exclude",
        action="store_true",
        help="make an excluded address in a Cc or Bcc an error (default: leave it out, with a warning)",
    )
    g.add_argument(
        "--where",
        action="append",
        metavar="EXPR",
        help="send only to rows where COLUMN=VALUE (or COLUMN!=VALUE), ignoring case; repeatable, all must hold",
    )
    g.add_argument(
        "--only-sent-in",
        action="append",
        metavar="LOG",
        help="send only to addresses LOG records as sent or uncertain, e.g. the first wave; repeatable",
    )

    g = p.add_argument_group("experiment")
    g.add_argument("--seed", help="random seed for assigning templates (required with several templates)")
    g.add_argument("--strata", action="append", metavar="COLUMN", help="stratify assignment on this column")
    g.add_argument("--weights", metavar="W1,W2,...", help="allocation ratio between templates, e.g. 2,1 or 1/3,2/3")
    g.add_argument("--variant-field", metavar="COLUMN", help="column naming each row's template instead of --seed")
    g.add_argument(
        "--assignments",
        metavar="FILE",
        help="assignment table (CSV); if FILE exists its arms are kept and new people are added as a new block",
    )
    g.add_argument(
        "--holdout-weight",
        metavar="W",
        help="with --seed, add a no-contact arm 'holdout' with weight W next to the templates' (1 each by default)",
    )
    g.add_argument(
        "--cluster-field",
        metavar="COLUMN",
        help="with --seed, randomize whole clusters named in COLUMN (teams, households): all their rows get one arm",
    )
    g.add_argument(
        "--id-field",
        metavar="COLUMN",
        help="participant id column: the unit of the assignment instead of the address, and logged with each message",
    )
    g.add_argument(
        "--exclude-before-assignment",
        action="store_true",
        help="with --seed, leave people --exclude lists out of the assignment and the table (eligibility screens)",
    )
    g.add_argument(
        "--variants-from",
        metavar="FILE",
        help="take each row's arm from this assignment table instead of --seed (read only), e.g. for a reminder",
    )
    g.add_argument(
        "--variant-map",
        action="append",
        metavar="ARM=TEMPLATE",
        help="with --variants-from, send ARM the template TEMPLATE (its file name without suffix); "
        "ARM= sends ARM nothing; repeat for each arm",
    )

    g = p.add_argument_group("sending")
    g.add_argument("--send", action="store_true", help="send for real (otherwise dry run); needs --log or --no-log")
    g.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation before sending")
    g.add_argument(
        "--service", metavar="NAME", help=f"provider preset: {', '.join(sorted(PRESETS))}, or ses:REGION for Amazon SES"
    )
    g.add_argument("--host", help="SMTP host (instead of --service)")
    g.add_argument(
        "--port",
        type=_number(int, 1, 65535),
        help="SMTP port (default 587; 465 with --security ssl, 25 with --security none)",
    )
    g.add_argument(
        "--security",
        choices=["ssl", "starttls", "none"],
        help="encryption: ssl (TLS from the start), starttls, or none for a trusted relay without a login "
        "(default starttls, or ssl with --port 465)",
    )
    g.add_argument("--username", help="SMTP login (default: the address in --from, or in the template's From)")
    g.add_argument("--no-auth", action="store_true", help="do not log in (e.g. an internal relay on port 25)")
    g.add_argument("--password-file", metavar="FILE", help="read the SMTP password from the first line of FILE")
    g.add_argument(
        "--password-command",
        metavar="CMD",
        help="run this shell command and use the first line it prints as the SMTP password, e.g. 'pass show smtp'",
    )
    g.add_argument(
        "--oauth2-token-command",
        metavar="CMD",
        help="log in with an OAuth2 token (XOAUTH2) that this shell command prints; run for every connection",
    )
    g.add_argument("--ca-file", metavar="FILE", help="also trust the certificate authorities in this PEM file")
    g.add_argument("--dkim-key", metavar="FILE", help="sign messages with this DKIM private key (PEM)")
    g.add_argument("--dkim-selector", metavar="NAME", help="with --dkim-key, the selector the public key is under")
    g.add_argument("--dkim-domain", metavar="DOMAIN", help="with --dkim-key, the domain that signs")
    g.add_argument(
        "--timeout",
        type=_number(float, 0, above=True),
        default=30.0,
        metavar="SECONDS",
        help="how long to wait for the server to connect or answer (default 30)",
    )
    g.add_argument(
        "--retries",
        type=_number(int, 0),
        default=3,
        metavar="N",
        help="tries after a temporary failure of one message (default 3)",
    )
    g.add_argument(
        "--check", action="store_true", help="connect, start TLS and log in, then stop: a test of the server settings"
    )
    g.add_argument(
        "--test-to",
        action="append",
        metavar="ADDRESS",
        help="send the first message of each template to ADDRESS only, marked [TEST], and stop; repeatable",
    )
    g.add_argument(
        "--smtp-debug",
        action="store_true",
        help="print the conversation with the server, without passwords and message contents",
    )
    g.add_argument("--log", metavar="FILE", help="JSON Lines send log (audit trail); required with --send")
    g.add_argument(
        "--no-log",
        action="store_true",
        help="send without a log (an interrupted run cannot be resumed, and a repeated run is not refused)",
    )
    g.add_argument("--resume", action="store_true", help="skip recipients --log records as sent, uncertain or bounced")
    g.add_argument(
        "--retry-bounced",
        action="store_true",
        help="with --resume, send again to addresses --log records as bounced (unknown user, disabled mailbox)",
    )
    g.add_argument(
        "--limit", type=_number(int, 0), metavar="N", help="attempt at most N messages this run (failed ones count)"
    )
    g.add_argument(
        "--daily-limit",
        type=_number(int, 0),
        metavar="N",
        help="send to at most N recipients (To, Cc and Bcc) in any 24 hours, counted from --log",
    )
    g.add_argument(
        "--max-failures",
        type=_number(int, 0),
        default=5,
        metavar="N",
        help="stop after N failed messages in a row, not counting unknown or full mailboxes (default 5; 0 never stops)",
    )
    g.add_argument(
        "--rate",
        type=_number(float, 0),
        default=20.0,
        metavar="PER_MIN",
        help="maximum messages per minute (default 20; 0 for no limit)",
    )

    g = p.add_argument_group("dry run")
    g.add_argument(
        "--output-dir",
        metavar="DIR",
        help="save every message as .eml, and as .html for a browser with a list of them all (replacing the last "
        "dry run's files there)",
    )
    g.add_argument(
        "--preview",
        type=_number(int, 0),
        metavar="N",
        help="print the first N messages (default: the first of each template)",
    )

    g = p.add_argument_group("general")
    g.add_argument(
        "--config",
        metavar="FILE",
        help=f"settings file with the server, login and rate (default: "
        f"{str(default_path() or 'none').replace('%', '%%')} when it exists)",
    )
    g.add_argument("-q", "--quiet", action="store_true", help="print problems and totals, not each message")
    g.add_argument("-v", "--verbose", action="store_true", help="also print retries, and details of unexpected errors")
    return p


def _transport(args: argparse.Namespace, server: _Server) -> SMTPTransport:
    """The connection settings with the password or token, which is read or asked for here."""
    password: str | None = None
    token: Callable[[], str] | None = None
    if server.login is not None:
        if args.oauth2_token_command:

            def token() -> str:
                return run_secret_command(args.oauth2_token_command, "--oauth2-token-command")

        elif args.password_file:
            password, note = read_secret_file(args.password_file)
            if note:
                say(f"warning: {note}", file=sys.stderr)
        elif args.password_command:
            password = run_secret_command(args.password_command, "--password-command")
        else:
            password = os.environ.get(PASSWORD_ENV)
            if password is None:
                password = getpass.getpass(f"SMTP password for {server.login}: ")
    config = SMTPConfig(
        server.host,
        server.port,
        server.security,
        password if server.login_is_password else server.login,
        Secret(password) if password is not None else None,
        timeout=args.timeout,
        oauth2_token=token,
        ca_file=args.ca_file,
    )
    return SMTPTransport(
        config,
        max_retries=args.retries,
        dkim=DKIMConfig(args.dkim_selector, args.dkim_domain, args.dkim_key) if args.dkim_key else None,
        debug=(lambda line: say(line, file=sys.stderr)) if args.smtp_debug else None,
    )


def _header_options(values: Sequence[str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in values:
        name, sep, value = item.partition(":")
        if not sep or not name.strip():
            raise TemplateError(f"--header needs 'Name: value', got {item!r}")
        if name.strip().lower() in {n.lower() for n in headers}:
            raise TemplateError(f"--header {name.strip()} is given twice")
        headers[name.strip()] = value.strip()
    return headers


def _print_progress(result: Result, *, show_variant: bool = False) -> None:
    extra = f" [{result.variant}]" if show_variant and result.variant else ""
    detail = f" ({one_line(result.detail)})" if result.detail else ""
    say(f"{result.status:>9}  {one_line(result.to)}{extra}{detail}")


def _template_option(value: str) -> tuple[str | None, str]:
    """The name and file of a --template value: ``FILE``, or ``NAME=FILE`` unless a file has that name."""
    name, equals, path = value.partition("=")
    if not equals or not name.strip() or Path(value).exists():
        return None, value
    return name.strip(), path


def _bounces_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="email-merge bounces",
        description="Read bounce messages and list the addresses whose mailboxes do not exist or are disabled, "
        "for use with --exclude. Nothing is sent.",
    )
    p.add_argument("mail", nargs="+", metavar="PATH", help=".eml file, mbox file, or a folder of messages")
    p.add_argument(
        "-o", "--output", metavar="FILE", help="add the new addresses to this .txt list (default: print them)"
    )
    p.add_argument("--log", action="append", metavar="LOG", help="keep only addresses LOG says were sent; repeatable")
    return p


def _bounces_main(argv: Sequence[str]) -> int:
    """``email-merge bounces``: write the permanent bounces in mail files as an exclusion list."""
    args = _bounces_parser().parse_args(argv)
    try:
        bounces = read_bounces(args.mail)
        hard = {b.address: b for b in bounces if b.permanent}
        notes = [f"{len(hard)} permanent bounce(s)"]
        other = {b.address for b in bounces if b.action in ("failed", "delayed")} - hard.keys()
        if other:
            notes.append(f"{len(other)} address(es) with temporary or other failures left out")
        if args.log:
            for log in args.log:
                if not Path(log).is_file():
                    raise DataError(f"send log not found: {log}")
            sent = set().union(*(sent_addresses(log) for log in args.log))
            unknown = hard.keys() - sent
            hard = {address: b for address, b in hard.items() if address in sent}
            if unknown:
                notes.append(f"{len(unknown)} not in the log left out")
        path = Path(args.output) if args.output else None
        if path is not None and path.suffix.lower() != ".txt":
            raise DataError(f"--output needs a .txt file, got {path}")
        known = load_address_list(path) if path is not None and path.exists() else set()
        lines = [
            f"{address}  # {one_line(b.detail or b.status)[:120]}\n"
            for address, b in sorted(hard.items())
            if address not in known
        ]
        if path is None:
            sys.stdout.write("".join(lines))
        elif lines:
            before = path.read_bytes() if path.exists() else b""
            if before and not before.endswith(b"\n"):
                before += b"\n"
            write_private(path, before + "".join(lines).encode("utf-8"))
            notes.append(f"{len(lines)} added to {path}")
        else:
            notes.append(f"nothing new for {path}")
    except (DataError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    say("; ".join(notes), file=sys.stderr)
    return 0


def _report_main(argv: Sequence[str]) -> int:
    """``email-merge report``: who was sent what, from a send log."""
    p = argparse.ArgumentParser(
        prog="email-merge report", description="Show each person in a send log with their latest status."
    )
    p.add_argument("log", metavar="LOG", help="send log (.jsonl) of an earlier run")
    p.add_argument("-o", "--output", metavar="FILE", help="write the table to this CSV file, which opens in Excel")
    p.add_argument("--status", metavar="LIST", help=f"only these statuses, comma-separated: {', '.join(LOG_STATUSES)}")
    args = p.parse_args(argv)
    wanted = [w.strip() for w in args.status.split(",")] if args.status is not None else list(LOG_STATUSES)
    if unknown := [w for w in wanted if w not in LOG_STATUSES]:
        p.error(f"--status takes {', '.join(LOG_STATUSES)}, separated by commas; got {', '.join(unknown)}")
    if args.output and _same_file(args.output, args.log):
        p.error("--output names the log itself")
    try:
        rows = [row for row in log_table(args.log) if args.status is None or row["status"] in wanted]
        if args.output:
            write_table(args.output, REPORT_COLUMNS, rows)
    except (DataError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    if not args.output:
        for row in rows:
            say(f"{row['status']:>9}  {row['address']}" + (f"  ({one_line(row['detail'])})" if row["detail"] else ""))
    counts = {status: sum(row["status"] == status for row in rows) for status in wanted}
    listed = ", ".join(f"{status}: {n}" for status, n in counts.items() if n) or "no messages"
    say(f"{listed}" + (f"; written to {args.output}" if args.output else ""), file=sys.stderr)
    return 0


def _init_main(argv: Sequence[str]) -> int:
    """``email-merge init``: starter files."""
    p = argparse.ArgumentParser(
        prog="email-merge init", description="Write a sample template, recipient file and settings file to a folder."
    )
    p.add_argument("folder", metavar="DIR", help="folder for the files; created when missing, never overwritten")
    folder = Path(p.parse_args(argv).folder)
    try:
        paths = write_starter(folder)
    except (SettingsError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    for path in paths:
        say(f"wrote {path}")
    words = ["email-merge", "-t", str(paths[0]), "-d", str(paths[1]), "--config", str(paths[2])]
    say(f"Edit them, then preview the messages (nothing is sent):\n  {_shell_line(words)}")
    return 0


def _pseudonymize_main(argv: Sequence[str]) -> int:
    """``email-merge pseudonymize``: a copy of a log or table without addresses."""
    p = argparse.ArgumentParser(
        prog="email-merge pseudonymize",
        description="Copy a send log or assignment table with a keyed pseudonym in place of every address.",
    )
    p.add_argument("file", metavar="FILE", help="send log (.jsonl) or assignment table (.csv)")
    p.add_argument("-o", "--output", metavar="FILE", required=True, help="the copy; it must not exist yet")
    p.add_argument(
        "--key-file",
        metavar="KEY",
        required=True,
        help="file with the secret key; created with a random key if missing",
    )
    args = p.parse_args(argv)
    try:
        path = Path(args.key_file)
        if not path.exists():
            write_private(path, secrets.token_hex(32).encode("ascii") + b"\n")
            say(f"new key written to {path}; keep it apart from the copy", file=sys.stderr)
        pseudonymize_file(args.file, args.output, path.read_bytes().strip())
    except (DataError, ValueError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    say(f"wrote {args.output}; check that its other columns identify nobody", file=sys.stderr)
    return 0


def _erase_main(argv: Sequence[str]) -> int:
    """``email-merge erase``: remove a person from logs and tables."""
    p = argparse.ArgumentParser(
        prog="email-merge erase", description="Remove one person's records from send logs and assignment tables."
    )
    p.add_argument("who", metavar="PERSON", help="the address, or the participant id")
    p.add_argument("files", nargs="+", metavar="FILE", help="send logs (.jsonl) and assignment tables (.csv)")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    args = p.parse_args(argv)
    try:
        for name in args.files:
            if not Path(name).is_file():
                raise DataError(f"file not found: {name}")
        question = f"Remove the records of {args.who} from {', '.join(args.files)} for good? Type 'yes' to continue: "
        if not args.yes and not _confirmed(question):
            say("Nothing was changed.")
            return 1
        for name in args.files:
            say(f"{name}: {erase_person(name, args.who)} record(s) removed or changed")
    except (DataError, ValueError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


_COMMANDS = {
    "bounces": _bounces_main,
    "report": _report_main,
    "init": _init_main,
    "pseudonymize": _pseudonymize_main,
    "erase": _erase_main,
}


def _number(kind: type, low: float, high: float = math.inf, *, above: bool = False) -> Callable[[str], Any]:
    """An argparse type for a number from ``low`` (or above it) to ``high``."""

    def convert(text: str) -> Any:
        try:
            value = kind(text)
        except ValueError:
            value = math.nan
        if not (low < value if above else low <= value) or value > high or value == math.inf:
            limits = (
                f"above {low:g}" if above else f"of {low:g} or more" if high == math.inf else f"{low:g} to {high:g}"
            )
            noun = "a whole number" if kind is int else "a number"
            raise argparse.ArgumentTypeError(f"needs {noun} {limits}, got {text!r}")
        return value

    return convert


@dataclass(frozen=True)
class _Server:
    """Where and how to connect, settled from --service, --host, --port and --security."""

    host: str
    port: int
    security: str
    login: str | None  # None: no login
    login_is_password: bool = False  # Postmark takes one token as both

    def __str__(self) -> str:
        security = {"ssl": "TLS", "starttls": "STARTTLS", "none": "not encrypted"}[self.security]
        login = f"login {self.login}" if self.login else "no login"
        return f"{self.host}:{self.port} ({security}), {login}"


def _server(args: argparse.Namespace, templates: Sequence[Template]) -> _Server:
    """The server the options name.

    An explicit --port or --security wins over the preset of --service.

    Raises:
        SettingsError: the options contradict each other, or no login name is known.
    """
    if args.service and args.host:
        raise SettingsError("give --service or --host, not both")
    if args.service:
        preset = SMTPConfig.from_service(args.service)
        host, port, security = preset.host, preset.port, preset.security
        if args.security and args.security != security:
            security, port = args.security, _PORTS[args.security]
        port = args.port or port
    else:
        host = args.host
        security = args.security or ("ssl" if args.port == 465 else "starttls")
        port = args.port or _PORTS[security]
    if args.no_auth or security == "none":
        if args.username or args.password_file or args.password_command or args.oauth2_token_command:
            why = "--no-auth" if args.no_auth else "--security none, which never sends a password"
            raise SettingsError(f"a user name or password source is given together with {why}")
        return _Server(host, port, security, None)
    login = args.username
    service = (args.service or "").lower().partition(":")[0]
    if service == "postmark":  # a user name on the command line would be shown and saved in the shell's history
        if login:
            raise SettingsError("--service postmark takes no --username: the server API token is the password alone")
        return _Server(host, port, security, "with the server API token", login_is_password=True)
    if not login and service == "sendgrid":
        login = "apikey"
    elif not login and service in SERVICE_LOGINS:
        raise SettingsError(f"--service {args.service} needs --username: {SERVICE_LOGINS[service]}")
    elif not login:
        for value in [args.sender, *(template.headers.get("From") for template in templates)]:
            address = _parse_mailbox(value)[0] if value and not placeholders(value) else None
            if address is not None:
                login = address.addr_spec
                break
        else:
            raise SettingsError("no login name: give --username (or --from), or --no-auth for a server without a login")
    return _Server(host, port, security, login)


_PORTS = {"ssl": 465, "starttls": 587, "none": 25}


def _interactive() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except ValueError:  # closed
        return False


def _check_secrets(args: argparse.Namespace, server: _Server) -> None:
    """Refuse, before any work, a run that would stop to ask for a password with nobody there."""
    given = [
        f"--{name.replace('_', '-')}"
        for name in ("password_file", "password_command", "oauth2_token_command")
        if getattr(args, name)
    ]
    if len(given) > 1:
        raise SettingsError(f"give one of {' and '.join(given)}, not {len(given)}")
    if server.login is None:
        if os.environ.get(PASSWORD_ENV):
            say(f"warning: {PASSWORD_ENV} is set but not used: this server gets no login", file=sys.stderr)
    elif not given and os.environ.get(PASSWORD_ENV) is None and not _interactive():
        raise SettingsError(
            f"no password, and no terminal to ask for it: set {PASSWORD_ENV}, or use --password-file or "
            "--password-command (--no-auth for a server without a login)"
        )


def _check_paths(args: argparse.Namespace) -> None:
    """Refuse to write a log or table over a file the run reads."""
    inputs = [("--data", args.data), *(("--html", path) for path in args.html or [])]
    inputs += [("--template", _template_option(value)[1]) for value in args.template]
    inputs += [("--attach", path) for path in args.attach]
    lists = [("--exclude", path) for path in args.exclude or []]
    lists += [("--only-sent-in", path) for path in args.only_sent_in or []]
    outputs = [("--log", args.log, inputs), ("--assignments", args.assignments, [*inputs, *lists, ("--log", args.log)])]
    for option, output, sources in outputs:
        for name, source in sources:
            if output and source and _same_file(output, source):
                raise SettingsError(f"{option} and {name} name the same file, {output}, which would be overwritten")


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them does not exist
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _shell_line(words: Sequence[str]) -> str:
    return subprocess.list2cmdline(words) if sys.platform == "win32" else shlex.join(words)


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    if words and words[0] in _COMMANDS:
        return _COMMANDS[words[0]](words[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    daily_limit_given = args.daily_limit is not None
    settings = None
    try:
        settings = apply_settings(parser, args, words)
    except SettingsError as exc:
        parser.error(str(exc))
    if settings is not None:
        args = parser.parse_args(argv)
    connects = args.send or args.check or args.test_to
    missing = [name for name, value in (("-t/--template", args.template), ("-d/--data", args.data)) if not value]
    if missing and not args.check:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    if args.send and args.test_to:
        parser.error("--test-to sends only a test; run again with --send for the real messages")
    if args.quiet and args.verbose:
        parser.error("--quiet and --verbose cannot be used together")
    if connects and not (args.service or args.host):
        parser.error(f"--{'send' if args.send else 'check' if args.check else 'test-to'} needs --service or --host")
    if len({bool(args.dkim_key), bool(args.dkim_selector), bool(args.dkim_domain)}) > 1:
        parser.error("--dkim-key, --dkim-selector and --dkim-domain are used together")
    for address in args.test_to or []:
        if not is_valid_address(address):
            parser.error(f"--test-to {address!r} is not a valid address")
    if args.log and args.no_log:
        parser.error("--log and --no-log cannot be used together")
    if args.send and not args.log and not args.no_log:
        parser.error(
            "--send needs --log FILE, so an interrupted run can be resumed without emailing anyone twice "
            "(or --no-log to send without one)"
        )
    if args.resume and not args.log:
        parser.error("--resume needs --log FILE: the log of the run you are continuing")
    if args.retry_bounced and not args.resume:
        parser.error("--retry-bounced needs --resume: only a resumed run skips bounced addresses")
    if args.daily_limit is not None and not args.log and (args.send or daily_limit_given):
        parser.error("--daily-limit needs --log: the log is where the last 24 hours are counted")
    statuses = None
    if args.exclude_status is not None:
        statuses = [s.strip() for s in args.exclude_status.split(",") if s.strip()]
        unknown = [s for s in statuses if s not in LOG_STATUSES]
        if unknown or not statuses:
            parser.error(
                f"--exclude-status takes {', '.join(LOG_STATUSES)}, separated by commas; got {args.exclude_status!r}"
            )
        if not args.exclude:
            parser.error("--exclude-status applies to send logs given with --exclude; pass one")
    for expr in args.where or []:
        try:
            _parse_where(expr)
        except ValueError as exc:
            parser.error(str(exc))
    if args.exclude_field is not None and not (args.exclude or args.only_sent_in):
        parser.error("--exclude-field names the address column of --exclude or --only-sent-in files; pass one")
    variant_map: dict[str, str] | None = None
    if args.variant_map:
        variant_map = {}
        for item in args.variant_map:
            arm, sep, template = item.partition("=")
            if not sep or not arm.strip():
                parser.error(f"--variant-map needs ARM=TEMPLATE (or ARM= to send an arm nothing), got {item!r}")
            if arm.strip() in variant_map:
                parser.error(f"--variant-map gives arm {arm.strip()!r} twice")
            variant_map[arm.strip()] = template.strip()
    if not args.check:
        try:
            _check_paths(args)
        except SettingsError as exc:
            parser.error(str(exc))
    sending = False
    stop = _StopOnSignal()
    handler = _log_to_stderr() if args.verbose else None
    try:
        if settings is not None and not args.quiet:
            say(f"Settings from {settings}")
        if args.check:
            return _check(args)
        if args.html and len(args.html) != len(args.template):
            raise TemplateError("give --html once for each --template (same order)")
        htmls = args.html or [None] * len(args.template)
        templates = [
            load_template(path, html_path=h, name=name)
            for (name, path), h in zip(map(_template_option, args.template), htmls, strict=True)
        ]
        server = None
        if connects:  # checked before any work, so a missing password does not surface after the preview
            server = _server(args, templates)
            _check_secrets(args, server)
        several = len(templates) > 1 or bool(args.holdout_weight)  # show each result's arm
        weights = [w.strip() for w in args.weights.split(",")] if args.weights else None
        # Loaded once, so what is sent is what the preview showed even if the file changes meanwhile.
        people = _load_records(args.data, encoding=args.encoding, delimiter=args.delimiter, sheet=args.sheet)
        common = dict(
            sender=args.sender,
            envelope_from=args.envelope_from,
            to_field=args.to_field,
            seed=args.seed,
            strata=args.strata,
            weights=weights,
            variant_field=args.variant_field,
            assignments_path=args.assignments,
            variants_from=args.variants_from,
            variant_map=variant_map,
            exclude_before_assignment=args.exclude_before_assignment,
            cluster_field=args.cluster_field,
            id_field=args.id_field,
            holdout_weight=args.holdout_weight,
            exclude=[Path(p) for p in args.exclude] if args.exclude else None,
            exclude_field=args.exclude_field,
            exclude_statuses=statuses,
            include=[Path(p) for p in args.only_sent_in] if args.only_sent_in else None,
            where=args.where,
            strict_exclude=args.strict_exclude,
            log_path=args.log,
            resume=args.resume,
            retry_bounced=args.retry_bounced,
            limit=args.limit,
            daily_limit=args.daily_limit if args.log else None,
            list_unsubscribe=args.list_unsubscribe,
            one_click_unsubscribe=args.one_click,
            extra_headers=_header_options(args.header),
            allow_literal_braces=args.allow_literal_braces,
            allow_duplicates=args.allow_duplicates,
            attachments=args.attach,
            attachment_field=args.attachment_field,
            attachment_root=args.attachment_root,
            max_message_size=round(args.max_size * 1_000_000) or None,
        )
        # Always validate with a dry run first; it is also what --send confirms.
        preview = mail_merge(templates, people, dry_run=True, output_dir=args.output_dir, **common)
        _show_preview(preview, 0 if args.quiet and args.preview is None else args.preview)
        source = None
        if args.variant_field:
            source = f"--variant-field {args.variant_field}"
        elif args.variants_from:
            source = f"--variants-from {args.variants_from}"
        arms = [] if args.variants_from else [t.name for t in templates] + (["holdout"] if args.holdout_weight else [])
        for line in _assignment_lines(preview, arms, args.strata or [], source):
            say(line)
        if preview.skipped:
            say(_skipped_line(preview))
        if preview.filtered:
            say(_filtered_line(preview, args.where))
        if args.log:
            _show_log(Path(args.log))
        if args.test_to and server is not None:
            return _send_tests(args, preview, server)
        if not args.send or server is None:
            skipped = f", {preview.skipped} skipped" if preview.skipped else ""
            ready = preview.count("dry_run")
            say(f"\nDry run: {ready} message(s) ready{skipped}. Nothing was sent; add --send to deliver.")
            if args.output_dir:
                say(f"Messages saved in {args.output_dir}; open {DryRunTransport.INDEX} there to see them all")
            return 0
        to_send = preview.count("dry_run")
        if not to_send:
            say(f"\nNothing to send: {preview.summary()}{_skip_reasons(preview)}.")
            return 0
        for line in _plan_lines(preview, server, args.rate):
            say(line)
        if not args.yes and not _confirmed(f"\nSend {to_send} message(s)? Type 'yes' to continue: "):
            say("Aborted; nothing was sent.")
            return 1
        interval = 60.0 / args.rate if args.rate else 0.0
        total = len(preview.results)
        transport = _transport(args, server)
        sending = True
        with stop:
            report = mail_merge(
                templates,
                people,
                dry_run=False,
                transport=transport,
                min_interval=interval,
                progress=lambda result: (
                    None
                    if args.quiet and result.status in ("sent", "skipped")
                    else _print_progress(result, show_variant=several)
                ),
                max_consecutive_failures=args.max_failures,
                should_stop=stop,
                **common,
            )
        say(f"\nDone: {report.summary()}.")
        if report.skipped:
            say(_skipped_line(report))
        if report.filtered:
            say(_filtered_line(report, args.where))
        if report.uncertain:
            kept = "They are logged as 'uncertain', and --resume will not send them again." if args.log else ""
            say(
                f"{report.uncertain} message(s) may or may not have arrived (the connection dropped after "
                f"sending). {kept}".rstrip(),
                file=sys.stderr,
            )
        if report.bounced:
            say(
                f"{report.bounced} address(es) bounced: the server says the mailbox does not exist or is "
                "disabled. --resume skips them; remove them from your list.",
                file=sys.stderr,
            )
        return 1 if report.failed or report.bounced or report.uncertain else 0
    except DataError as exc:
        say(f"error: {exc}", file=sys.stderr)
        return 2
    except RunStoppedError as exc:
        name = signal.Signals(stop.signum).name if stop.signum is not None else "request"
        results = exc.report.results if exc.report is not None else []
        if not results:
            say(f"Stopped by {name}. Nothing was sent.", file=sys.stderr)
        else:
            summary = exc.report.summary() if exc.report is not None else ""
            say(f"Stopped by {name} after {len(results)} of {total} recipient(s): {summary}.", file=sys.stderr)
            say(_resume_command(args, argv), file=sys.stderr)
        return _exit_code(stop.signum)
    except FatalSendError as exc:
        say(f"error: {exc}", file=sys.stderr)
        if sending and exc.report is not None and not exc.report.results:
            say("Nothing was sent.", file=sys.stderr)  # it stopped while connecting or checking sizes
        elif sending:
            if exc.report is not None:
                done = len(exc.report.results)
                say(f"Stopped after {done} of {total} recipient(s): {exc.report.summary()}.", file=sys.stderr)
            say(_resume_advice(args), file=sys.stderr)
        return 2
    except (EmailMergeError, ValueError, OSError) as exc:
        say(f"error: {exc}", file=sys.stderr)
        if sending:
            say(_resume_advice(args), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if sending:
            say(f"\nInterrupted. {_resume_command(args, argv)}", file=sys.stderr)
        else:
            say("\nInterrupted; nothing was sent.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - a defect in this program; say what the user can do
        say(f"unexpected error: {type(exc).__name__}: {one_line(str(exc))}", file=sys.stderr)
        if sending:
            say(_resume_advice(args), file=sys.stderr)
        if args.verbose:
            say(traceback.format_exc(), file=sys.stderr)
        else:
            say("Add --verbose for the details to put in a bug report.", file=sys.stderr)
        return 3
    finally:
        if handler is not None:
            logging.getLogger(_TRANSPORT_LOGGER).removeHandler(handler)


_TRANSPORT_LOGGER = "email_merge_tool.transport"  # retries; what the others log is printed already


def _log_to_stderr() -> logging.Handler:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logging.getLogger(_TRANSPORT_LOGGER).addHandler(handler)
    return handler


def _confirmed(prompt: str) -> bool:
    try:
        say(prompt)
        return input("").strip() == "yes"
    except (EOFError, RuntimeError, ValueError):  # at its end, missing, or closed
        raise SettingsError("no terminal to confirm on; add --yes to send without asking") from None


def _check(args: argparse.Namespace) -> int:
    """--check: connect and log in, and send nothing."""
    templates = [load_template(_template_option(value)[1]) for value in args.template or []]
    server = _server(args, templates)
    _check_secrets(args, server)
    transport = _transport(args, server)
    transport.open()
    limit = transport.size_limit
    transport.close()
    say(f"OK: {server}" + (f"; accepts messages up to {limit / 1_000_000:.0f} MB" if limit else ""))
    say("Nothing was sent. The server can still refuse a sender or recipient; try --test-to with your own address.")
    return 0


def _send_tests(args: argparse.Namespace, preview: MergeReport, server: _Server) -> int:
    """--test-to: the first message of each template, to the test addresses only."""
    if not preview.messages:
        say("\nNo message to test: every row is skipped.")
        return 0
    count = len({r.variant for r in preview.results if r.status == "dry_run"}) * len(args.test_to)
    say(f"\nServer: {server}")
    if not args.yes and not _confirmed(
        f"Send {count} test message(s) to {', '.join(args.test_to)}? Type 'yes' to continue: "
    ):
        say("Aborted; nothing was sent.")
        return 1
    results = send_test(preview, _transport(args, server), args.test_to)
    for result in results:
        _print_progress(result, show_variant=True)
    say("Test sent to these addresses only, and not logged. Links in it are those of the first recipient.")
    return 0 if all(r.status == "sent" for r in results) else 1


def _plan_lines(preview: MergeReport, server: _Server, rate: float) -> list[str]:
    """What is about to happen, shown before the confirmation."""
    ready = [r for r in preview.results if r.status == "dry_run"]
    counts: dict[str, int] = {}
    for result in ready:
        counts[result.variant or ""] = counts.get(result.variant or "", 0) + 1
    names = f" ({', '.join(f'{name}: {n}' for name, n in counts.items())})" if len(counts) > 1 else ""
    pages = sum(m.get_body(("html",)) is not None for m in preview.messages)
    files = sum(1 for m in preview.messages for _ in m.iter_attachments())
    sizes = [len(p.get_payload(decode=True) or b"") for m in preview.messages for p in m.iter_attachments()]
    senders = sorted({str(m["From"]) for m in preview.messages})
    more = f" and {len(senders) - 3} more" if len(senders) > 3 else ""
    lines = [
        "",
        f"Messages: {len(ready)}{names}",
        f"From:     {', '.join(senders[:3])}{more}",
        f"Server:   {server}",
        "Format:   " + ("text" if not pages else "HTML and text" if pages == len(ready) else f"{pages} with HTML"),
    ]
    if files:
        lines.append(f"Attached: {files} file(s), {sum(sizes) / 1_000_000:.1f} MB in all")
    if rate:
        minutes = len(ready) / rate
        lines.append(
            f"Time:     about {minutes:.0f} min at {rate:g} per minute" if minutes >= 1 else "Time:     under 1 min"
        )
    warnings = sum(i.severity == "warning" for i in preview.issues)
    if warnings:
        lines.append(f"Warnings: {warnings}, listed above")
    return lines


def _skip_reasons(report: MergeReport) -> str:
    """`` (already in the send log: 2, limit reached: 1)``: how many rows were skipped for each reason."""
    reasons = report.skip_counts()
    return f" ({', '.join(f'{detail}: {n}' for detail, n in reasons.items())})" if reasons else ""


def _filtered_line(report: MergeReport, where: Sequence[str]) -> str:
    """``Left out by --where consent=express: 4 row(s)``."""
    return f"Left out by --where {', '.join(where)}: {report.filtered} row(s)"


def _skipped_line(report: MergeReport) -> str:
    """``Skipped: 12 excluded (optouts.txt), 3 already in the send log``."""
    return "Skipped: " + ", ".join(f"{n} {detail}" for detail, n in report.skip_counts().items())


class _StopOnSignal:
    """Stop a run between two messages on the first SIGINT, SIGTERM, SIGHUP or SIGBREAK; at once on a second.

    Used as ``should_stop``: calling it says whether a signal came. The
    handlers are installed only in the main thread and only while the
    context is entered, and the previous ones are put back on exit. A signal
    the process was started to ignore, as SIGHUP under nohup, stays ignored.
    """

    def __init__(self) -> None:
        self.signum: int | None = None
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> _StopOnSignal:
        if threading.current_thread() is not threading.main_thread():
            return self
        for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is None or signal.getsignal(signum) is signal.SIG_IGN:  # ignored by nohup or a shell's &
                continue
            try:
                self._previous[signum] = signal.signal(signum, self._handle)
            except (OSError, ValueError):
                pass
        return self

    def __exit__(self, *exc: object) -> None:
        for signum, handler in self._previous.items():
            try:
                signal.signal(signum, handler if handler is not None else signal.SIG_DFL)
            except (OSError, ValueError):
                pass
        self._previous.clear()

    def _handle(self, signum: int, frame: object) -> None:
        if self.signum is not None:
            raise KeyboardInterrupt  # the second signal: stop now; the message in flight is logged
        self.signum = signum
        try:  # not to descriptor 2, which is another file when stderr was closed at the start
            note = b"\nStopping after the current message; press Ctrl-C again to stop at once.\n"
            if sys.stderr is not None:
                os.write(sys.stderr.fileno(), note)
        except (OSError, ValueError):
            pass

    def __call__(self) -> bool:
        return self.signum is not None


def _exit_code(signum: int | None) -> int:
    """128 plus the signal number, as shells report it: 130 for Ctrl-C (and Ctrl-Break), 143 for SIGTERM."""
    if signum is None or signum in {getattr(signal, "SIGINT", None), getattr(signal, "SIGBREAK", None)}:
        return 130
    return 128 + signum


def _resume_command(args: argparse.Namespace, argv: Sequence[str] | None) -> str:
    """How to continue: the same command with --resume, or why a run without a log cannot."""
    if args.no_log:
        return _resume_advice(args)
    words = list(sys.argv[1:] if argv is None else argv)
    if "--resume" not in words:
        words.append("--resume")
    words.insert(0, "email-merge")
    return f"To continue, run the same command with --resume:\n  {_shell_line(words)}"


def _resume_advice(args: argparse.Namespace) -> str:
    if args.no_log:
        return "This run had no log, so it cannot be resumed; the messages listed as sent were delivered."
    return "Re-run with --resume (and the same --log) to continue."


def _show_log(path: Path) -> None:
    resolved = path.resolve()
    if not resolved.exists():
        say(f"Send log: {resolved} (new file)")
    else:
        state = _scan(resolved)
        also = f", {len(state.bounced)} as bounced" if state.bounced else ""
        say(f"Send log: {resolved} ({len(state.delivered)} address(es) recorded as sent or uncertain{also})")


def _show_preview(report: MergeReport, count: int | None) -> None:
    """The warnings, and the first ``count`` messages, or with None the first of each template."""
    for issue in report.issues:
        say(issue, file=sys.stderr)
    shown_messages = report.messages[:count]
    if count is None:
        first: dict[str | None, EmailMessage] = {}
        for result, message in zip((r for r in report.results if r.status == "dry_run"), report.messages, strict=False):
            first.setdefault(result.variant, message)
        shown_messages = list(first.values())
    for message in shown_messages:
        say("-" * 72)
        for name in ("From", "Sender", "To", "Cc", "Bcc", "Reply-To", "Subject", "List-Unsubscribe"):
            if message[name]:
                say(f"{name}: {message[name]}")
        say()
        body = message.get_body(("plain",))
        say(body.get_content() if body is not None else "")
        html = message.get_body(("html",))
        if html is not None:
            images = sum(part.get_content_maintype() == "image" for part in message.walk() if part["Content-ID"])
            shown = f", {images} inline image(s)" if images else ""
            say(f"(HTML part: {len(html.get_content().encode('utf-8')) / 1000:.1f} KB{shown})")


def _assignment_lines(
    report: MergeReport, arms: Sequence[str], strata: Sequence[str], source: str | None = None
) -> list[str]:
    """``Assignment: a=12, b=12`` with every arm, and one line per stratum when the assignment was stratified.

    ``source`` names the option the arms came from when they were not drawn, as ``--variant-field arm``.
    """
    if not report.assignments:
        return []
    counts: dict[str, int] = {}
    for a in report.assignments:
        counts[a.variant] = counts.get(a.variant, 0) + 1
    names = sorted(set(arms) | set(counts), key=lambda name: (name == HOLDOUT, name))
    origin = f" (from {source})" if source else ""
    lines = ["Assignment: " + ", ".join(f"{n}={counts.get(n, 0)}" for n in names) + origin]
    by_stratum: dict[tuple[str, ...], dict[str, int]] = {}
    for stratum, arm, n in report.balance():
        by_stratum.setdefault(stratum, {})[arm] = n
    if any(by_stratum):
        for stratum in sorted(by_stratum)[:20]:
            named = len(strata) == len(stratum)
            label = ", ".join(f"{c}={v}" for c, v in zip(strata, stratum, strict=True)) if named else ", ".join(stratum)
            lines.append(f"  {label}: " + ", ".join(f"{n}={by_stratum[stratum].get(n, 0)}" for n in names))
        if len(by_stratum) > 20:
            lines.append(f"  ... and {len(by_stratum) - 20} more strata; see --assignments")
    return lines


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
