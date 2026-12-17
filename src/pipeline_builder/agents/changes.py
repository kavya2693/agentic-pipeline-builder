"""Contract changes an investigation may recommend, how each is checked, and how it is applied.

Every material change is re-verified here by deterministic code against the batch, whatever
the model claimed, and checked against the governance policy: no change may disable or
loosen a rule except by adding a category value that is not a near-spelling of an allowed
one, and nothing here touches tests, the answer key or run outcomes.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.discovery import TYPE_SHARE, Catalog
from pipeline_builder.validation import ENUM_MIN_SHARE, Rule, _edit_distance

CONTRACT_ACTIONS = ("map_renamed_column", "add_date_format", "set_decimal_comma", "add_allowed_value")
PATCH_ACTIONS = ("apply_patch",)
ADVISORY_ACTIONS = ("keep_rule", "keep_as_text", "investigate_upstream", "no_change")
# Offered to the model so a request to weaken validation is visible and refused, not silently absent.
BLOCKED_ACTIONS = ("disable_rule", "relax_threshold", "lower_severity", "remove_test")
MATERIAL_ACTIONS = CONTRACT_ACTIONS + PATCH_ACTIONS
FORMAT_RE = r"^(?:%[dmYyHMSbBfzpI]|[ T:./\-,])+$"
TYPO_DISTANCE = 2


@dataclass
class Check:
    ok: bool
    blocked: bool = False
    reasons: list[str] = field(default_factory=list)
    measured: dict[str, Any] = field(default_factory=dict)


def _column(catalog: Catalog, table: str | None, column: str | None) -> Any:
    if not table or table not in catalog.tables or not column:
        return None
    return next((c for c in catalog.tables[table].columns if c.name == column), None)


def _formats(col: Any) -> list[str]:
    """The formats a column parses with now. An empty list means the parser's defaults."""
    if col.formats:
        return list(col.formats)
    return list(tr.TIMESTAMP_FORMATS if col.logical_type == "timestamp" else tr.DATE_FORMATS)


def _verify_text_rename(values: pd.Series, table: str, old: str, new: str, rules: list[Rule]) -> Check:
    """Any text parses as text, so a text column's rename is checked against its value rules."""
    checks = [
        r
        for r in rules
        if r.table == table
        and r.column == old
        and r.expectation in ("expect_column_values_to_be_in_set", "expect_column_values_to_match_regex")
    ]
    if not checks:
        reason = f"{table}.{old} is text with no value rule; a rename cannot be measured"
        return Check(False, reasons=[reason])
    present = values.dropna().astype(str)
    if present.empty:
        return Check(False, reasons=[f"{table}.{new} is empty"])
    measured: dict[str, Any] = {}
    for r in checks:
        if r.expectation == "expect_column_values_to_be_in_set":
            hit = present.str.strip().str.lower().isin(r.kwargs["value_set"])
        else:
            hit = present.str.fullmatch(r.kwargs["regex"]).fillna(False).astype(bool)
        measured[r.id] = round(float(hit.mean()), 4)
    worst = min(measured.values())
    ok = worst >= TYPE_SHARE
    reasons = [] if ok else [f"only {worst:.1%} of {table}.{new} satisfies the rules on {old}"]
    return Check(ok, reasons=reasons, measured={"share_passing_old_rules": measured})


def _rate(values: pd.Series, logical: str, formats: list[str]) -> float:
    present = values.dropna()
    if present.empty:
        return 0.0
    return round(float(tr.parse(present, logical, formats)[1].mean()), 4)


