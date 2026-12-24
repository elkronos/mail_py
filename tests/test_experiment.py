import csv
import hashlib
import io
import json
import random
from collections import Counter
from decimal import Decimal
from fractions import Fraction

import pytest

from email_merge_tool import DataError, assign_variants, design_path, read_assignments, write_assignments
from email_merge_tool._spreadsheet import guard, unguard
from email_merge_tool.experiment import _allocate, _rng_key, _weights


def make(n, strata=("a", "b")):
    return [{"email": f"p{i}@example.org", "grp": strata[i % len(strata)]} for i in range(n)]


def test_reproducible_and_order_independent():
    rows = make(50)
    first = {a.address: a.variant for a in assign_variants(rows, ["A", "B"], seed=7)}
    shuffled = rows[:]
    random.Random(1).shuffle(shuffled)
    second = {a.address: a.variant for a in assign_variants(shuffled, ["A", "B"], seed=7)}
    assert first == second
    other = {a.address: a.variant for a in assign_variants(rows, ["A", "B"], seed=8)}
    assert other != first


def test_int_and_str_seed_agree():
    rows = make(10)
    assert assign_variants(rows, ["A", "B"], seed=5) == assign_variants(rows, ["A", "B"], seed="5")


@pytest.mark.parametrize("n", [1, 2, 3, 7, 101])
def test_balance_within_one(n):
    counts = Counter(a.variant for a in assign_variants(make(n, ("x",)), ["A", "B", "C"], seed=1))
    sizes = [counts.get(v, 0) for v in "ABC"]
    assert sum(sizes) == n and max(sizes) - min(sizes) <= 1


def test_stratified_balance():
    rows = make(40, ("a", "a", "a", "b"))  # 30 in a, 10 in b
    result = assign_variants(rows, ["A", "B"], seed=3, strata="grp")
    by = Counter((a.stratum[0], a.variant) for a in result)
    assert by[("a", "A")] == by[("a", "B")] == 15
    assert by[("b", "A")] == by[("b", "B")] == 5


def test_weights():
    counts = Counter(a.variant for a in assign_variants(make(30, ("x",)), ["A", "B"], seed=1, weights=[2, 1]))
    assert counts == {"A": 20, "B": 10}


def test_randomness_is_not_degenerate():
    # Across seeds, a given person should land in each arm sometimes.
    rows = make(20, ("x",))
    arms = {assign_variants(rows, ["A", "B"], seed=s)[0].variant for s in range(20)}
    assert arms == {"A", "B"}


def test_bad_arguments():
    with pytest.raises(ValueError):
        assign_variants(make(4), ["A"], seed=1)
    with pytest.raises(ValueError):
        assign_variants(make(4), ["A", "A"], seed=1)
    with pytest.raises(ValueError):
        assign_variants(make(4), ["A", "B"], seed=1, weights=[1, 0])
    with pytest.raises(ValueError, match="stratification"):
        assign_variants(make(4), ["A", "B"], seed=1, strata="nope")


