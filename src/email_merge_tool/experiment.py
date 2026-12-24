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
import io
import json
import logging
import math
import numbers
import random
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import _files, _spreadsheet
from .data import DataError, Issue, normalize_address
from .templates import Template, template_sha256

logger = logging.getLogger(__name__)

__all__ = [
    "ALGORITHM",
    "HOLDOUT",
    "RESERVED_COLUMNS",
    "Assignment",
    "assign_variants",
    "design_path",
    "read_assignments",
    "write_assignments",
]

#: The assignment algorithm. It is part of every assignment's inputs, and the
#: design record names it, so a later version can tell which one made a table.
ALGORITHM = "assign-v2"

Weight = int | float | str | Fraction | Decimal

#: The name of the no-contact arm that ``holdout_weight`` adds: its people are
#: assigned and recorded, and never sent anything.
HOLDOUT = "holdout"

#: The skip detail of a holdout row.
HOLDOUT_DETAIL = "holdout: the no-contact arm"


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


#: Column names of the assignment table; a strata column may not use one.
RESERVED_COLUMNS = ("address", "address_key", "id", "cluster", "variant", "seed", "block", "status")

#: Table statuses. ``not_sent`` is where every participant starts (``holdout``
#: for the holdout arm, which never changes); the others
#: record what real sends did: ``sent`` and ``uncertain`` (the message may
#: have arrived) are final, ``failed``, ``bounced`` and ``excluded`` (skipped by
#: an exclusion list) change with a later run.
TABLE_STATUSES = ("not_sent", "holdout", "sent", "uncertain", "failed", "bounced", "excluded")


def design_path(path: str | Path) -> Path:
    """Where the design record of the assignment table ``path`` is: the same name plus ``.json``."""
    return Path(f"{path}.json")


@dataclass
class _Row:
    """One row of the assignment table: a participant (address or id) and its arm."""

    key: str
    variant: str
    stratum: tuple[str, ...]
    seed: str
    cluster: str | None = None
    block: int = 1
    status: str = "not_sent"


@dataclass
class _Table:
    """An assignment table and its design record, as read or as about to be written."""

    path: Path
    key: str  # "address" or "id"
    clustered: bool
    strata: list[str]
    rows: dict[str, _Row]  # by row key, in table order
    design: dict[str, Any]
    excel_safe: bool = True
    legacy: bool = False  # read from a table without a block column (version 0.2.0)

    def header(self) -> list[str]:
        return [self.key, *(["cluster"] if self.clustered else []), "variant", *self.strata, "seed", "block", "status"]

    def text(self) -> str:
        cell = _spreadsheet.guard if self.excel_safe else _plain
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow([cell(c) for c in self.header()])
        for row in self.rows.values():
            cluster = [row.cluster] if self.clustered else []
            values = [row.key, *cluster, row.variant, *row.stratum, row.seed, row.block, row.status]
            writer.writerow([cell(v) for v in values])
        return buffer.getvalue()

    def design_text(self) -> str:
        return json.dumps(self.design, indent=2, ensure_ascii=False) + "\n"


def _plain(value: object) -> str:
    return "" if value is None else str(value)


def _check_strata_names(strata: Sequence[str]) -> None:
    for name in strata:
        if name in RESERVED_COLUMNS:
            raise ValueError(
                f"strata column {name!r} has the name of an assignment table column; rename it in the data"
            )
    if len(set(strata)) != len(strata):
        raise ValueError(f"strata columns are given twice: {list(strata)}")


