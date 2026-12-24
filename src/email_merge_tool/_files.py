"""Files that can hold personal data: created readable by their owner only, never written through a link.

On POSIX, new files are created with mode 0o600 and new directories with
0o700, whatever the umask allows. A path that is a symbolic link is refused
(``O_NOFOLLOW`` closes the gap between the check and the open), so a link
planted in a shared directory cannot redirect a write to another file.
Existing files keep their mode. Windows ignores the modes; there, the
folder's permissions decide who can read the files.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

_OPEN_FLAGS = os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


def refuse_link(path: Path) -> None:
    """Raise OSError (ELOOP) if ``path`` is a symbolic link."""
    if path.is_symlink():
        raise OSError(errno.ELOOP, "it is a symbolic link; give the path of the file itself", str(path))


def open_private(path: Path, flags: int) -> int:
    """Open ``path`` with ``flags`` and return the descriptor, creating the file with mode 0o600.

    Raises:
        OSError: ``path`` is a symbolic link, or it cannot be opened.
    """
    path = Path(path)
    refuse_link(path)
    return os.open(path, flags | _OPEN_FLAGS, 0o600)


def write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path``, replacing its contents; a new file gets mode 0o600."""
    fd = open_private(path, os.O_WRONLY | os.O_TRUNC)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def make_private_dir(path: Path) -> None:
    """Create the directory ``path`` (and missing parents, like ``mkdir -p``); the directory itself gets 0o700."""
    Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)


def fsync(fd: int) -> None:
    """Flush a file to disk, on macOS out of the drive's cache too, which ``os.fsync`` leaves there."""
    if sys.platform == "darwin":
        import fcntl

        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:  # a file system without it, such as a network share
            pass
    os.fsync(fd)


def fsync_dir(path: Path) -> None:
    """Flush a directory's entries to disk, so a file created in it survives a power loss (POSIX only)."""
    if sys.platform == "win32":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@contextmanager
def replace_private(path: Path, encoding: str = "utf-8", newline: str = "") -> Iterator[TextIO]:
    """Write a text file in full and then put it in place of ``path``.

    The text goes to a temporary file (mode 0o600) next to ``path``, which
    replaces ``path`` only when the block finishes without an error; on an
    error it is deleted and ``path`` is unchanged. A symbolic link at
    ``path`` is replaced by the file, so the file it points to is never
    written. An existing regular file's mode is kept.
    """
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as handle:
            yield handle
            handle.flush()
            fsync(handle.fileno())
        try:
            current = os.lstat(path)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(current.st_mode):
                os.chmod(temporary, stat.S_IMODE(current.st_mode))
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
