"""Experiments run through mail_merge: the assignment table is kept, checked and written at the right time."""

import csv
import io
import json
import smtplib

import pytest

from email_merge_tool import (
    AccountRefusedError,
    DataError,
    SMTPConfig,
    SMTPTransport,
    Template,
    assign_variants,
    design_path,
    experiment,
    mail_merge,
    read_assignments,
)
from email_merge_tool.sendlog import delivered_records
from email_merge_tool.templates import template_sha256

SENDER = "Study Team <team@example.org>"
CONTROL = Template(subject="Survey", text="Please take our survey.", name="control")
PERSONAL = Template(subject="Survey for {first_name}", text="Dear {first_name}, please take it.", name="personal")


def panel(n, start=0):
    return [
        {"email": f"p{i}@example.org", "first_name": f"P{i}", "dept": "bio" if i % 2 else "chem"}
        for i in range(start, start + n)
    ]


def run(rows, path, templates=(CONTROL, PERSONAL), **options):
    options.setdefault("seed", 7)
    options.setdefault("strata", "dept")
    return mail_merge(list(templates), rows, sender=SENDER, assignments_path=path, **options)


def gmail():
    return SMTPTransport(SMTPConfig.from_service("gmail", "team@example.org", "app-pass"))


def arms(path):
    return {r["address"]: r["variant"] for r in read_assignments(path)}