def _blocks(table: _Table, earlier: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """One entry per block in ``table``: entries in ``earlier`` are kept as they are, new ones are counted now."""
    import platform

    from . import __version__

    kept = {entry.get("block"): dict(entry) for entry in earlier if isinstance(entry, Mapping)}
    units: dict[int, dict[str, tuple[tuple[str, ...], str]]] = {}
    for row in table.rows.values():
        unit = row.cluster if row.cluster is not None else row.key
        units.setdefault(row.block, {})[unit] = (row.stratum, row.variant)
    result = []
    for block in sorted(set(units) | {b for b in kept if isinstance(b, int)}):
        if block in kept:
            result.append(kept[block])
            continue
        counts: dict[tuple[tuple[str, ...], str], int] = {}
        for pair in units[block].values():
            counts[pair] = counts.get(pair, 0) + 1
        result.append(
            {
                "block": block,
                "algorithm": ALGORITHM,
                "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "tool_version": __version__,
                "python": platform.python_version(),
                "units": len(units[block]),
                "counts": [[list(stratum), arm, n] for (stratum, arm), n in sorted(counts.items())],
            }
        )
    return result


def _replace_file(path: Path, text: str) -> None:
    """Write ``text`` to a new file next to ``path`` and move it over ``path`` (see ``_files.replace_private``).

    A crash leaves the old file or the new one, never a part. A new file is
    readable by its owner only (mode 0o600 on POSIX), and a symbolic link at
    ``path`` is replaced, never written through.
    """
    with _files.replace_private(path) as handle:
        handle.write(text)


def _save(table: _Table | None) -> None:
    """Write the table and its design record, each only if its text differs from the file's."""
    if table is None:
        return
    for path, text in ((table.path, table.text()), (design_path(table.path), table.design_text())):
        try:
            if path.read_bytes() == text.encode("utf-8"):
                continue
        except OSError:
            pass
        _replace_file(path, text)


def _as_table(
    path: Path,
    assignments: Sequence[Assignment],
    *,
    seed_text: str,
    strata: Sequence[str],
    statuses: Mapping[str, str] | None,
    excel_safe: bool,
) -> _Table:
    _check_strata_names(strata)
    with_id = [a.id is not None for a in assignments]
    if any(with_id) and not all(with_id):
        raise ValueError("some assignments have an id and some do not; a table is keyed by one or the other")
    key = "id" if any(with_id) else "address"
    rows: dict[str, _Row] = {}
    for a in assignments:
        if len(a.stratum) != len(strata):
            raise ValueError(
                f"the assignment of {a.address} has {len(a.stratum)} stratum value(s) and strata names "
                f"{len(strata)} column(s): {list(strata)}; pass the strata= the assignment used"
            )
        row_key = a.id if a.id is not None else a.address
        row = rows.get(row_key)
        if row is not None:
            if row.variant != a.variant:
                raise ValueError(f"{key} {row_key!r} is assigned both {row.variant!r} and {a.variant!r}")
            continue
        status = (statuses or {}).get(row_key, HOLDOUT if a.variant == HOLDOUT else "not_sent")
        rows[row_key] = _Row(row_key, a.variant, a.stratum, seed_text, a.cluster, a.block, status)
    clustered = any(a.cluster is not None for a in assignments)
    return _Table(path, key, clustered, list(strata), rows, {}, excel_safe)


def _default_design(table: _Table, earlier: Mapping[str, Any] | None) -> dict[str, Any]:
    arms = list(dict.fromkeys(row.variant for row in table.rows.values()))
    seed_text = next(iter(table.rows.values())).seed if table.rows else ""
    design: dict[str, Any] = {
        "format": 1,
        "algorithm": ALGORITHM,
        "seed": seed_text,
        "seed_sha256": hashlib.sha256(seed_text.encode("utf-8")).hexdigest(),
        "arms": arms,
        "weights": None,
        "strata": table.strata,
        "to_field": None,
        "unit": table.key,
        "id_field": None,
        "cluster_field": None,
        "exclude_before_assignment": False,
        "excel_safe": table.excel_safe,
        "templates": {},
        "blocks": [],
    }
    earlier_blocks = earlier.get("blocks") if earlier else None
    design["blocks"] = _blocks(table, earlier_blocks if isinstance(earlier_blocks, list) else ())
    return design


def write_assignments(
    path: str | Path,
    assignments: Sequence[Assignment],
    *,
    seed: int | str,
    strata: str | Sequence[str] | None = None,
    statuses: Mapping[str, str] | None = None,
    design: Mapping[str, Any] | None = None,
    excel_safe: bool = True,
    overwrite: bool = False,
) -> None:
    """Write the assignment table (CSV) and its design record (``path`` plus ``.json``).

    The table has one row per participant: ``address`` (or ``id`` when the
    assignments carry ids), ``cluster`` when they carry clusters, ``variant``,
    one column per stratum, ``seed``, ``block`` and ``status``. The design
    record (see :func:`design_path`) lists what determined the assignment:
    the algorithm, seed, arms in order, weights, strata, unit, the template
    digests and, per block, when and with which versions it was made and
    how many units each stratum and arm got.

    Each file is written in full and then moved into place, readable by its
    owner only when it is new (mode 0o600 on POSIX).

    Args:
        path: The CSV file.
        assignments: From :func:`assign_variants`.
        seed: The seed the assignment used.
        strata: The strata columns the assignment used, in order. A column may
            not have the name of a table column (``address``, ``variant``,
            ``seed``, ...).
        statuses: Contact status by row key (the address, or the id);
            ``not_sent`` for any other.
        design: Entries for the design record, such as
            ``{"weights": ["2", "1"]}``; they replace the ones worked out from
            the assignments.
        excel_safe: Put ``'`` before cells that start with ``=``, ``+``,
            ``-``, ``@``, TAB, CR or ``'``, so a spreadsheet shows them as text
            instead of running them as formulas. :func:`read_assignments`
            removes it.
        overwrite: Replace a table at ``path`` even when it gives a
            participant another arm.

    Raises:
        ValueError: the table at ``path`` gives a participant in
            ``assignments`` another arm (and ``overwrite`` is false), a strata
            column has a reserved name, or an assignment does not have one
            value per strata column.
    """
    path = Path(path)
    seed_text = _seed_text(seed)
    table = _as_table(
        path, assignments, seed_text=seed_text, strata=_columns(strata), statuses=statuses, excel_safe=excel_safe
    )
    earlier: dict[str, Any] | None = None
    if path.exists() and not overwrite:
        existing = _read_table(path)
        earlier = existing.design or None
        if existing.key != table.key:
            raise ValueError(
                f"{path} is keyed by {existing.key} and these assignments by {table.key}; "
                "pass overwrite=True to replace it"
            )
        changed = [k for k, row in table.rows.items() if k in existing.rows and existing.rows[k].variant != row.variant]
        if changed:
            first = existing.rows[changed[0]]
            raise ValueError(
                f"writing these assignments would change the arm of {len(changed)} unit(s) already in {path} "
                f"(first: {first.key} from {first.variant!r} to {table.rows[changed[0]].variant!r}); "
                "pass overwrite=True to replace it"
            )
    table.design = _default_design(table, earlier)
    table.design.update(design or {})
    table.design["excel_safe"] = excel_safe
    _save(table)


def read_assignments(path: str | Path) -> list[dict[str, str]]:
    """Read an assignment table written by :func:`write_assignments` (or by version 0.2.0).

    The file is read as UTF-8 (a byte order mark is allowed) with strict CSV
    quoting. Cells are given back as written before the formula guard: the
    leading ``'`` is removed when the design record says ``excel_safe``, or
    when there is no record and the table has a ``block`` column. A 0.2.0
    table (no record, no ``block``) is read as it is.

    Returns:
        One dict per row, keyed by the header.

    Raises:
        DataError: the file is not a table: a header with a column twice, no
            ``variant`` column, neither ``address`` nor ``id``, a row with
            another number of cells than the header, or broken quoting. The
            message names the line.
    """
    path = Path(path)
    record = _read_design(path)
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, strict=True)
            lines: list[tuple[int, list[str]]] = []
            for cells in reader:
                if cells:
                    lines.append((reader.line_num, cells))
    except csv.Error as exc:
        raise DataError(f"{path}: line {reader.line_num}: {exc}") from None
    except UnicodeDecodeError as exc:
        raise DataError(f"{path} is not UTF-8 text: {exc}") from None
    if not lines:
        raise DataError(f"{path} is empty; an assignment table starts with a header line")
    _, header = lines[0]
    if record is not None:
        guarded = bool(record.get("excel_safe"))
    else:
        guarded = "block" in [_spreadsheet.unguard(c) for c in header]
    convert = _spreadsheet.unguard if guarded else str
    header = [convert(c) for c in header]
    seen: set[str] = set()
    for name in header:
        if name in seen:
            raise DataError(f"{path}: line 1: the column {name!r} is in the header twice")
        seen.add(name)
    if "variant" not in seen or not seen & {"address", "id"}:
        raise DataError(f"{path}: line 1: an assignment table needs a 'variant' column and an 'address' or 'id' column")
    rows = []
    for number, cells in lines[1:]:
        if len(cells) != len(header):
            raise DataError(f"{path}: line {number} has {len(cells)} cells and the header has {len(header)}")
        rows.append(dict(zip(header, (convert(c) for c in cells), strict=True)))
    return rows


