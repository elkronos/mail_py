"""Reproducible random assignment of recipients to message variants.

Randomized message experiments ("A/B tests") are the standard design for
learning which wording, subject line, or sender works better, and have a long
history in survey methodology (see the documentation's *Experiments* page for
references). This module provides what is needed to run them defensibly:

* **Reproducibility**: the assignment is a pure function of its inputs, listed
  below. Re-ordering the input file does not change who gets what.
* **Balance**: within each stratum, every arm gets the whole part of its share
  of the units, and the leftover places go to arms with probabilities equal to
  the fractions left over, so each arm's expected share is exactly its weight
  over the total at every stratum size (complete randomization with fixed arm
  sizes, rather than a coin flip per person).
* **Stratification** (blocking) on one or more columns, so that, for example,
  each department or each prior-response group is split evenly across arms.
* **Units**: rows that share a unit get one arm. The unit is the address,
  or the value of ``id_field`` (a participant id), or the value of
  ``cluster_field`` (a team or household randomized as a whole).
* **An auditable record**: :func:`write_assignments` exports who was assigned to
  which arm, with the seed, for the analysis stage.

The result depends on exactly these inputs: the seed as text with surrounding
spaces removed (``2024``, ``"2024"`` and ``" 2024 "`` agree); the unit keys
(normalized addresses, ids or cluster values) and which stratum each is in;
the strata columns in order and their values as written; the arm names in
order; the weights as a ratio (``[2, 1]``, ``[0.5, 0.25]`` and ``["2", "1"]``
agree); the block number; and the algorithm, :data:`ALGORITHM`. It uses only
SHA-256 and ``random.Random(str).random()``, which Python keeps stable across
versions.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import numbers
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from . import _files
from .data import normalize_address

__all__ = ["ALGORITHM", "Assignment", "assign_variants", "write_assignments"]

#: The assignment algorithm. It is part of every assignment's inputs, and the
#: design record names it, so a later version can tell which one made a table.
ALGORITHM = "assign-v2"

Weight = int | float | str | Fraction | Decimal


@dataclass(frozen=True)
class Assignment:
    """The arm assigned to one recipient.

    Attributes:
        address: The recipient's normalized address.
        variant: The arm.
        stratum: The values of the strata columns, in order.
        id: The participant id, with ``id_field``.
        cluster: The cluster, with ``cluster_field``.
        block: The randomization block: 1, or a later number for units added
            to an existing assignment table.
    """

    address: str
    variant: str
    stratum: tuple[str, ...]
    id: str | None = None
    cluster: str | None = None
    block: int = 1


def _seed_text(seed: object) -> str:
    """The seed as the text the assignment uses: an integer's digits, or a string without surrounding spaces."""
    if isinstance(seed, bool) or not isinstance(seed, (numbers.Integral, str)):
        raise ValueError(f"seed (--seed) must be an integer or text, got {seed!r}")
    text = str(int(seed)) if isinstance(seed, numbers.Integral) else seed.strip()
    if not text:
        raise ValueError("seed (--seed) is empty; give an integer or a word, such as 2024")
    return text


def _weight(value: object) -> Fraction:
    """One weight as an exact fraction: floats by their shortest repr, so 0.1 is 1/10."""
    if isinstance(value, bool):
        raise TypeError("a bool is not a weight")
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        return Fraction(value.strip())
    if isinstance(value, (numbers.Rational, Decimal)):
        return Fraction(value)
    raise TypeError(f"{type(value).__name__} is not a weight")


def _weights(weights: Sequence[Weight] | None, count: int, what: str = "arm") -> list[Fraction]:
    """Check ``weights`` and return them as fractions; ``None`` gives equal weights.

    Raises:
        ValueError: a weight that is not a finite number above 0 (a bool, NaN,
            0, "x"), or not one weight per ``what``.
    """
    if weights is None:
        return [Fraction(1)] * count
    if isinstance(weights, (str, bytes)):
        raise ValueError(f"weights must be a list of positive numbers, one per {what}, got {weights!r}")
    result: list[Fraction] = []
    for value in weights:
        try:
            weight = _weight(value)
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            weight = Fraction(0)
        if weight <= 0:
            raise ValueError(f"weights must be positive numbers, one per {what}: got {value!r}")
        result.append(weight)
    if len(result) != count:
        raise ValueError(f"weights must be positive numbers, one per {what}: got {len(result)} for {count}")
    return result


def _columns(strata: str | Sequence[str] | None) -> list[str]:
    return [strata] if isinstance(strata, str) else list(strata or [])