def test_table_columns_and_design_record(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(8), path, weights=[2, 1])
    header = next(csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert header == ["address", "variant", "dept", "seed", "block", "status"]
    record = json.loads(design_path(path).read_text(encoding="utf-8"))
    assert record["arms"] == ["control", "personal"]
    assert record["weights"] == ["2", "1"]
    assert record["strata"] == ["dept"] and record["seed"] == "7" and record["to_field"] == "email"
    assert record["unit"] == "address" and record["excel_safe"] is True
    assert record["templates"] == {"control": template_sha256(CONTROL), "personal": template_sha256(PERSONAL)}
    (block,) = record["blocks"]
    assert block["block"] == 1 and block["units"] == 8
    assert sum(n for _, _, n in block["counts"]) == 8
    assert {tuple(stratum) for stratum, _, _ in block["counts"]} == {("bio",), ("chem",)}


def test_existing_table_freezes_arms_when_rows_are_added(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(12), path)
    first = arms(path)
    before = path.read_bytes().splitlines()
    record_before = json.loads(design_path(path).read_text(encoding="utf-8"))
    report = run(panel(18), path)
    after = arms(path)
    assert {a: after[a] for a in first} == first
    assert path.read_bytes().splitlines()[: len(before)] == before
    rows = read_assignments(path)
    assert {r["block"] for r in rows[:12]} == {"1"} and {r["block"] for r in rows[12:]} == {"2"}
    assert any("6 new unit(s) not in" in i.message and "block 2" in i.message for i in report.issues)
    record = json.loads(design_path(path).read_text(encoding="utf-8"))
    assert record["blocks"][0] == record_before["blocks"][0] and record["blocks"][1]["units"] == 6
    assert {r.to: r.variant for r in report.results} == {
        f"p{i}@example.org": after[f"p{i}@example.org"] for i in range(18)
    }
    # Running again changes neither file and adds no block.
    table, saved = path.read_bytes(), design_path(path).read_bytes()
    report = run(panel(18), path)
    assert (path.read_bytes(), design_path(path).read_bytes()) == (table, saved)
    assert not any("new unit" in i.message for i in report.issues)


@pytest.mark.parametrize(
    ("change", "what"),
    [
        ({"seed": 8}, "seed"),
        ({"templates": (PERSONAL, CONTROL)}, "arms"),
        ({"weights": [2, 1]}, "weights"),
        ({"strata": None}, "strata"),
    ],
)
def test_table_with_other_settings_is_refused(tmp_path, change, what):
    path = tmp_path / "assignments.csv"
    run(panel(10), path)
    before = path.read_bytes(), design_path(path).read_bytes()
    with pytest.raises(DataError, match=f"was made with {what} .* and this run has"):
        run(panel(10), path, **change)
    assert (path.read_bytes(), design_path(path).read_bytes()) == before


def test_same_ratio_in_other_words_is_accepted(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(10), path, weights=[2, 1])
    run(panel(10), path, weights=["1", "0.5"])


def test_record_without_table_is_refused(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(4), path)
    path.unlink()
    with pytest.raises(DataError, match="exists and .* does not; restore the table"):
        run(panel(4), path)


def test_table_written_after_rendering(tmp_path):
    # 0.2.0 wrote the table before rendering, so a row that could not be sent still left one behind.
    rows = [dict(r, cc="ann@example.org") for r in panel(4)]
    rows[2]["cc"] = "not an address"
    first = Template(subject="Survey", text="Hi", headers={"Cc": "{cc}"}, name="a")
    second = Template(subject="Survey", text="Hello", headers={"Cc": "{cc}"}, name="b")
    path = tmp_path / "assignments.csv"
    with pytest.raises(DataError, match="row 3: invalid address in Cc"):
        run(rows, path, templates=(first, second))
    assert not path.exists() and not design_path(path).exists()


def test_v1_table_is_frozen(tmp_path):
    path = tmp_path / "assignments.csv"
    v2 = {a.address: a.variant for a in assign_variants(panel(6), ["control", "personal"], seed=7, strata="dept")}
    flipped = {a: "personal" if v == "control" else "control" for a, v in v2.items()}
    lines = ["address,variant,dept,seed"]
    lines += [f"{r['email']},{flipped[r['email']]},{r['dept']},7" for r in panel(6)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = run(panel(8), path)
    assert {a: v for a, v in arms(path).items() if a in flipped} == flipped
    assert {r.to: r.variant for r in report.results if r.to in flipped} == flipped
    assert any("no design record" in i.message and "weights could not be checked" in i.message for i in report.issues)
    rows = read_assignments(path)
    assert [r["block"] for r in rows] == ["1"] * 6 + ["2"] * 2
    record = json.loads(design_path(path).read_text(encoding="utf-8"))
    assert [b["algorithm"] for b in record["blocks"]] == ["v1 (0.2.0)", "assign-v2"]
    assert record["blocks"][0]["created"] is None and record["blocks"][1]["units"] == 2


def test_v1_table_with_another_seed_is_refused(tmp_path):
    path = tmp_path / "assignments.csv"
    path.write_text("address,variant,dept,seed\np0@example.org,control,chem,8\n", encoding="utf-8")
    with pytest.raises(DataError, match="was made with seed '8' and this run has '7'"):
        run(panel(2), path)


def test_resume_refuses_arms_that_differ_from_the_log(tmp_path, fake_smtp):
    rows = panel(6)
    chosen = {r.to: r.variant for r in run(rows, None).results}
    other = "personal" if chosen["p0@example.org"] == "control" else "control"
    log = tmp_path / "log.jsonl"
    record = {"to": "p0@example.org", "status": "sent", "variant": other, "message_id": "<1@example.org>"}
    log.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(DataError, match=f"records variant '{other}' for p0@example.org, and this run assigns"):
        run(rows, None, resume=True, log_path=log, dry_run=False, transport=gmail())
    assert fake_smtp.instances == []
    record["variant"] = chosen["p0@example.org"]
    log.write_text(json.dumps(record) + "\n", encoding="utf-8")
    report = run(rows, None, resume=True, log_path=log, dry_run=False, transport=gmail())
    assert report.sent == 5


def test_delivered_records_keep_the_latest_and_count_orphans(tmp_path):
    log = tmp_path / "log.jsonl"
    records = [
        {"to": "ann@example.org", "status": "failed", "variant": "a", "message_id": "<1@x.example>"},
        {"to": "ann@example.org", "status": "sent", "variant": "b", "message_id": "<2@x.example>"},
        {"type": "sending", "to": "Bo <bo@example.org>", "variant": "a", "message_id": "<3@x.example>"},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    found = delivered_records(log)
    assert found["ann@example.org"]["variant"] == "b"
    assert found["bo@example.org"]["status"] == "uncertain" and found["bo@example.org"]["variant"] == "a"


def test_small_strata_warning(tmp_path):
    rows = [dict(r, dept=f"d{i}") for i, r in enumerate(panel(10))]
    third = Template(subject="Third", text="Hi", name="third")
    report = run(rows, None, templates=(CONTROL, PERSONAL, third))
    (issue,) = [i for i in report.issues if "strata have fewer" in i.message]
    assert issue.message.startswith("10 of 10 strata have fewer units than the 3 arms need")
    report = run(panel(4), None, weights=[2, 1])
    assert any("2 of 2 strata have fewer units than the 3 the weights 2:1 need" in i.message for i in report.issues)
    report = run(panel(12), None)
    assert not any("strata have fewer" in i.message for i in report.issues)


def test_strata_spelling_warning():
    rows = panel(12)
    for i, r in enumerate(rows):
        r["dept"] = ["Biology", "biology ", "Chem"][i % 3]
    report = run(rows, None)
    assert any(
        "strata column 'dept' has values that differ only in case or spaces ('Biology', 'biology ')" in i.message
        for i in report.issues
    )


@pytest.mark.parametrize(
    ("templates", "options", "error"),
    [
        ((CONTROL,), {"seed": 1}, r"seed \(--seed\) randomizes between several templates, and one was given"),
        ((CONTROL,), {"strata": "dept"}, r"strata \(--strata\) only apply to random assignment, which needs seed"),
        ((CONTROL,), {"weights": [1]}, r"weights \(--weights\) only apply"),
        ((CONTROL,), {"assignments_path": "a.csv"}, r"assignments_path \(--assignments\) only apply"),
        (
            (CONTROL, PERSONAL),
            {"variant_field": "arm", "strata": "dept", "weights": [1, 1]},
            r"strata \(--strata\) and weights \(--weights\) only apply .* the arms come from that column",
        ),
        ((CONTROL, PERSONAL), {"seed": 1, "weights": [1, 2, 3]}, r"weights \(--weights\) has 3 value\(s\) for 2"),
        ((CONTROL, PERSONAL), {"seed": 1, "variant_field": "arm"}, r"seed \(--seed\) .* not both"),
        ((CONTROL, PERSONAL), {"seed": "  "}, r"seed \(--seed\) is empty"),
        ((CONTROL, PERSONAL), {"seed": 1, "strata": "variant"}, "strata column 'variant' has the name"),
        ((CONTROL, PERSONAL), {}, r"several templates given: pass seed \(--seed\)"),
        ((CONTROL,), {"variant_map": {"a": "b"}}, r"variant_map \(--variant-map\) renames .* was not given"),
        ((CONTROL,), {"variants_from": "t.csv", "seed": 1}, r"variants_from .* leave out seed \(--seed\)"),
        ((CONTROL,), {"variants_from": "t.csv", "variant_field": "x"}, r"leave out variant_field"),
        ((CONTROL,), {"variants_from": "t.csv", "strata": "dept"}, r"the arms come from that table"),
        ((CONTROL,), {"cluster_field": "team"}, r"cluster_field \(--cluster-field\) only apply"),
        ((CONTROL,), {"holdout_weight": 1}, r"holdout_weight \(--holdout-weight\) only apply"),
        ((CONTROL,), {"seed": 1, "holdout_weight": "0"}, r"holdout_weight \(--holdout-weight\) must be a positive"),
    ],
)
def test_options_without_effect_raise(templates, options, error):
    # Checked before the data is read: this file does not exist.
    with pytest.raises(ValueError, match=error):
        mail_merge(list(templates), "no-such-file.csv", sender=SENDER, **options)


def test_balance_rows():
    report = run(panel(10), None)
    balance = report.balance()
    assert balance == sorted(balance) and sum(n for _, _, n in balance) == 10
    assert {arm for _, arm, _ in balance} == {"control", "personal"}
    for stratum in (("bio",), ("chem",)):
        assert sorted(n for s, _, n in balance if s == stratum) == [2, 3]


REMIND_A = Template(subject="Reminder", text="A reminder.", name="remind_a")
REMIND_B = Template(subject="Reminder, {first_name}", text="Dear {first_name}, a reminder.", name="remind_b")


def test_variants_from_with_rename_map(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(8), path)
    first = arms(path)
    table = path.read_bytes(), design_path(path).read_bytes()
    mapping = {"control": "remind_a", "personal": "remind_b"}
    report = mail_merge([REMIND_A, REMIND_B], panel(8), sender=SENDER, variants_from=path, variant_map=mapping)
    assert {r.to: r.variant for r in report.results} == {a: mapping[v] for a, v in first.items()}
    for message in report.messages:
        assert (message["Subject"] == "Reminder") is (first[message["To"]] == "control")
    assert {(a.address, a.variant) for a in report.assignments} == set(first.items())
    assert (path.read_bytes(), design_path(path).read_bytes()) == table  # only read

    # An arm mapped to "" gets nothing in this run.
    report = mail_merge(
        [REMIND_A], panel(8), sender=SENDER, variants_from=path, variant_map={"control": "remind_a", "personal": ""}
    )
    skipped = {r.to for r in report.results if r.status == "skipped"}
    assert skipped == {a for a, v in first.items() if v == "personal"}
    for r in report.results:
        if r.status == "skipped":
            assert r.detail == "arm 'personal' is not sent in this run (variant_map)" and r.variant is None
        else:
            assert r.variant == "remind_a"
    assert len(report.messages) == 8 - len(skipped)

    with pytest.raises(ValueError, match="does not say what arm 'personal' of .* becomes"):
        mail_merge([REMIND_A], panel(8), sender=SENDER, variants_from=path, variant_map={"control": "remind_a"})
    with pytest.raises(ValueError, match="gives arm 'personal' the template 'remind_c', which is not one of"):
        mail_merge(
            [REMIND_A], panel(8), sender=SENDER, variants_from=path, variant_map={**mapping, "personal": "remind_c"}
        )
    with pytest.raises(ValueError, match="arm '(control|personal)' of .* is not one of the templates"):
        mail_merge([REMIND_A, REMIND_B], panel(8), sender=SENDER, variants_from=path)
    with pytest.raises(DataError, match="row 9: p8@example.org is not in the assignment table"):
        mail_merge([REMIND_A, REMIND_B], panel(9), sender=SENDER, variants_from=path, variant_map=mapping)


def test_variants_from_without_a_map_uses_the_arm_names(tmp_path):
    path = tmp_path / "assignments.csv"
    run(panel(6), path)
    report = mail_merge([CONTROL, PERSONAL], panel(6), sender=SENDER, variants_from=path)
    assert {r.to: r.variant for r in report.results} == arms(path)


def statuses(path):
    return {r["address"]: r["status"] for r in read_assignments(path)}


def test_table_records_contact_status(tmp_path, fake_smtp):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    rows = panel(6)
    fake_smtp.failures = [None, smtplib.SMTPDataError(554, b"5.7.1 message content rejected")]
    send = dict(log_path=log, dry_run=False, transport=gmail(), exclude=["p1@example.org"])
    report = run(rows, path, limit=3, **send)
    assert [r.status for r in report.results] == ["sent", "skipped", "failed", "sent", "skipped", "skipped"]
    assert statuses(path) == {
        "p0@example.org": "sent",
        "p1@example.org": "excluded",
        "p2@example.org": "failed",
        "p3@example.org": "sent",
        "p4@example.org": "not_sent",
        "p5@example.org": "not_sent",
    }
    run(rows, path, resume=True, **send)
    assert statuses(path) == {a: "excluded" if a == "p1@example.org" else "sent" for a in statuses(path)}
    table = path.read_bytes()
    run(rows, path, exclude=["p1@example.org"])  # a dry run changes nothing
    assert path.read_bytes() == table


def test_status_written_when_run_stops(tmp_path, fake_smtp):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    fake_smtp.failures = [None, smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded")]
    with pytest.raises(AccountRefusedError):
        run(panel(4), path, log_path=log, dry_run=False, transport=gmail())
    assert list(statuses(path).values()) == ["sent", "failed", "not_sent", "not_sent"]


def test_status_that_cannot_be_written_is_only_logged(tmp_path, fake_smtp, monkeypatch, caplog):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    run(panel(4), path)  # the table exists, so the real run does not write it before sending

    def refuse(target, text):
        raise PermissionError(13, "Permission denied", str(target))

    monkeypatch.setattr(experiment, "_replace_file", refuse)
    report = run(panel(4), path, log_path=log, dry_run=False, transport=gmail())
    assert report.sent == 4 and set(statuses(path).values()) == {"not_sent"}
    assert "could not record contact status" in caplog.text
    fake_smtp.failures = [smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded")]
    with pytest.raises(AccountRefusedError):  # the run's own error is the one raised
        run(panel(4), path, log_path=tmp_path / "other.jsonl", dry_run=False, transport=gmail())


def test_exclude_before_assignment(tmp_path):
    path = tmp_path / "assignments.csv"
    rows = panel(14)  # 7 per stratum
    excluded = ["p0@example.org", "p3@example.org"]  # one from each stratum
    report = run(rows, path, exclude=excluded, exclude_before_assignment=True)
    assert set(statuses(path)) == {r["email"] for r in rows} - set(excluded)
    assert [n for _, _, n in report.balance()] == [3, 3, 3, 3]  # exact among the 12 left
    assert len(report.assignments) == 12
    for r in report.results:
        if r.to in excluded:
            assert (r.status, r.detail.split(" (")[0], r.variant) == ("skipped", "excluded", None)
    assert json.loads(design_path(path).read_text(encoding="utf-8"))["exclude_before_assignment"] is True
    with pytest.raises(ValueError, match=r"exclude_before_assignment .* exclude was not given"):
        run(rows, tmp_path / "other.csv", exclude_before_assignment=True)


def test_unchanged_table_is_not_rewritten(tmp_path, monkeypatch):
    path = tmp_path / "assignments.csv"
    run(panel(6), path)
    monkeypatch.setattr(experiment, "_replace_file", lambda *args: pytest.fail("rewrote an unchanged file"))
    run(panel(6), path)


def with_ids(rows):
    return [dict(r, pid=f"id{i}") for i, r in enumerate(rows)]


def test_id_field_is_the_unit():
    rows = with_ids(panel(10))
    first = {r.id: r.variant for r in run(rows, None, id_field="pid").results}
    moved = [dict(r, email=f"new{i}@example.org") for i, r in enumerate(rows)]
    assert {r.id: r.variant for r in run(moved, None, id_field="pid").results} == first
    twin = [*rows, dict(rows[0], email="p0.home@example.org")]
    results = run(twin, None, id_field="pid").results
    assert results[-1].id == "id0" and results[-1].variant == results[0].variant
    rows[3]["pid"] = " "
    with pytest.raises(DataError, match="row 4: the id column 'pid'"):
        run(rows, None, id_field="pid")


def log_records(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_id_in_log_and_table(tmp_path, fake_smtp):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    rows = with_ids(panel(4))
    report = run(rows, path, id_field="pid", log_path=log, dry_run=False, transport=gmail())
    assert [r.id for r in report.results] == ["id0", "id1", "id2", "id3"]
    messages = [r for r in log_records(log) if r.get("type") in (None, "message", "sending")]
    assert len(messages) == 8 and all(r["id"] == f"id{r['to'][1]}" for r in messages)
    header = next(csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert header == ["id", "variant", "dept", "seed", "block", "status"]
    assert "@" not in path.read_text(encoding="utf-8")
    assert {r["id"]: r["status"] for r in read_assignments(path)} == {f"id{i}": "sent" for i in range(4)}
    assert json.loads(design_path(path).read_text(encoding="utf-8"))["unit"] == "id"
    with pytest.raises(DataError, match="is keyed by id: pass id_field"):
        run(rows, path)
    # Without an experiment the id is logged too; without id_field no record has one.
    other = tmp_path / "other.jsonl"
    mail_merge(CONTROL, rows, sender=SENDER, id_field="pid", log_path=other, dry_run=False, transport=gmail())
    assert {r.get("id") for r in log_records(other) if r.get("to")} == {"id0", "id1", "id2", "id3"}
    plain = tmp_path / "plain.jsonl"
    mail_merge(CONTROL, rows, sender=SENDER, log_path=plain, dry_run=False, transport=gmail())
    assert not any("id" in r for r in log_records(plain))


def test_variants_from_an_id_table(tmp_path):
    path = tmp_path / "assignments.csv"
    rows = with_ids(panel(6))
    first = {r.id: r.variant for r in run(rows, path, id_field="pid").results}
    moved = [dict(r, email=f"new{i}@example.org") for i, r in enumerate(rows)]
    report = mail_merge([CONTROL, PERSONAL], moved, sender=SENDER, variants_from=path, id_field="pid")
    assert {r.id: r.variant for r in report.results} == first
    with pytest.raises(DataError, match="is keyed by id: pass id_field"):
        mail_merge([CONTROL, PERSONAL], moved, sender=SENDER, variants_from=path)


def team_rows(teams, size=3, depts=("bio",)):
    return [
        {"email": f"t{t}m{m}@example.org", "first_name": "X", "dept": depts[t % len(depts)], "team": f"T{t}"}
        for t in range(teams)
        for m in range(size)
    ]


def test_cluster_members_share_an_arm_and_new_members_join_it(tmp_path):
    path = tmp_path / "assignments.csv"
    report = run(team_rows(6), path, cluster_field="team")
    arm_of = {}
    for a in report.assignments:
        assert arm_of.setdefault(a.cluster, a.variant) == a.variant
    assert sorted(arm_of.values()) == ["control"] * 3 + ["personal"] * 3
    header = next(csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert header == ["address", "cluster", "variant", "dept", "seed", "block", "status"]
    joining = {"email": "t0new@example.org", "first_name": "X", "dept": "bio", "team": "T0"}
    report = run([*team_rows(6), joining], path, cluster_field="team")
    assert report.results[-1].variant == arm_of["T0"]
    assert read_assignments(path)[-1] == {
        "address": "t0new@example.org",
        "cluster": "T0",
        "variant": arm_of["T0"],
        "dept": "bio",
        "seed": "7",
        "block": "1",
        "status": "not_sent",
    }
    assert not any("new unit" in i.message for i in report.issues)
    with pytest.raises(DataError, match="cluster 'T0' is in stratum \\('bio',\\) in .* and this row puts it in"):
        others = [r for r in team_rows(6) if r["team"] != "T0"]
        run([*others, dict(joining, email="t0x@example.org", dept="chem")], path, cluster_field="team")
    with pytest.raises(DataError, match="was made with cluster_field 'team' and this run has None"):
        run(team_rows(6), path)


def test_holdout_is_recorded_and_never_sent(tmp_path, fake_smtp):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    rows = panel(12)
    held = [
        a.address for a in run(rows, None, templates=(CONTROL,), holdout_weight=1).assignments if a.variant == "holdout"
    ]
    assert len(held) == 6
    report = run(
        rows,
        path,
        templates=(CONTROL,),
        holdout_weight=1,
        limit=6,
        exclude=[held[0]],
        log_path=log,
        dry_run=False,
        transport=gmail(),
    )
    sent = {m["To"] for m in fake_smtp.instances[0].sent}
    assert sent == {r["email"] for r in rows} - set(held)  # the limit counts the six template rows only
    for r in report.results:
        if r.to in held:  # the holdout comes before the exclusion list
            assert (r.status, r.detail, r.variant) == ("skipped", "holdout: the no-contact arm", "holdout")
        else:
            assert (r.status, r.variant) == ("sent", "control")
    records = log_records(log)
    assert not any(r.get("to") in held for r in records)
    (end,) = [r for r in records if r.get("type") == "run_end"]
    assert end["skipped"] == {"holdout: the no-contact arm": 6}
    assert statuses(path) == {r["email"]: "holdout" if r["email"] in held else "sent" for r in rows}
    record = json.loads(design_path(path).read_text(encoding="utf-8"))
    assert record["arms"] == ["control", "holdout"] and record["weights"] == ["1", "1"]
    assert list(record["templates"]) == ["control"]


def test_holdout_with_weights_and_a_reminder(tmp_path):
    path = tmp_path / "assignments.csv"
    report = run(panel(12), path, holdout_weight="1/2", weights=[1, 1])
    for stratum, arm, n in report.balance():  # 6 per stratum at 1:1:1/2 is 2.4, 2.4 and 1.2
        assert n in ((1, 2) if arm == "holdout" else (2, 3)), (stratum, arm, n)
    first = arms(path)
    winner = Template(subject="Winner", text="The winning text.", name="winner")
    mapping = {"control": "", "personal": "", "holdout": "winner"}
    report = mail_merge([winner], panel(12), sender=SENDER, variants_from=path, variant_map=mapping)
    assert {r.to for r in report.results if r.status == "dry_run"} == {a for a, v in first.items() if v == "holdout"}
    report = mail_merge([CONTROL, PERSONAL], panel(12), sender=SENDER, variants_from=path)
    assert {r.to for r in report.results if r.detail == "holdout: the no-contact arm"} == {
        a for a, v in first.items() if v == "holdout"
    }


def test_holdout_name_reserved():
    named = Template(subject="x", text="x", name="holdout")
    with pytest.raises(ValueError, match="a template is named 'holdout'"):
        mail_merge([CONTROL, named], panel(4), sender=SENDER, seed=1, holdout_weight=1)


def test_skip_details_put_the_arm_before_the_log(tmp_path):
    path, log = tmp_path / "assignments.csv", tmp_path / "log.jsonl"
    run(panel(6), path)
    control = sorted(a for a, v in arms(path).items() if v == "control")
    sent = {"to": control[0], "status": "sent", "variant": "remind_a", "message_id": "<1@example.org>"}
    log.write_text(json.dumps(sent) + "\n", encoding="utf-8")
    mapping = {"control": "", "personal": "remind_b"}
    report = mail_merge(
        [REMIND_B], panel(6), sender=SENDER, variants_from=path, variant_map=mapping, log_path=log, resume=True
    )
    (first,) = [r for r in report.results if r.to == control[0]]
    assert first.detail == "arm 'control' is not sent in this run (variant_map)"
