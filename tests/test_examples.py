"""Run the examples as a user would, in a copy of their folder."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SURVEY = ROOT / "examples" / "03_survey_experiment"


def run_script(script, *, cwd):
    """Run an example script with the checkout's package, as ``python script``."""
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", env=env, cwd=cwd, timeout=120
    )


def copy_survey(tmp_path):
    here = tmp_path / "survey"
    shutil.copytree(SURVEY, here, ignore=shutil.ignore_patterns("outbox*", "__pycache__", "*.jsonl"))
    return here


def test_wave1_reproduces_the_committed_table(tmp_path):
    here = copy_survey(tmp_path)
    (here / "assignments.csv").unlink()
    (here / "assignments.csv.json").unlink()
    result = run_script(here / "wave1.py", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert (here / "assignments.csv").read_bytes() == (SURVEY / "assignments.csv").read_bytes()
    assert "Biology / no           control       2" in result.stdout


def test_analyze(tmp_path):
    here = copy_survey(tmp_path)
    responded = (here / "responded.txt").read_text(encoding="utf-8")
    responded = responded.replace("bo1@example.edu", "Bo Chen <bo1@example.edu>") + "nobody@example.edu\n"
    (here / "responded.txt").write_text(responded, encoding="utf-8")
    result = run_script(here / "analyze.py", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "control       responded 5/12 = 42%" in out and "personalized  responded 3/12 = 25%" in out
    assert "personalized - control: -16.7% (95% CI -47.6% to +19.3%), pooled" in out
    assert "stratum-weighted" in out
    assert "1 responder(s) are not in the assignment table: nobody@example.edu" in out

    # Excluded people are left out of the analysis.
    table = (here / "assignments.csv").read_bytes()
    (here / "assignments.csv").write_bytes(table.replace(b",not_sent\r\n", b",excluded\r\n", 1))
    out = run_script(here / "analyze.py", cwd=tmp_path).stdout
    assert "seed 20240915, 23 people, 1 excluded and left out" in out

    (here / "assignments.csv").unlink()
    result = run_script(here / "analyze.py", cwd=tmp_path)
    assert result.returncode == 1 and "run wave1.py first" in result.stderr
