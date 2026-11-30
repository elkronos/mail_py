"""Wave 1: randomized, stratified invitation experiment.

Half of each department x prior-participation stratum gets a generic
invitation, half a personalized one. The seed, the assignment table and its
design record (assignments.csv.json) are saved so the analysis can be
reproduced exactly. Running this again reuses the table, so nobody changes arm.

Run from the repository root:  python examples/03_survey_experiment/wave1.py
"""

from pathlib import Path

from email_merge_tool import load_template, mail_merge

here = Path(__file__).parent
SEED = 20240915  # pre-register this value before sending

report = mail_merge(
    [load_template(here / "control.txt"), load_template(here / "personalized.txt")],
    here / "panel.csv",
    sender="Faculty Affairs <survey-team@example.edu>",
    seed=SEED,
    strata=["department", "prior_participant"],
    assignments_path=here / "assignments.csv",
    output_dir=here / "outbox_wave1",
    # For a real send add: transport=..., dry_run=False, log_path=here / "wave1.jsonl"
)

print(report.summary())
for stratum, arm, n in report.balance():
    print(f"{' / '.join(stratum):<22} {arm:<13} {n}")
print("Assignment table:", here / "assignments.csv", "(kept on later runs; its design record is next to it)")