def test_write_assignments(tmp_path):
    result = assign_variants(make(4), ["A", "B"], seed=9, strata="grp")
    path = tmp_path / "a.csv"
    write_assignments(path, result, seed=9, strata="grp")
    rows = list(csv.DictReader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert list(rows[0]) == ["address", "variant", "grp", "seed", "block", "status"]
    assert len(rows) == 4 and rows[0]["seed"] == "9" and {r["status"] for r in rows} == {"not_sent"}
    record = json.loads(design_path(path).read_text(encoding="utf-8"))
    assert set(record) == {
        "format",
        "algorithm",
        "seed",
        "seed_sha256",
        "arms",
        "weights",
        "strata",
        "to_field",
        "unit",
        "id_field",
        "cluster_field",
        "exclude_before_assignment",
        "excel_safe",
        "templates",
        "blocks",
    }
    assert record["seed"] == "9" and record["strata"] == ["grp"] and record["unit"] == "address"
    assert record["seed_sha256"] == hashlib.sha256(b"9").hexdigest()
    (block,) = record["blocks"]
    assert block["block"] == 1 and block["units"] == 4 and block["algorithm"] == "assign-v2"
    assert sorted(block["counts"]) == [[["a"], "A", 1], [["a"], "B", 1], [["b"], "A", 1], [["b"], "B", 1]]
    assert read_assignments(path) == rows


def test_rewriting_the_same_table_changes_nothing(tmp_path):
    result = assign_variants(make(6), ["A", "B"], seed=9)
    path = tmp_path / "a.csv"
    write_assignments(path, result, seed=9, design={"weights": ["1", "1"]})
    before = path.read_bytes(), design_path(path).read_bytes()
    write_assignments(path, result, seed=9, design={"weights": ["1", "1"]})
    assert (path.read_bytes(), design_path(path).read_bytes()) == before


@pytest.mark.parametrize("name", ["variant", "seed", "status", "address", "block"])
def test_reserved_strata_names_refused(tmp_path, name):
    # 0.2.0 wrote a header such as address,variant,variant,seed.
    rows = [{"email": f"p{i}@example.org", name: "x"} for i in range(4)]
    result = assign_variants(rows, ["A", "B"], seed=1, strata=name)
    with pytest.raises(ValueError, match=f"strata column '{name}' has the name of an assignment table column"):
        write_assignments(tmp_path / "a.csv", result, seed=1, strata=name)
    assert not (tmp_path / "a.csv").exists()


def test_stratum_values_must_match_strata_names(tmp_path):
    result = assign_variants(make(4), ["A", "B"], seed=1, strata="grp")
    with pytest.raises(ValueError, match="1 stratum value"):
        write_assignments(tmp_path / "a.csv", result, seed=1)


def test_write_assignments_refuses_to_change_arms(tmp_path):
    path = tmp_path / "a.csv"
    first = assign_variants(make(20), ["A", "B"], seed=1)
    write_assignments(path, first, seed=1)
    before = path.read_bytes()
    other = assign_variants(make(20), ["A", "B"], seed=2)
    changed = sum(a.variant != b.variant for a, b in zip(first, other, strict=True))
    with pytest.raises(ValueError, match=f"would change the arm of {changed} unit"):
        write_assignments(path, other, seed=2)
    assert path.read_bytes() == before
    write_assignments(path, other, seed=2, overwrite=True)
    assert [r["variant"] for r in read_assignments(path)] == [a.variant for a in other]


def test_formula_cells_are_guarded_and_read_back(tmp_path):
    rows = [
        {"email": "=1+1@example.org", "g": "@SUM(1)"},
        {"email": "b@example.org", "g": "-3"},
        {"email": "c@example.org", "g": "'q"},
        {"email": "d@example.org", "g": "plain"},
    ]
    result = assign_variants(rows, ["A", "B"], seed=1, strata="g")
    path = tmp_path / "a.csv"
    write_assignments(path, result, seed=1, strata="g")
    raw = list(csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert [r[0] for r in raw[1:]] == ["'=1+1@example.org", "b@example.org", "c@example.org", "d@example.org"]
    assert [r[2] for r in raw[1:]] == ["'@SUM(1)", "'-3", "''q", "plain"]
    back = read_assignments(path)
    assert [r["address"] for r in back] == ["=1+1@example.org", "b@example.org", "c@example.org", "d@example.org"]
    assert [r["g"] for r in back] == ["@SUM(1)", "-3", "'q", "plain"]
    write_assignments(path, result, seed=1, strata="g", excel_safe=False, overwrite=True)
    raw = list(csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline="")))
    assert [r[2] for r in raw[1:]] == ["@SUM(1)", "-3", "'q", "plain"]
    assert [r["g"] for r in read_assignments(path)] == ["@SUM(1)", "-3", "'q", "plain"]


def test_guard_round_trip():
    cells = ["=1+1@x.example", "@SUM(1)", "-3", "+4", "\tx", "\rx", "'quoted", "''x", "plain", "", "a=b"]
    assert [unguard(guard(c)) for c in cells] == cells
    assert guard(None) == "" and guard(7) == "7"