def _read_design(path: Path) -> dict[str, Any] | None:
    """The design record of the table ``path``, or None if there is none."""
    record_path = design_path(path)
    try:
        text = record_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise DataError(f"cannot read the design record {record_path}: {exc}") from None
    try:
        record = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DataError(f"the design record {record_path} is not valid JSON: {exc}") from None
    if not isinstance(record, dict):
        raise DataError(f"the design record {record_path} is not a JSON object")
    return record


def _read_table(path: Path) -> _Table:
    """Read the table at ``path`` and its design record."""
    record = _read_design(path)
    rows = read_assignments(path)
    header = list(rows[0]) if rows else _header(path)
    key = "id" if "id" in header else "address"
    strata = [c for c in header if c not in RESERVED_COLUMNS]
    table = _Table(path, key, "cluster" in header, strata, {}, record or {}, bool((record or {}).get("excel_safe")))
    table.legacy = "block" not in header
    for number, row in enumerate(rows, start=2):
        raw = row[key].strip()
        row_key = normalize_address(raw) if key == "address" else raw
        if not row_key:
            raise DataError(f"{path}: line {number}: the {key} column is empty")
        try:
            block = int(row.get("block") or 1)
        except ValueError:
            raise DataError(f"{path}: line {number}: block {row['block']!r} is not a whole number") from None
        if row_key in table.rows:
            raise DataError(f"{path}: line {number}: {key} {raw!r} is in the table twice")
        table.rows[row_key] = _Row(
            row_key,
            row["variant"],
            tuple(row[c] for c in strata),
            row.get("seed", ""),
            row.get("cluster") if table.clustered else None,
            block,
            row.get("status") or "not_sent",
        )
    return table


