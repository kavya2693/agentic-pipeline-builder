"""The bounded investigation loop and the code that turns a model's answer into an outcome.

The model chooses which tool to call next. Code enforces everything else: the tool
allowlist, argument validation, duplicate calls, iteration, tool-call, token, time and cost
limits, and the final outcome. A model's status is advisory: a material change always needs
approval, a change that weakens validation is blocked, a change that fails deterministic
re-verification is reported as insufficient evidence, and cited evidence must point at a tool
call that actually ran and succeeded.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from pipeline_builder.agents import changes
from pipeline_builder.agents.context import InvestigationContext, UnknownNameError
from pipeline_builder.agents.incidents import Incident
from pipeline_builder.agents.redact import clean
from pipeline_builder.agents.repair_tools import RepairState, validate_candidate_patch
from pipeline_builder.agents.specs import AgentSpec
from pipeline_builder.agents.tools import ToolArgumentError, bounded, parse_arguments, signature, validate
from pipeline_builder.llm.base import Provider, ProviderError, Usage
from pipeline_builder.llm.pricing import BudgetExceededError, Ledger, Price
from pipeline_builder.llm.settings import LLMSettings
from pipeline_builder.observability import EventLog

OUTCOMES = (
    "RESOLVED",
    "RECOMMENDATION_READY",
    "APPROVAL_REQUIRED",
    "INSUFFICIENT_EVIDENCE",
    "POLICY_BLOCKED",
    "FALLBACK_USED",
    "FAILED",
)
CHARS_PER_TOKEN = 3.5
MAX_SCHEMA_RETRIES = 1


@dataclass
class CallRecord:
    call_id: str
    tool: str
    arguments: dict[str, Any]
    ok: bool
    duplicate: bool = False
    error: str = ""


@dataclass
class Result:
    incident_id: str
    agent: str
    provider: str
    model: str
    outcome: str
    stop_reason: str = ""
    model_status: str = ""
    root_cause: str = ""
    summary: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    rejected_evidence: list[dict[str, Any]] = field(default_factory=list)
    interpretations: list[dict[str, Any]] = field(default_factory=list)
    recommended_change: dict[str, Any] | None = None
    verification: dict[str, Any] = field(default_factory=dict)
    uncertainty: str = ""
    handoff_to: str = "none"
    justification: str = ""
    calls: list[CallRecord] = field(default_factory=list)
    iterations: int = 0
    limit_reached: bool = False
    usage: Usage = field(default_factory=Usage)
    estimated_usd: float = 0.0
    seconds: float = 0.0
    approval_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _screen(value: Any) -> Any:
    """Facts carry names and values taken from the batch; screen every string in them."""
    if isinstance(value, str):
        return clean(value, 120)
    if isinstance(value, dict):
        return {clean(str(k), 60): _screen(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_screen(v) for v in value[:20]]
    return value


def user_prompt(incident: Incident, ctx: InvestigationContext, handoff: str | None) -> str:
    parts = [
        f"Incident {incident.incident_id} ({incident.kind}) in batch dated {ctx.batch_date}.",
        f"Table: {clean(incident.table or '-', 60)}  Column: {clean(incident.column or '-', 60)}",
        f"Detected: {clean(incident.summary, 300)}",
        f"Facts: {json.dumps(_screen(incident.facts), default=str)}",
        f"Tables in batch: {', '.join(clean(t, 60) for t in sorted(ctx.frames))}",
    ]
    if handoff:
        parts.append(f"Handed over by another agent: {clean(handoff, 400)}")
    return "\n".join(parts)


def _estimate_tokens(history: list[Any]) -> int:
    return int(len(json.dumps(history, default=str)) / CHARS_PER_TOKEN)


def _run_tool(
    spec: AgentSpec, ctx: InvestigationContext, name: str, raw: str
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    tool = next((t for t in spec.tools if t.name == name), None)
    if tool is None:
        return {"error": f"unknown tool {name!r}; available: {[t.name for t in spec.tools]}"}, {}, False
    try:
        args = parse_arguments(raw, tool)
    except ToolArgumentError as exc:
        return {"error": f"invalid arguments: {exc}"}, {}, False
    try:
        out = tool.handler(ctx, **args)
    except (UnknownNameError, ValueError, KeyError) as exc:
        return {"error": clean(str(exc), 300)}, args, False
    except Exception as exc:  # a tool bug must not end the investigation or leak a traceback
        return {"error": f"tool failed: {type(exc).__name__}"}, args, False
    # A build result carries an empty "error" field when it succeeds.
    return out, args, not out.get("error")


def decide(
    spec: AgentSpec,
    final: dict[str, Any],
    result: Result,
    ctx: InvestigationContext,
    repair: RepairState | None,
) -> None:
    """Fill the outcome from the answer, by code, never by taking the model's status at its word."""
    ok_calls = {c.call_id for c in result.calls if c.ok and not c.duplicate}
    for e in final.get("evidence", []):
        (result.evidence if e["tool_call_id"] in ok_calls else result.rejected_evidence).append(e)
    result.model_status = final["status"]
    result.root_cause = final["root_cause"]
    result.summary = clean(final["summary"], 400)
    result.interpretations = final["interpretations"]
    result.uncertainty = final["uncertainty"]
    result.handoff_to = final["handoff_to"]
    result.justification = clean(final["justification"], 400)
    change = final.get("recommended_change")
    result.recommended_change = change
    action = change["action"] if change else "no_change"

    if action in changes.BLOCKED_ACTIONS:
        result.outcome, result.verification = "POLICY_BLOCKED", {"reason": f"{action} weakens validation"}
        return
    if final["status"] in ("INSUFFICIENT_EVIDENCE", "ESCALATE"):
        result.outcome = "INSUFFICIENT_EVIDENCE"
        return
    if not result.evidence:
        result.outcome = "INSUFFICIENT_EVIDENCE"
        result.verification = {"reason": "no cited evidence matches a successful tool call"}
        return
    if action in changes.CONTRACT_ACTIONS:
        assert change is not None
        cited = {e["tool_call_id"] for e in result.evidence}
        about = [
            c for c in result.calls if c.call_id in cited and c.arguments.get("table") == change["table"]
        ]
        if not about:
            result.outcome = "INSUFFICIENT_EVIDENCE"
            result.verification = {"reason": f"no cited tool call examined table {change.get('table')!r}"}
            return
        catalog = ctx.contract_catalog or ctx.catalog
        rules = ctx.contract_rules or ctx.rules
        check = changes.verify(change, catalog, rules, ctx.frames)
        result.verification = asdict(check)
        result.outcome = (
            "APPROVAL_REQUIRED"
            if check.ok
            else ("POLICY_BLOCKED" if check.blocked else "INSUFFICIENT_EVIDENCE")
        )
        return
    if action == "apply_patch":
        assert change is not None
        pid = change.get("patch_id") or ""
        known = repair is not None and pid in repair.patches
        build = (repair.results.get(pid, {}).get("build") if repair else None) or {}
        # Static checks are re-run here by code, whether or not the model asked for them.
        checks = validate_candidate_patch(ctx, repair, pid) if known and repair is not None else {}
        ok = known and bool(build.get("ok")) and bool(checks.get("ok"))
        result.verification = {
            "patch_id": pid,
            "patch_known": known,
            "isolated_build_ok": bool(build.get("ok")),
            "static_checks": checks,
        }
        result.outcome = "APPROVAL_REQUIRED" if ok else "INSUFFICIENT_EVIDENCE"
        return
    result.outcome = (
        "RESOLVED"
        if final["status"] == "RESOLVED" and action in ("keep_rule", "no_change")
        else "RECOMMENDATION_READY"
    )


