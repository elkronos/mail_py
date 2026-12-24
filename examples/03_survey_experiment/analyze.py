"""Compare wave-1 response rates between arms, stratum by stratum.

Reads the assignment table and its design record written by wave1.py, and the
list of responders exported from the survey platform (one address per line,
with or without a name). For each arm against the control, the first arm in
the design record, it reports:

* the response rate in each stratum;
* the pooled difference, with Newcombe's (1998) hybrid score interval, which
  behaves well for small samples and rates near 0 or 1;
* the stratum-weighted difference: the differences within strata, weighted by
  stratum size, over the strata where both arms have people, with a
  normal-approximation interval. With equal allocation in every stratum, as
  here, it equals the pooled difference; it differs when strata are split
  unevenly. The normal approximation understates the uncertainty in strata
  as small as these, where many rates are 0 or 1.

People the table records as ``excluded`` were never contacted and are left
out; everyone else counts as randomized (intention to treat), bounced or not.

This toy panel has 24 people, so the intervals are very wide: that is the
honest answer, and a reminder to plan sample sizes before sending.

Run from the repository root (after wave1.py):  python examples/03_survey_experiment/analyze.py
"""

import json
import math
import sys
from pathlib import Path

from email_merge_tool import design_path, load_address_list, read_assignments

Z = 1.959963984540054  # 97.5th percentile of the standard normal


def wilson(successes: int, n: int) -> tuple[float, float]:
    p = successes / n
    centre = (p + Z * Z / (2 * n)) / (1 + Z * Z / n)
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / (1 + Z * Z / n)
    return centre - half, centre + half


def newcombe(x1: int, n1: int, x2: int, n2: int) -> tuple[float, float, float]:
    """Difference p1 - p2 with Newcombe's (1998) method 10 interval."""
    p1, p2 = x1 / n1, x2 / n2
    l1, u1 = wilson(x1, n1)
    l2, u2 = wilson(x2, n2)
    d = p1 - p2
    return d, d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)


def stratified(cells: dict[tuple[str, ...], dict[str, list[bool]]], arm: str, control: str) -> tuple[float, float, int]:
    """Stratum-weighted difference arm - control, its standard error, and how many strata were left out."""
    used = {s: c for s, c in cells.items() if c.get(arm) and c.get(control)}
    total = sum(len(c[arm]) + len(c[control]) for c in used.values())
    if not total:
        return math.nan, math.nan, len(cells)
    d = var = 0.0
    for c in used.values():
        weight = (len(c[arm]) + len(c[control])) / total
        p1, p0 = sum(c[arm]) / len(c[arm]), sum(c[control]) / len(c[control])
        d += weight * (p1 - p0)
        var += weight**2 * (p1 * (1 - p1) / len(c[arm]) + p0 * (1 - p0) / len(c[control]))
    return d, math.sqrt(var), len(cells) - len(used)


def main(here: Path) -> int:
    table = here / "assignments.csv"
    if not table.exists():
        print(f"{table} not found: run wave1.py first", file=sys.stderr)
        return 1
    rows = read_assignments(table)
    record = json.loads(design_path(table).read_text(encoding="utf-8")) if design_path(table).exists() else {}
    if rows and "address" not in rows[0]:
        print(f"{table} is keyed by id; join the responses to it by id", file=sys.stderr)
        return 1
    arms: list[str] = record.get("arms") or list(dict.fromkeys(r["variant"] for r in rows))
    strata: list[str] = record.get("strata", [])
    responded = load_address_list(here / "responded.txt")
    unmatched = sorted(responded - {r["address"] for r in rows})
    counted = [r for r in rows if r.get("status") != "excluded"]

    cells: dict[tuple[str, ...], dict[str, list[bool]]] = {}
    for r in counted:
        stratum = tuple(r[c] for c in strata)
        cells.setdefault(stratum, {}).setdefault(r["variant"], []).append(r["address"] in responded)
    pooled = {arm: [x for c in cells.values() for x in c.get(arm, [])] for arm in arms}

    print(f"{'stratum':<22}" + "".join(f"{arm:>14}" for arm in arms))
    for stratum in sorted(cells):
        shown = [f"{sum(cells[stratum].get(a, []))}/{len(cells[stratum].get(a, []))}" for a in arms]
        print(f"{' / '.join(stratum) or 'all':<22}" + "".join(f"{x:>14}" for x in shown))
    print()
    for arm in arms:
        outcomes = pooled[arm]
        if outcomes:
            print(f"{arm:<13} responded {sum(outcomes)}/{len(outcomes)} = {sum(outcomes) / len(outcomes):.0%}")
        else:
            print(f"{arm:<13} has nobody; left out")
    control = arms[0]
    for arm in arms[1:]:
        if not pooled[arm] or not pooled[control]:
            continue
        p, c = pooled[arm], pooled[control]
        d, low, high = newcombe(sum(p), len(p), sum(c), len(c))
        print(f"{arm} - {control}: {d:+.1%} (95% CI {low:+.1%} to {high:+.1%}), pooled")
        d, se, dropped = stratified(cells, arm, control)
        note = f"; {dropped} stratum/strata left out, where an arm had nobody" if dropped else ""
        print(f"{arm} - {control}: {d:+.1%} (95% CI {d - Z * se:+.1%} to {d + Z * se:+.1%}), stratum-weighted{note}")
    seed = record.get("seed") or (rows[0]["seed"] if rows else "?")
    excluded = len(rows) - len(counted)
    print(f"seed {seed}, {len(counted)} people" + (f", {excluded} excluded and left out" if excluded else ""))
    if unmatched:
        listed = ", ".join(unmatched[:5]) + (" ..." if len(unmatched) > 5 else "")
        print(f"{len(unmatched)} responder(s) are not in the assignment table: {listed}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(__file__).parent))