def _header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        first = next(csv.reader(handle, strict=True), [])
    return [_spreadsheet.unguard(c) for c in first]


def _check_options(
    template_count: int,
    *,
    seed: object,
    strata: str | Sequence[str] | None,
    weights: Sequence[Weight] | None,
    variant_field: str | None,
    assignments_path: object,
    variants_from: object = None,
    variant_map: Mapping[str, str] | None = None,
    exclude_before_assignment: bool = False,
    exclude: object = None,
    cluster_field: str | None = None,
    holdout_weight: Weight | None = None,
    template_names: Sequence[str] = (),
) -> None:
    """Refuse experiment options that contradict each other or that the chosen design would ignore.

    Raises:
        ValueError: naming each parameter and its command-line option.
    """
    if seed is not None and variant_field is not None:
        raise ValueError(
            "use either seed (--seed) for random assignment or variant_field (--variant-field) for arms "
            "you assigned yourself, not both"
        )
    if variants_from is not None and (seed is not None or variant_field is not None):
        given = "seed (--seed)" if seed is not None else "variant_field (--variant-field)"
        raise ValueError(f"variants_from (--variants-from) takes the arms from a table; leave out {given}")
    if variant_map is not None and variants_from is None:
        raise ValueError(
            "variant_map (--variant-map) renames the arms of an assignment table, and variants_from "
            "(--variants-from) was not given"
        )
    if template_count > 1 and seed is None and variant_field is None and variants_from is None:
        raise ValueError(
            "several templates given: pass seed (--seed) for random assignment, variant_field "
            "(--variant-field) to name each row's template, or variants_from (--variants-from) to take the "
            "arms from an assignment table"
        )
    unused = [
        name
        for name, given in (
            ("strata (--strata)", bool(strata)),
            ("weights (--weights)", weights is not None),
            ("holdout_weight (--holdout-weight)", holdout_weight is not None),
            ("assignments_path (--assignments)", assignments_path is not None),
            ("cluster_field (--cluster-field)", cluster_field is not None),
            ("exclude_before_assignment (--exclude-before-assignment)", exclude_before_assignment),
        )
        if given
    ]
    if seed is None and unused:
        listed = " and ".join(unused) if len(unused) < 3 else ", ".join(unused[:-1]) + " and " + unused[-1]
        where = ""
        if variant_field is not None:
            where = "; with variant_field (--variant-field) the arms come from that column"
        elif variants_from is not None:
            where = "; with variants_from (--variants-from) the arms come from that table"
        raise ValueError(f"{listed} only apply to random assignment, which needs seed (--seed){where}")
    if seed is None:
        return
    if exclude_before_assignment and exclude is None:
        raise ValueError(
            "exclude_before_assignment (--exclude-before-assignment) leaves the addresses of exclude (--exclude) "
            "out of the assignment, and exclude was not given"
        )
    _seed_text(seed)
    if template_count < 2 and holdout_weight is None:
        raise ValueError(
            "seed (--seed) randomizes between several templates, and one was given: add a template or "
            "holdout_weight (--holdout-weight), or drop seed"
        )
    if holdout_weight is not None:
        try:
            _weights([holdout_weight], 1)
        except ValueError:
            raise ValueError(
                f"holdout_weight (--holdout-weight) must be a positive number, got {holdout_weight!r}"
            ) from None
        if HOLDOUT in template_names:
            raise ValueError(
                f"a template is named {HOLDOUT!r}, the name of the arm holdout_weight (--holdout-weight) adds; "
                "rename the template"
            )
    if weights is not None and not isinstance(weights, (str, bytes)) and len(weights) != template_count:
        raise ValueError(
            f"weights (--weights) has {len(weights)} value(s) for {template_count} templates; "
            "give one per template, in the order of the templates"
        )
    _weights(weights, template_count, "template")
    _check_strata_names(_columns(strata))


@dataclass
class _ArmPlan:
    """What :func:`_plan_arms` decided for each record, and the table to write."""

    arms: list[str | None]  # per record: a template name, or None for no message this run
    labels: list[str | None]  # per record: Result.variant
    reasons: list[str | None]  # per record: why a row with an arm gets no message (its skip detail)
    ids: list[str | None]  # per record: the id_field value without surrounding spaces
    assignments: list[Assignment] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    table: _Table | None = None


