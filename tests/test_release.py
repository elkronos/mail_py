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


def test_the_current_version_has_a_changelog_section():
    assert check_release.release_notes(__version__)


def _root(tmp_path, changelog):
    (tmp_path / "src" / "email_merge_tool").mkdir(parents=True)
    (tmp_path / "src" / "email_merge_tool" / "__init__.py").write_text('__version__ = "1.2.0"\n')
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return tmp_path


def test_release_check_accepts_a_prepared_release(tmp_path, capsys):
    root = _root(tmp_path, "# Changelog\n\n## Unreleased\n\n## 1.2.0 - 2026-12-01\n\n- A fix.\n")
    assert check_release.main(["v1.2.0"], root) == 0
    assert capsys.readouterr().out == ""
    assert check_release.main(["v1.2.0", "--notes"], root) == 0
    assert capsys.readouterr().out == "- A fix.\n"


def test_release_check_refuses_changes_left_under_unreleased(tmp_path):
    root = _root(tmp_path, "# Changelog\n\n## Unreleased\n\n- New.\n\n## 1.2.0 - 2026-12-01\n\n- A fix.\n")
    with pytest.raises(SystemExit, match="still lists changes under '## Unreleased'"):
        check_release.main(["v1.2.0"], root)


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