def test_a_table_from_0_2_0_is_read_as_written(tmp_path):
    path = tmp_path / "a.csv"
    path.write_text("address,variant,g,seed\nann@example.org,A,'q,7\n", encoding="utf-8")
    assert read_assignments(path) == [{"address": "ann@example.org", "variant": "A", "g": "'q", "seed": "7"}]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("address,variant,g,g\nann@example.org,A,x,y\n", "line 1: the column 'g' is in the header twice"),
        ("address,arm\nann@example.org,A\n", "line 1: an assignment table needs a 'variant' column"),
        ("variant,seed\nA,1\n", "line 1: an assignment table needs a 'variant' column and an 'address' or 'id'"),
        ("address,variant,seed\nann@example.org,A,1\nbo@example.org,B\n", "line 3 has 2 cells and the header has 3"),
        ('address,variant\nann@example.org,"A\n', "line"),
        ("", "is empty"),
    ],
)
def test_read_assignments_rejects_malformed(tmp_path, text, error):
    path = tmp_path / "a.csv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DataError, match=error):
        read_assignments(path)


@pytest.mark.parametrize("n", range(1, 7))
def test_leftover_slots_follow_weights_at_every_size(n):
    # 0.2.0 gave the one unit of a stratum to the first arm under 2:1 every time.
    rows = make(n, ("x",))
    arms = Counter(a.variant for s in range(600) for a in assign_variants(rows, ["A", "B"], seed=s, weights=[2, 1]))
    assert abs(arms["A"] / (600 * n) - 2 / 3) < 0.04