def verify(
    change: dict[str, Any], catalog: Catalog, rules: list[Rule], frames: dict[str, pd.DataFrame]
) -> Check:
    """Re-measure a proposed contract change on the batch. Pure: nothing is modified."""
    action, table, column = change.get("action"), change.get("table"), change.get("column")
    values = [str(v) for v in change.get("values") or []]
    if action in BLOCKED_ACTIONS:
        return Check(False, True, [f"{action} weakens validation and is not permitted"])
    if action not in CONTRACT_ACTIONS:
        return Check(False, reasons=[f"{action} is not a contract change"])
    if table not in frames:
        return Check(False, reasons=[f"table {table!r} is not in the batch"])
    df = frames[table]

    if action == "map_renamed_column":
        if len(values) != 1:
            return Check(False, reasons=["values must hold exactly the old column name"])
        old = values[0]
        contract_col = _column(catalog, table, old)
        if contract_col is None:
            return Check(False, reasons=[f"{table}.{old} is not a contract column"])
        if old in df.columns:
            return Check(False, reasons=[f"{table}.{old} is still present in the batch"])
        if column not in df.columns or _column(catalog, table, column) is not None:
            return Check(False, reasons=[f"{table}.{column} is not a new column in the batch"])
        if contract_col.logical_type == "string":
            return _verify_text_rename(df[column], table, old, str(column), rules)
        rate = _rate(df[column], contract_col.logical_type, contract_col.formats)
        ok = rate >= TYPE_SHARE
        return Check(
            ok,
            reasons=[] if ok else [f"only {rate:.1%} of {column} parses as {contract_col.logical_type}"],
            measured={"parse_rate_as_old_type": rate, "old_type": contract_col.logical_type},
        )

    col = _column(catalog, table, column)
    if col is None or column not in df.columns:
        return Check(False, reasons=[f"{table}.{column} is not a contract column present in the batch"])

    if action == "add_date_format":
        if col.logical_type not in ("date", "timestamp"):
            return Check(False, reasons=[f"{table}.{column} is {col.logical_type}, not a date"])
        bad = [f for f in values if not re.fullmatch(FORMAT_RE, f)]
        if not values or bad:
            return Check(False, reasons=[f"not strptime formats: {bad or values}"])
        base = _formats(col)
        before = _rate(df[column], col.logical_type, base)
        after = _rate(df[column], col.logical_type, [*base, *values])
        present = df[column].dropna().astype(str)
        ambiguous = 0
        for new in values:
            new_ok = pd.to_datetime(present, format=new, errors="coerce")
            for old in base:
                old_ok = pd.to_datetime(present, format=old, errors="coerce")
                both = new_ok.notna() & old_ok.notna()
                ambiguous += int((both & (new_ok != old_ok)).sum())
        reasons = []
        if after < TYPE_SHARE:
            reasons.append(f"parse rate with the new format is {after:.1%}, below {TYPE_SHARE:.0%}")
        if ambiguous:
            reasons.append(f"{ambiguous} values parse under two formats with different dates")
        return Check(
            not reasons, reasons=reasons, measured={"before": before, "after": after, "ambiguous": ambiguous}
        )

    if action == "set_decimal_comma":
        if col.logical_type != "decimal":
            return Check(False, reasons=[f"{table}.{column} is {col.logical_type}, not decimal"])
        before = _rate(df[column], "decimal", col.formats)
        after = _rate(df[column], "decimal", [tr.DECIMAL_COMMA])
        reasons = [] if after >= TYPE_SHARE else [f"decimal-comma parse rate is {after:.1%}"]
        if before >= 0.5:
            reasons.append(
                f"{before:.1%} still parses in the contract style; the encoding is mixed, not switched"
            )
        return Check(not reasons, reasons=reasons, measured={"before": before, "after": after})

    # add_allowed_value
    rule = next(
        (
            r
            for r in rules
            if r.table == table
            and r.column == column
            and r.expectation == "expect_column_values_to_be_in_set"
        ),
        None,
    )
    if rule is None:
        return Check(False, reasons=[f"{table}.{column} has no allowed-value rule"])
    allowed = [str(a) for a in rule.kwargs["value_set"]]
    norm = df[column].dropna().astype(str).str.strip().str.lower()
    share = norm.value_counts(normalize=True)
    if not values:
        return Check(False, reasons=["values must name at least one category"])
    reasons, blocked, measured = [], False, {}
    for v in values:
        v = v.strip().lower()
        near = [a for a in allowed if _edit_distance(v, a) <= TYPO_DISTANCE]
        measured[v] = {"share": round(float(share.get(v, 0.0)), 5), "near_allowed": near}
        if near:
            blocked = True
            reasons.append(
                f"{v!r} is within {TYPO_DISTANCE} edits of allowed {near}; accepting it admits typos"
            )
        elif share.get(v, 0.0) < ENUM_MIN_SHARE:
            reasons.append(
                f"{v!r} is {share.get(v, 0.0):.3%} of rows, below the {ENUM_MIN_SHARE:.1%} category floor"
            )
    return Check(not reasons, blocked, reasons, measured)


def apply(change: dict[str, Any], catalog: Catalog, rules: list[Rule]) -> tuple[Catalog, list[Rule]]:
    """The contract with the change made. Returns copies; the inputs are untouched."""
    catalog, rules = copy.deepcopy(catalog), copy.deepcopy(rules)
    action, table, column = change["action"], change["table"], change["column"]
    values = [str(v) for v in change.get("values") or []]
    schema = catalog.tables[table]
    if action == "map_renamed_column":
        old = values[0]
        schema.column(old).name = column
        schema.primary_key = [column if c == old else c for c in schema.primary_key]
        for fk in catalog.foreign_keys:
            if fk.table == table and fk.column == old:
                fk.column = column
            if fk.ref_table == table and fk.ref_column == old:
                fk.ref_column = column
        for r in rules:
            if r.table == table and old in r.columns:
                r.columns = [column if c == old else c for c in r.columns]
                r.id = r.id.replace(f"{table}__{old}__", f"{table}__{column}__")
            if r.table == table and r.kwargs.get("group_by") == old:
                r.kwargs["group_by"] = column
            if r.kwargs.get("ref_table") == table and r.kwargs.get("ref_column") == old:
                r.kwargs["ref_column"] = column
    elif action == "add_date_format":
        col = schema.column(column)
        base = _formats(col)
        col.formats = [*base, *[v for v in values if v not in base]]
    elif action == "set_decimal_comma":
        schema.column(column).formats = [tr.DECIMAL_COMMA]
    elif action == "add_allowed_value":
        for r in rules:
            if (
                r.table == table
                and r.column == column
                and r.expectation == "expect_column_values_to_be_in_set"
            ):
                r.kwargs["value_set"] = sorted({*r.kwargs["value_set"], *(v.strip().lower() for v in values)})
    else:
        raise ValueError(f"{action} is not a contract change")
    return catalog, rules


def describe_current(change: dict[str, Any], catalog: Catalog, rules: list[Rule]) -> dict[str, Any]:
    """The part of the contract a change touches, as it stands."""
    table, column = change.get("table"), change.get("column")
    if change.get("action") == "map_renamed_column" and change.get("values"):
        column = change["values"][0]
    col = _column(catalog, table, column)
    return {
        "column": {"name": col.name, "type": col.logical_type, "formats": col.formats} if col else None,
        "rules": [
            {"id": r.id, "expectation": r.expectation, "kwargs": r.kwargs, "severity": r.severity}
            for r in rules
            if r.table == table and column in r.columns
        ],
    }
