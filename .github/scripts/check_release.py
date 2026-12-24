"""Check that a release tag matches the package version and CHANGELOG.md, and print its notes.

Usage: check_release.py TAG [--notes]

Exits 1 with a message when TAG is not ``v`` + ``__version__``, or when CHANGELOG.md has no
``## VERSION`` section or still lists changes under ``## Unreleased``. With --notes, prints
that section's text for the GitHub release.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def package_version(root: Path = ROOT) -> str:
    text = (root / "src" / "email_merge_tool" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"$', text, re.MULTILINE)
    if not match:
        raise SystemExit("src/email_merge_tool/__init__.py has no __version__ line")
    return match[1]


def release_notes(version: str, root: Path = ROOT) -> str:
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(rf"^## {re.escape(version)}(?: - \d{{4}}-\d{{2}}-\d{{2}})?\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not match:
        raise SystemExit(f"CHANGELOG.md has no '## {version} - YYYY-MM-DD' section; rename 'Unreleased' first")
    return match[1].strip() + "\n"


def check_unreleased(root: Path = ROOT) -> None:
    """Refuse a CHANGELOG whose changes were not moved to the version's section."""
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(r"^## Unreleased\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if match and re.search(r"^\s*[-*] ", match[1], re.M):
        raise SystemExit("CHANGELOG.md still lists changes under '## Unreleased'; move them to the version's section")


def main(argv: list[str], root: Path = ROOT) -> int:
    if not argv or argv[0].startswith("-"):
        raise SystemExit(__doc__)
    tag, version = argv[0], package_version(root)
    if tag != f"v{version}":
        raise SystemExit(f"tag {tag} does not match __version__ {version}; expected v{version}")
    notes = release_notes(version, root)
    check_unreleased(root)
    if "--notes" in argv[1:]:
        sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
