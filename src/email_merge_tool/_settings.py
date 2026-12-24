"""The command line's settings file, its password sources, and the ``init`` starter files."""

from __future__ import annotations

import argparse
import configparser
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from ._files import make_private_dir

SECTION = "email-merge"

#: Options a settings file may give: the server, the login and the pace. What
#: decides who is mailed, and --send itself, belong on the command line.
KEYS = (
    "from envelope-from service host port security username no-auth password-file password-command "
    "oauth2-token-command ca-file dkim-selector dkim-domain dkim-key timeout retries rate daily-limit max-failures "
    "max-size"
).split()

#: Settings of one server; a server named on the command line replaces them all.
_SERVER = (
    "service host port security username no-auth password-file password-command oauth2-token-command ca-file"
).split()

_LOGIN = "username password-file password-command oauth2-token-command".split()


class SettingsError(ValueError):
    """A settings file, or a password source, that cannot be used."""


def default_path() -> Path | None:
    """Where a settings file is read from without ``--config``; None without a home directory."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
    try:
        return (Path(base) if base else Path.home() / ".config") / "email-merge" / "config.ini"
    except RuntimeError:  # some containers and services have none
        return None


def apply_settings(parser: argparse.ArgumentParser, args: argparse.Namespace, argv: Sequence[str]) -> Path | None:
    """Use a settings file's values as the defaults of ``parser``; returns the file, or None without one."""
    path = Path(args.config) if args.config else default_path()
    if path is None or not args.config and not path.is_file():
        return None
    reader = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8-sig") as handle:
            reader.read_file(handle)
    except FileNotFoundError:
        raise SettingsError(f"settings file not found: {path}") from None
    except configparser.Error as exc:  # its text quotes the line, which may be a password
        number = getattr(exc, "lineno", None) or next((n for n, _ in getattr(exc, "errors", ())), None)
        where = f"line {number}" if number else "it"
        raise SettingsError(f"{path}: {where} is not a [{SECTION}] heading or a new 'name = value' setting") from None
    except (OSError, UnicodeDecodeError) as exc:
        reason = getattr(exc, "strerror", None) or "it is not UTF-8 text"
        raise SettingsError(f"{path} cannot be read: {reason}") from None
    if not reader.has_section(SECTION):
        raise SettingsError(f"{path} has no [{SECTION}] section")
    values = dict(reader.items(SECTION))
    if "password" in values:
        raise SettingsError(f"{path} holds a password; use password-file or password-command instead")
    unknown = sorted(values.keys() - set(KEYS))
    if unknown:
        raise SettingsError(f"{path}: {', '.join(unknown)} cannot be set in a file; the settings are {', '.join(KEYS)}")
    if args.service or args.host:
        values = {key: value for key, value in values.items() if key not in _SERVER}
    if args.no_auth or args.security == "none":
        for key in _LOGIN:
            values.pop(key, None)
    if args.oauth2_token_command or args.password_file or args.password_command:
        for key in ("oauth2-token-command", "password-file", "password-command"):
            values.pop(key, None)
    actions = {option: action for action in parser._actions for option in action.option_strings}
    defaults: dict[str, object] = {}
    for key, value in values.items():
        action = actions[f"--{key}"]
        try:
            if action.nargs == 0:
                defaults[action.dest] = reader.getboolean(SECTION, key)
            else:
                converted = parser._get_value(action, value)
                parser._check_value(action, converted)
                if key in ("password-file", "ca-file", "dkim-key"):  # relative to the settings file
                    converted = str(path.parent / Path(converted).expanduser())
                defaults[action.dest] = converted
        except (argparse.ArgumentError, ValueError) as exc:
            reason = exc.message if isinstance(exc, argparse.ArgumentError) else str(exc)
            raise SettingsError(f"{path}: {key}: {reason}") from None
    parser.set_defaults(**defaults)
    return path


def read_secret_file(path: str) -> tuple[str, str]:
    """The first line of a file, and a warning when other users can read it."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            secret = handle.readline().rstrip("\r\n")
            mode = os.fstat(handle.fileno()).st_mode
    except (OSError, UnicodeDecodeError) as exc:
        raise SettingsError(
            f"--password-file {path} cannot be read ({getattr(exc, 'strerror', None) or exc})"
        ) from None
    if not secret:
        raise SettingsError(f"--password-file {path}: its first line is empty")
    note = ""
    if os.name == "posix" and mode & 0o077:
        note = f"other users of this computer can read {path}; run: chmod 600 {path}"
    return secret, note


def run_secret_command(command: str, option: str) -> str:
    """The first line a shell command prints."""
    try:
        done = subprocess.run(command, shell=True, stdout=subprocess.PIPE, check=False)  # noqa: S602 - the user's own
    except OSError as exc:
        raise SettingsError(f"{option} could not be run: {exc}") from None
    if done.returncode != 0:
        raise SettingsError(f"{option} failed with exit code {done.returncode}")
    try:
        lines = done.stdout.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        raise SettingsError(f"{option} printed something that is not UTF-8 text") from None
    if not lines or not lines[0].strip():
        raise SettingsError(f"{option} printed nothing")
    return lines[0]


_STARTER = {
    "invite.txt": """\
Subject: An invitation, {first_name|there}

Dear {first_name|colleague},

This is a sample message. Edit this file: the first lines are headers, and the
text starts after the blank line. A name in braces is a column of people.csv,
and the word after | is used when the cell is empty.

Best regards,
Your name

You can stop these messages by replying to this one.
""",
    "people.csv": """\
email,first_name
ann@example.org,Ann
bo@example.org,Bo
""",
    "email-merge.ini": """\
# Settings for email-merge. Use this file with: --config email-merge.ini
[email-merge]
from = Your Name <you@example.org>

# A provider preset (gmail, office365, postmark, ...) or your own server:
# service = gmail
# host = smtp.example.org
# port = 587
# username = you@example.org

# Never write a password here. Name a file only you can read, or a command
# that prints it (or set EMAIL_MERGE_PASSWORD, or type it when asked):
# password-file = password.txt
# password-command = pass show smtp

# Messages per minute
rate = 20
""",
}


def write_starter(folder: Path) -> list[Path]:
    """Write a sample template, data file and settings file to ``folder``, replacing nothing."""
    taken = [name for name in _STARTER if (folder / name).exists() or (folder / name).is_symlink()]
    if taken:
        raise SettingsError(f"{folder} already has {', '.join(taken)}; nothing was written")
    make_private_dir(folder)
    paths = []
    for name, text in _STARTER.items():
        with (folder / name).open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        paths.append(folder / name)
    return paths