def investigate(
    spec: AgentSpec,
    incident: Incident,
    ctx: InvestigationContext,
    provider: Provider,
    settings: LLMSettings,
    price: Price,
    ledger: Ledger | None,
    events: EventLog,
    repair: RepairState | None = None,
    handoff: str | None = None,
) -> Result:
    result = Result(incident.incident_id, spec.name, provider.name, provider.model, "FAILED")
    schema = spec.output_schema()
    specs = [t.spec() for t in spec.tools]
    history = provider.start(spec.system_prompt, user_prompt(incident, ctx, handoff))
    seen: dict[str, str] = {}
    schema_retries = 0
    t0 = time.perf_counter()
    base = {
        "run_id": ctx.run_id,
        "incident_id": incident.incident_id,
        "agent": spec.name,
        "provider": provider.name,
        "model": provider.model,
    }
    events.emit(**base, event="investigation_started", detail=incident.kind)

    final: dict[str, Any] | None = None
    max_iterations = settings.iterations_for(spec.name)
    while result.iterations < max_iterations:
        result.iterations += 1
        elapsed = time.perf_counter() - t0
        last = (
            result.iterations == max_iterations
            or len(result.calls) >= settings.max_tool_calls
            or elapsed > settings.timeout_seconds
        )
        if last:
            result.limit_reached = True
            history = provider.note(history, "No more tool calls are available. Give your final answer now.")
        est = _estimate_tokens([history, specs, schema])
        if est > settings.max_input_tokens:
            result.stop_reason = f"input token limit ({est} > {settings.max_input_tokens})"
            result.outcome = "FALLBACK_USED"
            break
        if ledger is not None:
            try:
                ledger.check(price.cost(est, settings.max_output_tokens))
            except BudgetExceededError as exc:
                result.stop_reason = f"budget: {exc}"
                result.outcome = "FALLBACK_USED"
                break
        try:
            turn = provider.respond(history, specs, schema, settings.max_output_tokens, allow_tools=not last)
        except ProviderError as exc:
            result.stop_reason = (
                f"provider {'unavailable' if exc.transient else 'error'}: {clean(str(exc), 200)}"
            )
            result.outcome = "FALLBACK_USED"
            break
        cost = price.cost(turn.usage.input_tokens, turn.usage.output_tokens)
        result.usage.input_tokens += turn.usage.input_tokens
        result.usage.output_tokens += turn.usage.output_tokens
        result.usage.reasoning_tokens += turn.usage.reasoning_tokens
        result.estimated_usd = round(result.estimated_usd + cost, 6)
        if ledger is not None and cost > 0:
            ledger.record(
                provider.model, turn.usage.input_tokens, turn.usage.output_tokens, cost, incident.incident_id
            )
        events.emit(
            **base,
            event="model_turn",
            iteration=result.iterations,
            input_tokens=turn.usage.input_tokens,
            output_tokens=turn.usage.output_tokens,
            reasoning_tokens=turn.usage.reasoning_tokens,
            estimated_usd=round(cost, 6),
            latency_seconds=turn.latency_seconds,
        )

        if turn.tool_calls:
            if last:
                result.stop_reason = "model kept calling tools after the limit"
                break
            outputs = []
            for call in turn.tool_calls:
                if len(result.calls) >= settings.max_tool_calls:
                    out: dict[str, Any] = {"error": "tool call limit reached; give your final answer"}
                    rec = CallRecord(call.call_id, call.name, {}, False, error=out["error"])
                else:
                    sig = call.name + ":" + call.arguments
                    with contextlib.suppress(json.JSONDecodeError):
                        sig = signature(call.name, json.loads(call.arguments or "{}"))
                    if sig in seen:
                        out = {"error": f"duplicate of call {seen[sig]}; reuse that result"}
                        rec = CallRecord(
                            call.call_id, call.name, {}, False, duplicate=True, error=out["error"]
                        )
                    else:
                        out, args, ok = _run_tool(spec, ctx, call.name, call.arguments)
                        rec = CallRecord(
                            call.call_id, call.name, args, ok, error="" if ok else str(out.get("error", ""))
                        )
                        if ok:
                            seen[sig] = call.call_id
                result.calls.append(rec)
                # The id comes first so the model can cite it, and survives truncation.
                outputs.append((call, bounded({"tool_call_id": call.call_id, **out})))
                events.emit(
                    **base,
                    event="tool_call",
                    iteration=result.iterations,
                    tool=call.name,
                    arguments=rec.arguments,
                    outcome="ok" if rec.ok else "error",
                    duplicate=rec.duplicate,
                    detail=rec.error,
                )
            history = provider.extend(history, turn, outputs)
            continue

        candidate = turn.final
        problem = turn.final_error
        if candidate is not None:
            try:
                validate(candidate, schema, "answer")
            except ToolArgumentError as exc:
                problem = str(exc)
        if problem:
            if schema_retries < MAX_SCHEMA_RETRIES and not last:
                schema_retries += 1
                history = provider.note(
                    history, f"The answer was rejected: {clean(problem, 200)}. Answer again."
                )
                continue
            result.stop_reason = f"invalid final answer: {clean(problem, 200)}"
            break
        final = candidate
        break
    else:
        result.stop_reason = "iteration limit"

    if final is not None:
        decide(spec, final, result, ctx, repair)
        result.stop_reason = result.stop_reason or "final answer"
    result.seconds = round(time.perf_counter() - t0, 3)
    events.emit(
        **base,
        event="investigation_finished",
        final_outcome=result.outcome,
        detail=result.stop_reason,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        estimated_usd=result.estimated_usd,
        latency_seconds=result.seconds,
    )
    return result