def _plan_arms(
    records: Sequence[Mapping[str, str]],
    tpls: Mapping[str, Template],
    *,
    to_field: str = "email",
    seed: int | str | None = None,
    strata: str | Sequence[str] | None = None,
    weights: Sequence[Weight] | None = None,
    variant_field: str | None = None,
    assignments_path: str | Path | None = None,
    variants_from: str | Path | None = None,
    variant_map: Mapping[str, str] | None = None,
    excluded: Collection[str] = frozenset(),
    exclude_before_assignment: bool = False,
    id_field: str | None = None,
    cluster_field: str | None = None,
    holdout_weight: Weight | None = None,
) -> _ArmPlan:
    """Decide each record's arm for ``mail_merge``: random (``seed``), from a column, from a table, or the one template.

    With ``seed`` and an ``assignments_path`` that exists, the table's arms are
    kept: its settings must match this run's, and units not in it are
    randomized as a new block and added. The table is not written here (see
    :func:`_save`). With ``exclude_before_assignment``, units not in the
    table whose every address is in ``excluded`` are left out: they get no
    arm and no table row. Problems are returned as issues: errors stop the run.
    """
    count = len(records)
    plan = _ArmPlan([None] * count, [None] * count, [None] * count, [None] * count)
    if id_field is not None:
        plan.ids = [_cell(record, id_field).strip() or None for record in records]
    if seed is not None:
        _random_arms(
            plan,
            records,
            tpls,
            to_field=to_field,
            seed=seed,
            strata=strata,
            weights=weights,
            assignments_path=assignments_path,
            excluded=excluded if exclude_before_assignment else None,
            id_field=id_field,
            cluster_field=cluster_field,
            holdout_weight=holdout_weight,
        )
    elif variants_from is not None:
        _table_arms(
            plan,
            records,
            tpls,
            to_field=to_field,
            path=Path(variants_from),
            variant_map=variant_map,
            id_field=id_field,
        )
    elif variant_field is not None:
        for row, record in enumerate(records, start=1):
            arm = record[variant_field]
            if arm not in tpls:
                plan.issues.append(Issue(row, "error", f"{variant_field}={arm!r} is not one of {sorted(tpls)}"))
                continue
            plan.arms[row - 1] = plan.labels[row - 1] = arm
            address = normalize_address(_cell(record, to_field))
            plan.assignments.append(Assignment(address, arm, (), plan.ids[row - 1]))
    else:
        only = next(iter(tpls))
        plan.arms = [only] * count
        plan.labels = [only] * count
    return plan


def _design(
    tpls: Mapping[str, Template],
    *,
    seed_text: str,
    arms: Sequence[str],
    weights: Sequence[Fraction],
    strata: Sequence[str],
    to_field: str,
) -> dict[str, Any]:
    """The design record of a new table, without its blocks."""
    return {
        "format": 1,
        "algorithm": ALGORITHM,
        "seed": seed_text,
        "seed_sha256": hashlib.sha256(seed_text.encode("utf-8")).hexdigest(),
        "arms": list(arms),
        "weights": [str(w) for w in weights],
        "strata": list(strata),
        "to_field": to_field,
        "unit": "address",
        "id_field": None,
        "cluster_field": None,
        "exclude_before_assignment": False,
        "excel_safe": True,
        "templates": {name: template_sha256(tpl) for name, tpl in tpls.items()},
        "blocks": [],
    }


def _ratio(weights: Sequence[object]) -> tuple[Fraction, ...] | None:
    """Weights as shares of their total, or None when they cannot be read."""
    try:
        values = [_weight(w) for w in weights]
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    total = sum(values, Fraction(0))
    return tuple(v / total for v in values) if total > 0 else None


def _table_problems(
    table: _Table, design: Mapping[str, Any], tpls: Mapping[str, Template]
) -> tuple[list[Issue], list[Issue]]:
    """Errors for each setting in which an existing table differs from this run, and warnings."""
    path = table.path
    errors: list[str] = []
    warnings: list[str] = []
    advice = "use the same settings, or a new assignments file for a new experiment"

    def differs(what: str, old: object, new: object) -> None:
        errors.append(f"{path} was made with {what} {old!r} and this run has {new!r}; {advice}")

    record = table.design
    if table.key != design["unit"]:
        if table.key == "id":
            errors.append(f"{path} is keyed by id: pass id_field (--id-field) with the column it was made with")
        else:
            errors.append(f"{path} is keyed by address, and this run gives id_field (--id-field); {advice}")
    if record:
        if record.get("seed") != design["seed"]:
            differs("seed", record.get("seed"), design["seed"])
        if record.get("arms") != design["arms"]:
            differs("arms", record.get("arms"), design["arms"])
        old_weights = record.get("weights")
        if isinstance(old_weights, list) and _ratio(old_weights) != _ratio(design["weights"]):
            differs("weights", ":".join(str(w) for w in old_weights), ":".join(design["weights"]))
        if record.get("strata") != design["strata"]:
            differs("strata", record.get("strata"), design["strata"])
        if record.get("cluster_field") != design["cluster_field"]:
            differs("cluster_field", record.get("cluster_field"), design["cluster_field"])
        recorded = record.get("templates")
        if isinstance(recorded, Mapping):
            changed = [n for n in tpls if n in recorded and recorded[n] != design["templates"].get(n)]
            if changed:
                warnings.append(
                    f"template(s) {changed} differ from the ones {design_path(path)} records for those arms; "
                    "if the change matters to the outcome, start a new assignments file"
                )
    else:
        seeds = sorted({row.seed for row in table.rows.values()})
        if seeds and seeds != [design["seed"]]:
            differs("seed", seeds[0], design["seed"])
        if table.strata != design["strata"]:
            differs("strata", table.strata, design["strata"])
        others = sorted({row.variant for row in table.rows.values()} - set(design["arms"]))
        if others:
            errors.append(f"{path} has arms {others} that are not among this run's arms {design['arms']}; {advice}")
        if table.clustered != bool(design["cluster_field"]):
            differs("clusters" if table.clustered else "no clusters", "", design["cluster_field"])
        warnings.append(
            f"{path} has no design record (version 0.2.0 wrote none), so its weights could not be checked; "
            "its arms are kept, and the record is written now"
        )
    return (
        [Issue(None, "error", text, where="assignments") for text in errors],
        [Issue(None, "warning", text, where="assignments") for text in warnings],
    )