def _target_counts(n: int, weights: Sequence[Fraction], rng: random.Random) -> list[int]:
    """Arm sizes for ``n`` units: the whole part of each arm's exact share, plus leftover places.

    The leftover places are drawn by systematic sampling over the fractional
    parts, in an order drawn at random: arm ``i`` gets one more unit with
    probability equal to its fractional part, so its expected size is exactly
    ``n * w_i / total``, and every size is the floor or the ceiling of that.
    """
    total = sum(weights, Fraction(0))
    exact = [n * w / total for w in weights]
    counts = [math.floor(x) for x in exact]
    order = sorted(range(len(weights)), key=lambda i: rng.random())
    start = Fraction(rng.random())
    cumulative = Fraction(0)
    for i in order:
        low, cumulative = cumulative, cumulative + exact[i] - counts[i]
        counts[i] += math.ceil(cumulative - start) - math.ceil(low - start)
    return counts


def _rng_key(seed_text: str, block: int, stratum: Sequence[str]) -> str:
    """The text that seeds one stratum's random numbers; JSON keeps ("a|b", "c") apart from ("a", "b|c")."""
    return json.dumps([ALGORITHM, seed_text, block, *stratum])


def _unit_order(seed_text: str, unit: str) -> str:
    return hashlib.sha256(json.dumps([seed_text, unit]).encode("utf-8")).hexdigest()


def _allocate(
    units: Sequence[str],
    arms: Sequence[str],
    weights: Sequence[Fraction],
    seed_text: str,
    block: int,
    stratum: tuple[str, ...],
) -> dict[str, str]:
    """Assign the units of one stratum to arms; the result does not depend on the order of ``units``."""
    members = sorted(units, key=lambda unit: _unit_order(seed_text, unit))
    rng = random.Random(_rng_key(seed_text, block, stratum))  # noqa: S311 (reproducibility, not security)
    counts = _target_counts(len(members), weights, rng)
    labels = [arm for arm, count in zip(arms, counts, strict=True) for _ in range(count)]
    # Shuffle with a sort keyed by random(): Python keeps random() stable
    # across versions, and not shuffle().
    dealt = [label for _, label in sorted(zip([rng.random() for _ in labels], labels, strict=True))]
    return dict(zip(members, dealt, strict=True))


@dataclass
class _Units:
    """The randomization unit, row key and stratum of each record, and the problems found."""

    address: list[str] = field(default_factory=list)  # normalized
    key: list[str] = field(default_factory=list)  # the table row key: the id, or the address
    unit: list[str] = field(default_factory=list)  # the cluster, or the row key
    stratum: list[tuple[str, ...]] = field(default_factory=list)
    id: list[str | None] = field(default_factory=list)
    cluster: list[str | None] = field(default_factory=list)
    problems: list[tuple[int | None, str]] = field(default_factory=list)  # (row, message); rows count from 1


def _rows(rows: Sequence[int]) -> str:
    shown = ", ".join(str(r) for r in rows[:10])
    return f"rows {shown}" + (f" and {len(rows) - 10} more" if len(rows) > 10 else "")


def _cell(record: Mapping[str, object], column: str) -> str:
    value = record.get(column)
    return "" if value is None else str(value)


def _units(
    records: Sequence[Mapping[str, object]],
    *,
    to_field: str,
    strata: Sequence[str],
    id_field: str | None = None,
    cluster_field: str | None = None,
) -> _Units:
    """Work out each record's unit.

    The unit is the ``cluster_field`` value if given, else the ``id_field``
    value, else the normalized address, all without surrounding spaces. An
    empty id or cluster, a unit whose rows are in different strata, and an
    address or id under two units are problems.
    """
    found = _Units()
    kind = "cluster" if cluster_field else "id" if id_field else "address"
    for index, record in enumerate(records):
        row = index + 1
        missing = [c for c in strata if c not in record]
        if missing:
            raise ValueError(f"record {row} lacks stratification column(s) {missing}")
        address = normalize_address(_cell(record, to_field))
        pid = _cell(record, id_field).strip() if id_field else None
        cluster = _cell(record, cluster_field).strip() if cluster_field else None
        if id_field and not pid:
            found.problems.append((row, f"the id column {id_field!r} (id_field, --id-field) is empty"))
        if cluster_field and not cluster:
            found.problems.append(
                (row, f"the cluster column {cluster_field!r} (cluster_field, --cluster-field) is empty")
            )
        key = pid or address
        found.address.append(address)
        found.key.append(key)
        found.unit.append(cluster or key)
        found.stratum.append(tuple(_cell(record, c) for c in strata))
        found.id.append(pid)
        found.cluster.append(cluster)
    if found.problems:
        return found
    first: dict[str, int] = {}
    spans: dict[str, set[tuple[str, ...]]] = {}
    rows_of: dict[str, list[int]] = {}
    for index, unit in enumerate(found.unit):
        first.setdefault(unit, index)
        spans.setdefault(unit, set()).add(found.stratum[index])
        rows_of.setdefault(unit, []).append(index + 1)
    for unit, strata_seen in spans.items():
        if len(strata_seen) > 1:
            listed = " and ".join(str(s) for s in sorted(strata_seen))
            found.problems.append((None, f"{kind} {unit!r} ({_rows(rows_of[unit])}) spans strata {listed}"))
    if id_field or cluster_field:
        for label, keys in (("address", found.address), ("id", found.key if id_field and cluster_field else [])):
            owners: dict[str, dict[str, list[int]]] = {}
            for index, value in enumerate(keys):
                owners.setdefault(value, {}).setdefault(found.unit[index], []).append(index + 1)
            for value, units in owners.items():
                if len(units) > 1:
                    rows = sorted(r for rs in units.values() for r in rs)
                    names = " and ".join(repr(u) for u in units)
                    found.problems.append((None, f"{label} {value!r} ({_rows(rows)}) belongs to two {kind}s: {names}"))
    return found


