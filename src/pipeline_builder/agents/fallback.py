"""Deterministic investigation: fixed tool sequences and thresholds per incident kind.

Used when no model is configured, when the model provider fails or the budget runs out, and
as the deterministic arm of the evaluation. It calls the same tools as the agents and its
answer goes through the same outcome checks, so the two are directly comparable.
"""

from __future__ import annotations

from typing import Any

from pipeline_builder.agents.context import InvestigationContext
from pipeline_builder.agents.incidents import Incident
from pipeline_builder.agents.loop import CallRecord, Result, decide
from pipeline_builder.agents.repair_tools import RepairState
from pipeline_builder.agents.specs import AgentSpec
from pipeline_builder.discovery import TYPE_SHARE
from pipeline_builder.validation import ENUM_MIN_SHARE

DATE_CANDIDATES = [
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d.%m.%Y",
    "%d-%m-%Y",
    "%Y/%m/%d",
    "%Y%m%d",
    "%d %b %Y",
    "%b %d, %Y",
    "%Y-%m-%d %H:%M:%S",
    "%d/%m/%Y %H:%M",
]
UNIT_ERROR_SHARE = 0.5
EXACT_COPY_SHARE = 0.9
NULL_CLUSTER_FACTOR = 3.0


class _Session:
    def __init__(self, spec: AgentSpec, ctx: InvestigationContext, result: Result) -> None:
        self.spec, self.ctx, self.result = spec, ctx, result

    def call(self, name: str, **args: Any) -> tuple[str, dict[str, Any]]:
        tool = next(t for t in self.spec.tools if t.name == name)
        cid = f"d{len(self.result.calls) + 1}"
        try:
            out = tool.handler(self.ctx, **args)
        except Exception as exc:  # same containment as the model loop
            out = {"error": f"{type(exc).__name__}: {exc}"}
        self.result.calls.append(
            CallRecord(cid, name, args, "error" not in out, error=str(out.get("error", "")))
        )
        return cid, out


def _answer(
    status: str,
    cause: str,
    summary: str,
    evidence: list[tuple[str, str]],
    action: str | None = None,
    incident: Incident | None = None,
    values: list[str] | None = None,
    column: str | None = None,
    patch_id: str | None = None,
    handoff: str = "none",
) -> dict[str, Any]:
    change = None
    if action:
        change = {
            "action": action,
            "table": incident.table if incident and incident.table else None,
            "column": column
            if column is not None
            else (incident.column if incident and incident.column else None),
            "values": values or [],
            "rule_id": incident.facts.get("rule_id") if incident else None,
            "patch_id": patch_id,
        }
    return {
        "status": status,
        "root_cause": cause,
        "summary": summary,
        "evidence": [{"tool_call_id": c, "finding": f} for c, f in evidence],
        "interpretations": [],
        "recommended_change": change,
        "validation": "deterministic re-verification on the batch",
        "uncertainty": "medium",
        "handoff_to": handoff,
        "justification": "fixed thresholds",
    }