def _random_arms(
    plan: _ArmPlan,
    records: Sequence[Mapping[str, str]],
    tpls: Mapping[str, Template],
    *,
    to_field: str,
    seed: int | str,
    strata: str | Sequence[str] | None,
    weights: Sequence[Weight] | None,
    assignments_path: str | Path | None,
    excluded: Collection[str] | None,
    id_field: str | None,
    cluster_field: str | None,
    holdout_weight: Weight | None,
) -> None:
    seed_text = _seed_text(seed)
    arms = list(tpls)
    fractions = _weights(weights, len(arms), "template")
    if holdout_weight is not None:
        arms.append(HOLDOUT)
        fractions += _weights([holdout_weight], 1)
    strata_cols = _columns(strata)
    _check_strata_names(strata_cols)
    units = _units(records, to_field=to_field, strata=strata_cols, id_field=id_field, cluster_field=cluster_field)
    if units.problems:
        plan.issues += [Issue(row, "error", text, where="assignment") for row, text in units.problems]
        return
    design = _design(tpls, seed_text=seed_text, arms=arms, weights=fractions, strata=strata_cols, to_field=to_field)
    design.update(unit="id" if id_field else "address", id_field=id_field, cluster_field=cluster_field)
    design["exclude_before_assignment"] = excluded is not None
    path = Path(assignments_path) if assignments_path is not None else None
    existing: _Table | None = None
    if path is not None:
        if not path.exists() and design_path(path).exists():
            text = (
                f"{design_path(path)} exists and {path} does not; restore the table, or remove the record "
                "to start a new experiment"
            )
            plan.issues.append(Issue(None, "error", text, where="assignments"))
            return
        if path.exists():
            try:
                existing = _read_table(path)
            except DataError as exc:
                plan.issues.append(Issue(None, "error", str(exc), where="assignments"))
                return
            errors, warnings = _table_problems(existing, design, tpls)
            plan.issues += errors + warnings
            if errors:
                return
    frozen = existing.rows if existing is not None else {}
    clusters = {row.cluster: row for row in frozen.values() if row.cluster is not None}
    kept: dict[int, _Row] = {}
    joined: list[int] = []  # new rows of a cluster the table already has: they take its arm
    fresh: list[int] = []
    for index, key in enumerate(units.key):
        row = frozen.get(key)
        if row is None and cluster_field is not None:
            row = clusters.get(units.unit[index])
            if row is not None:
                joined.append(index)
                if row.stratum != units.stratum[index]:
                    text = (
                        f"cluster {units.unit[index]!r} is in stratum {row.stratum} in {path}, and this row puts "
                        f"it in {units.stratum[index]}"
                    )
                    plan.issues.append(Issue(index + 1, "error", text, where="assignment"))
        if row is not None:
            kept[index] = row
        else:
            fresh.append(index)
    if any(i.severity == "error" for i in plan.issues):
        return
    if excluded is not None:  # leave out new units whose every address is excluded: no arm, no table row
        addresses: dict[str, set[str]] = {}
        for index in fresh:
            addresses.setdefault(units.unit[index], set()).add(units.address[index])
        out = {unit for unit, found in addresses.items() if all(a in excluded for a in found)}
        fresh = [index for index in fresh if units.unit[index] not in out]
    block = max((row.block for row in frozen.values()), default=0) + 1
    drawn: dict[int, Assignment] = {}
    if fresh:
        chosen = assign_variants(
            [records[i] for i in fresh],
            arms,
            seed=seed_text,
            to_field=to_field,
            strata=strata_cols,
            weights=fractions,
            id_field=id_field,
            cluster_field=cluster_field,
            block=block,
        )
        drawn = dict(zip(fresh, chosen, strict=True))
        plan.issues += _block_warnings(units, fresh, strata_cols, arms, fractions)
        if existing is not None:
            new_units = len({units.unit[i] for i in fresh})
            plan.issues.append(
                Issue(
                    None,
                    "warning",
                    f"{new_units} new unit(s) not in {path} were randomized as block {block}; "
                    "include block in the analysis",
                    where="assignments",
                )
            )
    made: dict[int, Assignment] = {}
    for index in range(len(records)):
        row = kept.get(index)
        if row is not None:
            cluster = row.cluster if cluster_field is not None else None
            assignment = Assignment(units.address[index], row.variant, row.stratum, units.id[index], cluster, row.block)
        elif index in drawn:
            assignment = drawn[index]
        else:  # pragma: no cover - every record is kept or drawn
            continue
        made[index] = assignment
        plan.assignments.append(assignment)
        plan.arms[index] = plan.labels[index] = assignment.variant
        if assignment.variant == HOLDOUT:
            plan.reasons[index] = HOLDOUT_DETAIL
    if path is None:
        return
    earlier: object = []
    legacy: set[int] = set()  # blocks of a table without a design record
    if existing is None:
        table = _Table(path, "id" if id_field else "address", cluster_field is not None, strata_cols, {}, design)
    else:
        table = existing
        if table.design:
            earlier = table.design.get("blocks")
        else:
            legacy = {row.block for row in table.rows.values()}
            table.design = design
            table.excel_safe = True
    for index in sorted([*drawn, *joined]):
        assignment = made[index]
        key = units.key[index]
        if key not in table.rows:
            table.rows[key] = _Row(
                key, assignment.variant, assignment.stratum, seed_text, assignment.cluster, assignment.block
            )
            if assignment.variant == HOLDOUT:
                table.rows[key].status = HOLDOUT
    table.design["blocks"] = _blocks(table, earlier if isinstance(earlier, list) else [])
    for entry in table.design["blocks"]:
        if entry["block"] in legacy:
            entry.update(
                algorithm="v1 (0.2.0)" if table.legacy else "unknown (no design record)",
                created=None,
                tool_version=None,
                python=None,
            )
    plan.table = table