def _problem_text(problems: Sequence[tuple[int | None, str]]) -> str:
    lines = [f"row {row}: {text}" if row is not None else text for row, text in problems[:5]]
    if len(problems) > 5:
        lines.append(f"and {len(problems) - 5} more")
    return "; ".join(lines)


def assign_variants(
    records: Sequence[Mapping[str, str]],
    variants: Sequence[str],
    *,
    seed: int | str,
    to_field: str = "email",
    strata: str | Sequence[str] | None = None,
    weights: Sequence[Weight] | None = None,
    id_field: str | None = None,
    cluster_field: str | None = None,
    block: int = 1,
) -> list[Assignment]:
    """Randomly assign each record to one of ``variants``.

    Rows that share a unit (an address, an id, or a cluster) get one arm.
    Within each stratum, units are ordered by SHA-256 of the seed and the
    unit key, arm sizes are fixed from the weights, and the arm labels are
    dealt in an order drawn from a generator seeded with the algorithm, the
    seed, the block and the stratum values. The result depends only on the
    inputs the module documentation lists.

    Args:
        records: Recipient records (each needs ``to_field``).
        variants: Arm labels, e.g. template names ``["control", "personalized"]``.
            Their order is part of the design.
        seed: An int or a string, compared as text without surrounding spaces.
            Record it: it is what makes the design reproducible.
        to_field: Column holding the address.
        strata: Column name(s) to block on. Randomization is done separately
            within each combination of values.
        weights: Relative allocation, e.g. ``[2, 1]`` for 2:1, as numbers or
            strings such as ``"1/3"``. Only the ratio matters. Defaults to equal.
        id_field: Column with a participant id that is the unit instead of the
            address; rows with one id get one arm.
        cluster_field: Column naming a cluster (a team, a household) that is
            the unit: all its rows get one arm, and arm sizes count clusters.
        block: The randomization block, part of the seeding: 1 for a new
            design, a later number for units added to it.

    Returns:
        One :class:`Assignment` per record, in the same order as ``records``.

    Raises:
        ValueError: fewer than two variants or repeated names, a seed that is
            not an integer or text, weights that are not positive numbers
            (one per variant), an empty id or cluster, or a unit whose rows
            are in different strata.
    """
    arms = list(variants)
    if len(arms) < 2:
        raise ValueError("an experiment needs at least two variants")
    if len(set(arms)) != len(arms):
        raise ValueError("variant names must be unique")
    seed_text = _seed_text(seed)
    fractions = _weights(weights, len(arms), "variant")
    if isinstance(block, bool) or not isinstance(block, int) or block < 1:
        raise ValueError(f"block must be a whole number from 1 up, got {block!r}")
    units = _units(records, to_field=to_field, strata=_columns(strata), id_field=id_field, cluster_field=cluster_field)
    if units.problems:
        raise ValueError(_problem_text(units.problems))
    by_stratum: dict[tuple[str, ...], dict[str, None]] = {}
    for unit, stratum in zip(units.unit, units.stratum, strict=True):
        by_stratum.setdefault(stratum, {})[unit] = None
    arm_of: dict[str, str] = {}
    for stratum, members in by_stratum.items():
        arm_of.update(_allocate(list(members), arms, fractions, seed_text, block, stratum))
    return [
        Assignment(units.address[i], arm_of[units.unit[i]], units.stratum[i], units.id[i], units.cluster[i], block)
        for i in range(len(records))
    ]


def write_assignments(
    path: str | Path,
    assignments: Sequence[Assignment],
    *,
    seed: int | str,
    strata: str | Sequence[str] | None = None,
) -> None:
    """Write assignments to CSV (address, variant, stratum columns, seed) for analysis.

    The file is written in full and then put in place, readable by its owner
    only when it is new (mode 0o600 on POSIX). A symbolic link at ``path`` is
    replaced, never written through.
    """
    strata_cols = [strata] if isinstance(strata, str) else list(strata or [])
    with _files.replace_private(Path(path)) as handle:
        writer = csv.writer(handle)
        writer.writerow(["address", "variant", *strata_cols, "seed"])
        for a in assignments:
            writer.writerow([a.address, a.variant, *a.stratum, seed])