def _schema(s: _Session, inc: Incident) -> dict[str, Any]:
    if inc.kind == "column_renamed":
        new = str(inc.facts.get("candidate"))
        cid, out = s.call(
            "compare_candidate_mappings", table=inc.table, old_column=inc.column, new_column=new
        )
        rate = out.get("new_values_parse_as_old_type", 0.0)
        if rate >= TYPE_SHARE:
            return _answer(
                "APPROVAL_REQUIRED",
                "source_column_renamed",
                f"{new} carries {inc.column}'s values",
                [(cid, f"{rate:.1%} parse as the old type")],
                "map_renamed_column",
                inc,
                [inc.column],
                new,
            )
        return _answer(
            "INSUFFICIENT_EVIDENCE", "unknown", "rename not supported by the values", [(cid, f"{rate:.1%}")]
        )
    if inc.kind in ("format_changed", "format_unrecognised"):
        cid, prof = s.call("inspect_column_profile", table=inc.table, column=inc.column)
        logical = prof.get("contract_type")
        if logical in ("date", "timestamp"):
            have = set(prof.get("contract_formats") or [])
            cid2, out = s.call(
                "test_date_formats",
                table=inc.table,
                column=inc.column,
                formats=[f for f in DATE_CANDIDATES if f not in have][:8],
            )
            rates = out.get("formats", {})
            best = max(rates, key=rates.get) if rates else None
            if best:
                return _answer(
                    "APPROVAL_REQUIRED",
                    "new_date_encoding",
                    f"values parse as {best}",
                    [(cid, "contract format fails"), (cid2, f"{best} parses {rates[best]:.1%}")],
                    "add_date_format",
                    inc,
                    [best],
                )
        if logical == "decimal":
            cid2, out = s.call(
                "test_numeric_formats", table=inc.table, column=inc.column, styles=["plain", "decimal_comma"]
            )
            rate = out.get("styles", {}).get("decimal_comma", 0.0)
            if rate >= TYPE_SHARE:
                return _answer(
                    "APPROVAL_REQUIRED",
                    "new_number_encoding",
                    "values use a decimal comma",
                    [(cid2, f"decimal_comma parses {rate:.1%}")],
                    "set_decimal_comma",
                    inc,
                )
        return _answer(
            "RECOMMENDATION_READY",
            "unknown",
            "no single encoding explains the values",
            [(cid, "profile")],
            "keep_as_text",
            inc,
        )
    cid, out = s.call("compare_previous_schema", table=inc.table)
    return _answer(
        "RECOMMENDATION_READY",
        inc.kind if inc.kind in ("table_missing", "column_removed") else "unknown",
        inc.summary,
        [(cid, "structure differs from the contract")],
        "investigate_upstream",
        inc,
    )


def _dq(s: _Session, inc: Incident) -> dict[str, Any]:
    t, c = inc.table, inc.column
    if inc.kind == "unexpected_category":
        cid, out = s.call("analyse_category_drift", table=t, column=c)
        unexpected = out.get("unexpected_values", [])
        new = [u for u in unexpected if (u["edit_distance"] or 99) > 2 and u["share"] >= ENUM_MIN_SHARE]
        if new:
            return _answer(
                "APPROVAL_REQUIRED",
                "new_legitimate_category",
                f"{new[0]['value']} is a new category",
                [(cid, f"{new[0]['share']:.2%} of rows, far from allowed values")],
                "add_allowed_value",
                inc,
                [new[0]["value"]],
            )
        return _answer(
            "RESOLVED",
            "typo_defects",
            "unexpected values are near-spellings of allowed ones",
            [(cid, f"{len(unexpected)} values within 2 edits")],
            "keep_rule",
            inc,
        )
    if inc.kind == "numeric_outliers":
        rule = next((r for r in s.ctx.rules if r.id == inc.facts.get("rule_id")), None)
        group = rule.kwargs.get("group_by") if rule else None
        cid, out = s.call(
            "evaluate_numeric_outliers",
            table=t,
            column=c,
            method="group_median" if group else "log_mad",
            group_by=group,
        )
        share = out.get("share_of_flagged_values_that_are_100x_round", 0.0)
        if share >= UNIT_ERROR_SHARE:
            return _answer(
                "RESOLVED",
                "unit_or_scale_error",
                "flagged values are about 100x their group",
                [(cid, f"{share:.0%} are ~100x")],
                "keep_rule",
                inc,
            )
        return _answer(
            "RECOMMENDATION_READY",
            "unknown",
            "large values without a common factor",
            [(cid, f"{out.get('flagged', 0)} flagged")],
            "investigate_upstream",
            inc,
        )
    if inc.kind == "duplicate_keys":
        cid, out = s.call("evaluate_duplicate_records", table=t)
        rep = out.get("later_rows_with_repeated_key") or 0
        exact = out.get("of_which_exact_copies") or 0
        if rep and exact / rep >= EXACT_COPY_SHARE:
            return _answer(
                "RESOLVED",
                "duplicate_delivery",
                "repeated keys are exact copies of earlier rows",
                [(cid, f"{exact}/{rep} exact copies")],
                "keep_rule",
                inc,
            )
        return _answer(
            "RECOMMENDATION_READY",
            "conflicting_records",
            "repeated keys with differing values",
            [(cid, f"{exact}/{rep} exact")],
            "investigate_upstream",
            inc,
        )
    if inc.kind == "null_values":
        cid, out = s.call("investigate_null_patterns", table=t, column=c)
        deciles = out.get("null_rate_by_file_position_decile") or [0.0]
        mean = max(out.get("null_rate", 0.0), 1e-9)
        if max(deciles) >= NULL_CLUSTER_FACTOR * mean:
            return _answer(
                "RECOMMENDATION_READY",
                "upstream_missing_records",
                "nulls cluster in one part of the file",
                [(cid, f"max decile {max(deciles):.1%} vs {mean:.1%} overall")],
                "investigate_upstream",
                inc,
            )
        return _answer(
            "RESOLVED",
            "null_values_in_source",
            "nulls are spread through the file",
            [(cid, f"{mean:.2%} null")],
            "keep_rule",
            inc,
        )
    if inc.kind == "orphan_references":
        cid, out = s.call("inspect_relationship_failures", table=t, column=c)
        return _answer(
            "RESOLVED",
            "upstream_missing_records",
            "references to keys absent from the parent file",
            [(cid, "orphans in the source")],
            "keep_rule",
            inc,
        )
    if inc.kind != "children_of_quarantined_parents":
        cid, out = s.call("inspect_quarantine_summary", table=t)
        return _answer(
            "RESOLVED",
            "invalid_values",
            f"{inc.facts.get('rows')} rows break {inc.facts.get('rule_id')}",
            [(cid, "rows quarantined by the contract rule")],
            "keep_rule",
            inc,
        )
    cid, out = s.call("estimate_downstream_impact", table=t)
    return _answer(
        "RECOMMENDATION_READY",
        "parent_quarantine_cascade",
        inc.summary,
        [(cid, "children reference quarantined parents")],
        "investigate_upstream",
        inc,
    )