def _table_arms(
    plan: _ArmPlan,
    records: Sequence[Mapping[str, str]],
    tpls: Mapping[str, Template],
    *,
    to_field: str,
    path: Path,
    variant_map: Mapping[str, str] | None,
    id_field: str | None,
) -> None:
    """Each record's arm from the assignment table at ``path``, renamed by ``variant_map``; the table is not written.

    Raises:
        ValueError: ``variant_map`` leaves out an arm of the table or names
            something that is not a template, or (without a map) an arm of
            the table is not a template.
    """
    try:
        table = _read_table(path)
    except DataError as exc:
        plan.issues.append(Issue(None, "error", str(exc), where="variants_from"))
        return
    except OSError as exc:
        plan.issues.append(Issue(None, "error", f"cannot read {path}: {exc}", where="variants_from"))
        return
    if table.key == "id" and id_field is None:
        text = f"{path} is keyed by id: pass id_field (--id-field) with the column it was made with"
        plan.issues.append(Issue(None, "error", text, where="variants_from"))
        return
    arms = list(dict.fromkeys(row.variant for row in table.rows.values()))
    if variant_map is not None:
        mapping = dict(variant_map)
        for arm in arms:
            if arm not in mapping:
                raise ValueError(
                    f"variant_map (--variant-map) does not say what arm {arm!r} of {path} becomes; "
                    f"add {arm}=TEMPLATE, or {arm}= to send it nothing in this run"
                )
        for arm, target in mapping.items():
            if target and target not in tpls:
                raise ValueError(
                    f"variant_map (--variant-map) gives arm {arm!r} the template {target!r}, which is not one of "
                    f"{sorted(tpls)}"
                )
    else:
        mapping = {arm: arm for arm in arms}
        for arm in arms:
            if arm not in tpls and arm != HOLDOUT:
                raise ValueError(
                    f"arm {arm!r} of {path} is not one of the templates {sorted(tpls)}; pass variant_map "
                    "(--variant-map) to say which template each arm gets"
                )
    for index, record in enumerate(records):
        address = normalize_address(_cell(record, to_field))
        key = plan.ids[index] if table.key == "id" else address
        row = table.rows.get(key) if key is not None else None
        if row is None:
            who = f"id {key!r}" if table.key == "id" else address
            plan.issues.append(Issue(index + 1, "error", f"{who} is not in the assignment table {path}"))
            continue
        target = mapping[row.variant]
        if target == HOLDOUT and target not in tpls:
            plan.arms[index] = plan.labels[index] = HOLDOUT
            plan.reasons[index] = HOLDOUT_DETAIL
        elif target:
            plan.arms[index] = plan.labels[index] = target
        else:
            plan.reasons[index] = f"arm {row.variant!r} is not sent in this run (variant_map)"
        plan.assignments.append(Assignment(address, row.variant, row.stratum, plan.ids[index], row.cluster, row.block))


