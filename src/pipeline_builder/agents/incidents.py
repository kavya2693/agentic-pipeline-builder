"""Deterministic incident detection: what in a run needs investigating, and by which agent.

Detection is plain code over the run's drift findings, format warnings, rule violations,
integrity checks and dbt result. A model never decides whether something is an incident.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from pipeline_builder.agents.context import InvestigationContext
from pipeline_builder.agents.redact import clean

SCHEMA, DATA_QUALITY, REPAIR = "schema", "data_quality", "repair"
MIN_FLAGGED_ROWS = 5

# Rule id suffix -> incident kind. Rule ids are <table>__<column or pk>__<check>.
RULE_KINDS = {
    "in_set": "unexpected_category",
    "outlier": "numeric_outliers",
    "group_outlier": "numeric_outliers",
    "non_negative": "negative_values",
    "window": "date_out_of_range",
    "not_null": "null_values",
    "unique": "duplicate_keys",
    "type": "unparseable_values",
    "pattern": "pattern_mismatch",
}


def rule_kind(rule_id: str) -> str | None:
    check = rule_id.rsplit("__", 1)[-1]
    return "orphan_references" if check.startswith("references_") else RULE_KINDS.get(check)


@dataclass
class Incident:
    incident_id: str
    kind: str
    agent: str
    table: str
    column: str
    summary: str
    facts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _id(fingerprint: str, kind: str, table: str, column: str) -> str:
    return "inc-" + hashlib.sha256(f"{fingerprint}|{kind}|{table}|{column}".encode()).hexdigest()[:10]


def detect(ctx: InvestigationContext, fingerprint: str) -> list[Incident]:
    out: list[Incident] = []

    def add(kind: str, agent: str, table: str, column: str, summary: str, **facts: Any) -> None:
        out.append(
            Incident(
                _id(fingerprint, kind, table, column), kind, agent, table, column, clean(summary, 200), facts
            )
        )

    for f in ctx.drift:
        if f.kind == "column_renamed_candidate":
            add(
                "column_renamed",
                SCHEMA,
                f.table,
                f.column,
                f"{f.table}.{f.column} is missing; {f.current} is new",
                candidate=f.current,
                breaking=f.breaking,
            )
        elif f.kind in ("format_changed", "type_changed"):
            add(
                "format_changed",
                SCHEMA,
                f.table,
                f.column,
                f"{f.table}.{f.column} no longer parses as contracted",
                contract=f.previous,
                observed=f.current,
                breaking=f.breaking,
            )
        elif f.kind == "table_missing":
            add("table_missing", SCHEMA, f.table, "", f"{f.table} is absent from the batch", breaking=True)
        elif f.kind == "column_removed":
            add(
                "column_removed",
                SCHEMA,
                f.table,
                f.column,
                f"{f.table}.{f.column} is absent and no rename fits",
                breaking=True,
            )
    seen = {(i.table, i.column) for i in out}
    for t, schema in ctx.catalog.tables.items():
        for c in schema.columns:
            for w in c.warnings:
                if (
                    w.startswith(("date_like_unrecognised", "number_like_unrecognised"))
                    and (t, c.name) not in seen
                ):
                    add("format_unrecognised", SCHEMA, t, c.name, f"{t}.{c.name}: {w.split(':')[0]}")

    flags = ctx.flags
    if len(flags):
        per_rule = (
            flags.drop_duplicates(["table", "row", "rule_id"])
            .groupby(["table", "rule_id", "expectation"])
            .size()
        )
        for key, n in per_rule.items():
            table, rule_id, _ = (str(k) for k in key)  # type: ignore[attr-defined]
            kind = rule_kind(rule_id)
            if kind is None or n < MIN_FLAGGED_ROWS:
                continue
            rule = next(r for r in ctx.rules if r.id == rule_id)
            add(
                kind,
                DATA_QUALITY,
                str(table),
                rule.column,
                f"{rule_id} flags {int(n)} rows",
                rule_id=str(rule_id),
                rows=int(n),
                severity=rule.severity,
            )

    for rel in ctx.integrity:
        broken = int(rel.get("broken_by_parent_quarantine", 0))
        if broken >= MIN_FLAGGED_ROWS:
            child = rel["relationship"].split(" -> ")[0]
            t, c = child.split(".", 1)
            add(
                "children_of_quarantined_parents",
                DATA_QUALITY,
                t,
                c,
                f"{broken} {t} rows reference parents that were quarantined",
                rows=broken,
            )

    if ctx.dbt is not None and not ctx.dbt.ok:
        add(
            "dbt_failure",
            REPAIR,
            "",
            "",
            f"dbt build failed: {len(ctx.dbt.failed)} node(s)",
            failed_nodes=len(ctx.dbt.failed),
        )
    return out
