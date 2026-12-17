"""Schema drift between a reviewed contract and the batch that just arrived.

Every finding says what changed, the evidence, and whether the contract can still be
enforced as written. Breaking findings stop the run before validation, because a contract
applied to a column that changed meaning produces confident, wrong quarantine counts.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from typing import Any

import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.discovery import TYPE_SHARE, Catalog, _key_text
from pipeline_builder.validation import NOT_NULL_MAX, Rule

# Share of current rows outside the contract's value set before it is reported.
CATEGORY_MIN_SHARE = 0.001
RENAME_MIN_SCORE = 0.6
# Below the type threshold but above this, the column still means what the contract says and
# the extra failures are bad values for the quarantine. Below it, the column's encoding changed.
BREAKING_PARSE_RATE = 0.5


@dataclass
class DriftFinding:
    kind: str
    table: str
    column: str
    previous: Any
    current: Any
    breaking: bool
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_rate(values: pd.Series, logical: str, formats: list[str]) -> float:
    present = values.dropna()
    if present.empty or logical == "string":
        return 1.0
    sample = present.sample(min(len(present), 50_000), random_state=0)
    return float(tr.parse(sample, logical, formats)[1].mean())


def _value_overlap(a: pd.Series, b: pd.Series) -> float:
    left, right = set(a.dropna().astype(str).head(20_000)), set(b.dropna().astype(str).head(20_000))
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def rename_candidates(
    removed: list[str], added: list[str], previous: pd.DataFrame | None, current: pd.DataFrame
) -> list[tuple[str, str, float, str]]:
    """Pairs (old, new, score, evidence) ranked by name similarity and, given old values, overlap."""
    out = []
    for old in removed:
        for new in added:
            name = SequenceMatcher(None, old.lower(), new.lower()).ratio()
            overlap = _value_overlap(previous[old], current[new]) if previous is not None else 0.0
            score = max(name, overlap) if previous is not None else name
            if score >= RENAME_MIN_SCORE:
                values = (
                    f"value overlap {overlap:.2f}" if previous is not None else "no earlier values to compare"
                )
                out.append((old, new, round(score, 3), f"name similarity {name:.2f}, {values}"))
    return sorted(out, key=lambda x: -x[2])


def compare(
    contract: Catalog,
    rules: list[Rule],
    current: Catalog,
    frames: dict[str, pd.DataFrame],
    previous_frames: dict[str, pd.DataFrame] | None = None,
) -> list[DriftFinding]:
    found: list[DriftFinding] = []
    for t, old in contract.tables.items():
        if t not in current.tables:
            found.append(
                DriftFinding("table_missing", t, "*", old.file, None, True, "file absent from the batch")
            )
            continue
        new = current.tables[t]
        df = frames[t]
        old_cols = {c.name: c for c in old.columns}
        new_cols = {c.name: c for c in new.columns}
        removed = [c for c in old_cols if c not in new_cols]
        added = [c for c in new_cols if c not in old_cols]
        prev_df = (previous_frames or {}).get(t)
        renamed = set()
        for o, n, score, ev in rename_candidates(removed, added, prev_df, df):
            if o in renamed or n in renamed:
                continue
            renamed |= {o, n}
            found.append(DriftFinding("column_renamed_candidate", t, o, o, n, True, f"score {score}: {ev}"))
        for c in removed:
            if c not in renamed:
                found.append(
                    DriftFinding("column_removed", t, c, old_cols[c].logical_type, None, True, "absent")
                )
        for c in added:
            if c not in renamed:
                found.append(
                    DriftFinding(
                        "column_added", t, c, None, new_cols[c].logical_type, False, "not in contract"
                    )
                )

        for name, oc in old_cols.items():
            if name not in new_cols:
                continue
            nc, values = new_cols[name], df[name]
            rate = _parse_rate(values, oc.logical_type, oc.formats)
            if rate < TYPE_SHARE:
                kind = (
                    "format_changed"
                    if oc.logical_type in ("date", "timestamp", "decimal")
                    else "type_changed"
                )
                if rate >= BREAKING_PARSE_RATE:
                    kind = "parse_rate_dropped"
                hint = "; ".join(nc.warnings) or f"values now infer as {nc.logical_type}"
                found.append(
                    DriftFinding(
                        kind,
                        t,
                        name,
                        {"type": oc.logical_type, "formats": oc.formats},
                        {"type": nc.logical_type, "formats": nc.formats},
                        rate < BREAKING_PARSE_RATE,
                        f"{rate:.1%} of values parse under the contract (needs {TYPE_SHARE:.0%}); {hint}",
                    )
                )
            elif oc.logical_type in ("date", "timestamp") and set(nc.formats) - set(oc.formats):
                found.append(
                    DriftFinding(
                        "format_added",
                        t,
                        name,
                        oc.formats,
                        nc.formats,
                        False,
                        "new format present in a minority of values",
                    )
                )
            if oc.null_rate <= NOT_NULL_MAX < nc.null_rate:
                found.append(
                    DriftFinding(
                        "nullability_changed",
                        t,
                        name,
                        oc.null_rate,
                        nc.null_rate,
                        False,
                        f"required column now empty in {nc.null_rate:.2%} of rows",
                    )
                )
        if new.primary_key != old.primary_key:
            found.append(
                DriftFinding(
                    "primary_key_changed",
                    t,
                    ",".join(old.primary_key),
                    old.primary_key,
                    new.primary_key,
                    False,
                    "the contract key no longer looks like the most likely key; contract key still enforced",
                )
            )
        for r in rules:
            if r.table != t or r.expectation != "expect_column_values_to_be_in_set" or r.column not in df:
                continue
            norm = df[r.column].dropna().astype(str).str.strip().str.lower()
            share = norm[~norm.isin(r.kwargs["value_set"])].value_counts(normalize=False) / max(len(df), 1)
            unexpected = share[share >= CATEGORY_MIN_SHARE]
            if len(unexpected):
                found.append(
                    DriftFinding(
                        "unexpected_category",
                        t,
                        r.column,
                        r.kwargs["value_set"],
                        {str(k): round(float(v), 5) for k, v in unexpected.head(10).items()},
                        False,
                        f"{len(unexpected)} value(s) outside the contract set, "
                        f"each at >= {CATEGORY_MIN_SHARE:.1%} of rows",
                    )
                )

    old_fk = {(f.table, f.column, f.ref_table, f.ref_column) for f in contract.foreign_keys}
    new_fk = {(f.table, f.column, f.ref_table, f.ref_column) for f in current.foreign_keys}
    for fk in sorted(old_fk - new_fk):
        child = frames.get(fk[0])
        detail = "relationship no longer inferred"
        if child is not None and fk[1] in child and fk[2] in frames and fk[3] in frames[fk[2]]:
            logical = contract.tables[fk[2]].column(fk[3]).logical_type
            keys = set(_key_text(frames[fk[2]][fk[3]], logical).dropna())
            vals = _key_text(child[fk[1]], logical).dropna()
            detail = f"{float(vals.isin(keys).mean()) if len(vals) else 0:.1%} of child rows resolve"
        found.append(
            DriftFinding("foreign_key_removed", fk[0], fk[1], f"{fk[2]}.{fk[3]}", None, False, detail)
        )
    for fk in sorted(new_fk - old_fk):
        found.append(DriftFinding("foreign_key_added", fk[0], fk[1], None, f"{fk[2]}.{fk[3]}", False, "new"))
    for t in current.tables:
        if t not in contract.tables:
            found.append(
                DriftFinding("table_added", t, "*", None, current.tables[t].file, False, "not in contract")
            )
    return found


def breaking(findings: list[DriftFinding]) -> list[DriftFinding]:
    return [f for f in findings if f.breaking]