def _integer_ratio(weights: Sequence[Fraction]) -> list[int]:
    """The weights as the smallest whole numbers in the same ratio: 1/2, 1/4 gives 2, 1."""
    scale = math.lcm(*(w.denominator for w in weights))
    whole = [int(w * scale) for w in weights]
    divisor = math.gcd(*whole)
    return [w // divisor for w in whole]


def _block_warnings(
    units: _Units,
    indices: Sequence[int],
    strata: Sequence[str],
    arms: Sequence[str],
    weights: Sequence[Fraction],
) -> list[Issue]:
    """Warnings about the strata of the units being randomized: too small for the arms, or spelled two ways."""
    if not strata:
        return []
    issues: list[Issue] = []
    by_stratum: dict[tuple[str, ...], set[str]] = {}
    for i in indices:
        by_stratum.setdefault(units.stratum[i], set()).add(units.unit[i])
    ratio = _integer_ratio(weights)
    need = len(arms)
    reason = f"{need} arms need"
    if need < sum(ratio) <= 100:
        need = sum(ratio)
        reason = f"{need} the weights {':'.join(str(r) for r in ratio)} need"
    small = [s for s, members in by_stratum.items() if len(members) < need]
    if small:
        kind = "clusters" if any(c is not None for c in units.cluster) else "units"
        issues.append(
            Issue(
                None,
                "warning",
                f"{len(small)} of {len(by_stratum)} strata have fewer {kind} than the {reason}, so some arms "
                "get nobody there; stratify on fewer columns",
                where="assignment",
            )
        )
    for position, column in enumerate(strata):
        spellings: dict[str, set[str]] = {}
        for stratum in by_stratum:
            value = stratum[position]
            spellings.setdefault(" ".join(value.split()).casefold(), set()).add(value)
        clashes = [sorted(values) for values in spellings.values() if len(values) > 1]
        if clashes:
            shown = ", ".join(repr(v) for v in clashes[0][:4])
            more = f", and {len(clashes) - 1} more such group(s)" if len(clashes) > 1 else ""
            issues.append(
                Issue(
                    None,
                    "warning",
                    f"strata column {column!r} has values that differ only in case or spaces ({shown}){more}, "
                    "and each is its own stratum",
                    where="assignment",
                )
            )
    return issues


#: How far contact went, for a participant with several rows in one run: the highest wins.
_CONTACT_RANK = {"excluded": 1, "bounced": 2, "failed": 3, "uncertain": 4, "sent": 5}

#: Skip details (the text before " (") that say something about contact.
_SKIP_STATUS = {
    "excluded": "excluded",
    "bounced in an earlier run": "bounced",
    "may have been sent when an earlier run stopped": "uncertain",
}
_ALREADY = "already in the send log"


def _contact_status(result: Any, logged: Callable[[], Mapping[str, Mapping[str, Any]]]) -> str | None:
    """The table status a send's result gives, or None for a result that says nothing about contact."""
    if result.status in _CONTACT_RANK:
        return str(result.status)
    if result.status != "skipped":
        return None  # dry_run
    head = str(result.detail or "").split(" (", 1)[0]
    if head == _ALREADY:
        record = logged().get(normalize_address(result.to), {})
        status = record.get("status")
        return str(status) if status in ("sent", "uncertain") else "sent"
    return _SKIP_STATUS.get(head)


def _record_status(table: _Table | None, results: Sequence[Any], log_path: str | Path | None) -> None:
    """Record in the table how far a real run got with each participant, and rewrite it if anything changed.

    ``sent`` and ``uncertain`` are final; otherwise the latest outcome
    replaces the earlier one. Results that say nothing about contact (dry
    runs, the holdout, a limit reached) change nothing. A failure to read
    the log or write the table is logged as a warning and never raised, so
    it cannot hide the outcome of the run.
    """
    if table is None or not results:
        return
    try:
        cache: list[Mapping[str, Mapping[str, Any]]] = []

        def logged() -> Mapping[str, Mapping[str, Any]]:
            if not cache:
                from .sendlog import delivered_records

                cache.append(delivered_records(log_path) if log_path is not None else {})
            return cache[0]

        best: dict[str, str] = {}
        for result in results:
            status = _contact_status(result, logged)
            if status is None:
                continue
            pid = getattr(result, "id", None)
            key = pid if table.key == "id" and pid else normalize_address(result.to)
            if key not in table.rows:
                continue
            if _CONTACT_RANK[status] > _CONTACT_RANK.get(best.get(key, ""), 0):
                best[key] = status
        changed = False
        for key, status in best.items():
            row = table.rows[key]
            if row.status in ("sent", "uncertain") or row.status == status:
                continue
            row.status = status
            changed = True
        if changed:
            if table.path.exists():  # someone may have been erased from it since the run started
                present = {row.get(table.key, "") for row in read_assignments(table.path)}
                table.rows = {key: row for key, row in table.rows.items() if row.key in present}
            _save(table)
    except Exception as exc:  # noqa: BLE001 - the run's own outcome or error must reach the caller
        logger.warning("could not record contact status in %s: %s", table.path, exc)
