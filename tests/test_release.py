"""The release check run by .github/workflows/release.yml before it publishes a tag."""

import importlib.util
from pathlib import Path

import pytest

from email_merge_tool import __version__

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "check_release.py"
if not SCRIPT.is_file():  # an sdist has no .github directory
    pytest.skip("no .github/scripts/check_release.py", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("check_release", SCRIPT)
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)


def test_release_check_accepts_the_current_version(capsys):
    # Fails when __version__ changes without a matching CHANGELOG.md section.
    assert check_release.main([f"v{__version__}"]) == 0
    assert capsys.readouterr().out == ""
    assert check_release.main([f"v{__version__}", "--notes"]) == 0
    assert capsys.readouterr().out == check_release.release_notes(__version__)


def test_release_check_refuses_another_tag():
    with pytest.raises(
        SystemExit, match=f"tag v9.9.9 does not match __version__ {__version__}; expected v{__version__}"
    ):
        check_release.main(["v9.9.9"])


def test_release_notes_are_the_version_section(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## Unreleased\n\n### Added\n- Next.\n\n"
        "## 1.2.0 - 2026-12-01\n\n### Fixed\n- A fix.\n\n"
        "## 1.1.0\n\n### Added\n- Older.\n",
        encoding="utf-8",
    )
    assert check_release.release_notes("1.2.0", tmp_path) == "### Fixed\n- A fix.\n"
    assert check_release.release_notes("1.1.0", tmp_path) == "### Added\n- Older.\n"


def test_release_notes_missing_section(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n\n- Next.\n\n## 1.1.0\n\n- Older.\n")
    with pytest.raises(SystemExit, match=r"CHANGELOG.md has no '## 1.2.0 - YYYY-MM-DD' section; rename 'Unreleased'"):
        check_release.release_notes("1.2.0", tmp_path)
    with pytest.raises(SystemExit, match="no '## 1.1 - YYYY-MM-DD' section"):
        check_release.release_notes("1.1", tmp_path)  # 1.1 is not 1.1.0