REPAIR_CAUSES = {
    "missing_ref": "edited_model_bad_ref",
    "missing_column": "edited_model_bad_column",
    "missing_source": "missing_source",
}


def _repair(s: _Session, inc: Incident) -> dict[str, Any]:
    cid, failure = s.call("inspect_dbt_failure")
    failures = failure.get("failures", [])
    if not failures:
        return _answer("INSUFFICIENT_EVIDENCE", "unknown", "no failing node reported", [(cid, "no failures")])
    first = next((f for f in failures if f["node"].startswith("model.")), failures[0])
    node = first["node"]
    model = node.split(".")[2] if node.count(".") >= 2 else node
    cid2, gen = s.call("inspect_generated_model", model=model)
    if "error" in gen:
        return _answer("INSUFFICIENT_EVIDENCE", "unknown", f"cannot inspect {model}", [(cid, first["kind"])])
    if gen.get("matches_generator_output"):
        return _answer(
            "ESCALATE",
            "source_schema_change",
            "the generated model fails as generated",
            [(cid, first["kind"]), (cid2, "model matches the generator")],
            handoff="schema",
        )
    cid3, prop = s.call(
        "propose_structured_patch", model=model, operation="restore_generated_model", old=None, new=None
    )
    pid = prop.get("patch_id")
    if not pid:
        return _answer(
            "INSUFFICIENT_EVIDENCE", "unknown", "no patch could be staged", [(cid3, str(prop.get("error")))]
        )
    s.call("validate_candidate_patch", patch_id=pid)
    cid5, build = s.call("run_isolated_tests", patch_id=pid)
    cause = REPAIR_CAUSES.get(first["kind"], "unknown")
    if build.get("ok"):
        return _answer(
            "APPROVAL_REQUIRED",
            cause,
            f"{model} was edited away from the generated SQL",
            [(cid2, "model differs from generator"), (cid5, "isolated build passed")],
            "apply_patch",
            inc,
            patch_id=pid,
        )
    return _answer(
        "INSUFFICIENT_EVIDENCE",
        cause,
        "restoring the generated model did not fix the build",
        [(cid5, "isolated build failed")],
    )


def investigate(
    spec: AgentSpec, incident: Incident, ctx: InvestigationContext, repair: RepairState | None = None
) -> Result:
    result = Result(incident.incident_id, spec.name, "deterministic", "rules", "FAILED")
    s = _Session(spec, ctx, result)
    if spec.name == "schema":
        final = _schema(s, incident)
    elif spec.name == "data_quality":
        final = _dq(s, incident)
    else:
        final = _repair(s, incident)
    result.iterations = 1
    decide(spec, final, result, ctx, repair)
    result.stop_reason = "deterministic"
    return result