def test_arm_sizes_are_floor_or_ceiling_of_the_target():
    for n in range(1, 12):
        for seed in range(20):
            counts = Counter(a.variant for a in assign_variants(make(n, ("x",)), "ABC", seed=seed, weights=[3, 2, 1]))
            for arm, weight in zip("ABC", [3, 2, 1], strict=True):
                assert counts[arm] in (n * weight // 6, -(-n * weight // 6))


def test_equivalent_weights_agree():
    # 0.2.0 rounded [1, 3] and [0.1, 0.3] differently (n=2, seed 2).
    spellings = [[1, 3], [0.1, 0.3], ["1", "3"], [Fraction(1, 4), Fraction(3, 4)], [Decimal("0.5"), Decimal("1.5")]]
    for n in range(1, 31):
        units = [f"u{i}" for i in range(n)]
        for seed in range(30):
            dealt = {tuple(_allocate(units, "AB", _weights(w, 2), str(seed), 1, ()).items()) for w in spellings}
            assert len(dealt) == 1, (n, seed)
    rows = make(7)
    assert len({tuple(assign_variants(rows, "AB", seed=2, weights=w)) for w in spellings}) == 1


def test_rng_key_is_unambiguous():
    assert _rng_key("s", 1, ("a|b", "c")) != _rng_key("s", 1, ("a", "b|c"))
    assert _rng_key("s", 1, ("a",)) != _rng_key("s", 2, ("a",))


def test_seed_text_is_stripped_and_checked():
    rows = make(12)
    assert assign_variants(rows, ["A", "B"], seed=" 2024 ") == assign_variants(rows, ["A", "B"], seed=2024)
    assert assign_variants(rows, ["A", "B"], seed="2024") == assign_variants(rows, ["A", "B"], seed=2024)
    for bad in ("  ", True, 1.5, None):
        with pytest.raises(ValueError, match="seed"):
            assign_variants(rows, ["A", "B"], seed=bad)


BAD_WEIGHTS = [[1, float("nan")], [1, float("inf")], [1, -1], [1, 0], [1, "x"], [1, "1/0"], [1, True], [1], "21"]


@pytest.mark.parametrize("weights", BAD_WEIGHTS)
def test_bad_weights(weights):
    with pytest.raises(ValueError, match="weights"):
        assign_variants(make(4), ["A", "B"], seed=1, weights=weights)


def test_no_shuffle(monkeypatch):
    # random.shuffle's algorithm is not guaranteed across Python versions; random() is.
    def refuse(self, x):
        raise AssertionError("shuffle used")

    monkeypatch.setattr(random.Random, "shuffle", refuse)
    assert len(assign_variants(make(9), ["A", "B", "C"], seed=1, weights=[2, 1, 1])) == 9


def test_golden_assignment():
    # Pins the algorithm: a change to this digest changes everyone's arms for a given seed.
    rows = [{"email": f"person{i}@example.org", "dept": "abc"[i % 3], "year": str(i % 4 + 1)} for i in range(500)]
    result = assign_variants(rows, ["A", "B", "C"], seed="golden", strata=["dept", "year"], weights=[2, 1, 1])
    lines = "".join(f"{a.address},{a.variant},{'|'.join(a.stratum)}\n" for a in result)
    assert hashlib.sha256(lines.encode()).hexdigest() == GOLDEN


GOLDEN = "fcdcc9f37f4f8b19f53366f876079ea2614741379f7f6ea72867d1ddc384b060"


def test_duplicate_address_gets_one_arm():
    # 0.2.0 gave each of the two rows its own arm for about half the seeds.
    rows = [{"email": "P0@Example.org"}, {"email": "p0@example.org"}, *make(6)[1:]]
    for seed in range(40):
        result = assign_variants(rows, ["A", "B"], seed=seed)
        assert result[0].variant == result[1].variant
        assert Counter(a.address for a in result)["p0@example.org"] == 2


def test_unit_in_two_strata_is_an_error():
    rows = [{"email": "ann@example.org", "grp": "a"}, {"email": "Ann <ann@example.org>", "grp": "b"}]
    with pytest.raises(ValueError, match=r"address 'ann@example.org' \(rows 1, 2\) spans strata \('a',\) and \('b',\)"):
        assign_variants(rows, ["A", "B"], seed=1, strata="grp")


def test_id_is_the_unit():
    rows = [
        {"email": "ann@example.org", "pid": " 7 "},
        {"email": "ann.home@example.org", "pid": "7"},
        *({"email": f"p{i}@example.org", "pid": str(i)} for i in range(10)),
    ]
    for seed in range(20):
        result = assign_variants(rows, ["A", "B"], seed=seed, id_field="pid")
        assert result[0].variant == result[1].variant and result[0].id == result[1].id == "7"
    other = [dict(r, email=f"new{i}@example.org") for i, r in enumerate(rows)]
    assert [a.variant for a in assign_variants(other, "AB", seed=3, id_field="pid")] == [
        a.variant for a in assign_variants(rows, "AB", seed=3, id_field="pid")
    ]
    with pytest.raises(ValueError, match="row 3: the id column 'pid'"):
        assign_variants([*rows[:2], {"email": "x@example.org", "pid": " "}], "AB", seed=1, id_field="pid")
    with pytest.raises(ValueError, match="address 'ann@example.org' .* belongs to two ids: '7' and '8'"):
        assign_variants([*rows, {"email": "ann@example.org", "pid": "8"}], "AB", seed=1, id_field="pid")


def teams(sizes, strata=None):
    rows = []
    for t, size in enumerate(sizes):
        for m in range(size):
            row = {"email": f"t{t}m{m}@example.org", "team": f"T{t}"}
            if strata:
                row["dept"] = strata[t % len(strata)]
            rows.append(row)
    return rows


def test_cluster_members_share_an_arm():
    for seed in range(10):
        result = assign_variants(teams([3] * 10), ["A", "B"], seed=seed, cluster_field="team")
        arm = {}
        for a in result:
            assert arm.setdefault(a.cluster, a.variant) == a.variant
        assert Counter(arm.values()) == {"A": 5, "B": 5}


def test_uneven_clusters_balance_clusters_not_people():
    sizes = [1, 2, 3, 4, 5, 6, 7]
    for seed in range(10):
        result = assign_variants(teams(sizes), ["A", "B"], seed=seed, cluster_field="team")
        clusters = Counter(dict.fromkeys((a.cluster, a.variant) for a in result))
        per_arm = Counter(arm for _, arm in clusters)
        assert abs(per_arm["A"] - per_arm["B"]) <= 1


def test_cluster_spanning_strata_is_an_error():
    rows = teams([2, 2], strata=["Bio", "Chem"])
    rows[1]["dept"] = "Chem"
    with pytest.raises(ValueError, match=r"cluster 'T0' \(rows 1, 2\) spans strata \('Bio',\) and \('Chem',\)"):
        assign_variants(rows, ["A", "B"], seed=1, strata="dept", cluster_field="team")
    rows = teams([2, 2]) + [{"email": "t0m0@example.org", "team": "T1"}]
    with pytest.raises(ValueError, match="address 't0m0@example.org' .* belongs to two clusters"):
        assign_variants(rows, ["A", "B"], seed=1, cluster_field="team")
