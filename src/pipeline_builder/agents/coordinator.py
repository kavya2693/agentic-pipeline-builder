"""Routes incidents to agents, handles handoffs and fallback, and records approval requests."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

from pipeline_builder import contracts, validation
from pipeline_builder.agents import changes, fallback
from pipeline_builder.agents.context import InvestigationContext, profile_batch
from pipeline_builder.agents.incidents import DATA_QUALITY, SCHEMA, Incident
from pipeline_builder.agents.loop import Result, investigate
from pipeline_builder.agents.repair_tools import RepairState, patch_record
from pipeline_builder.agents.specs import DQ_AGENT, SCHEMA_AGENT, AgentSpec, repair_agent
from pipeline_builder.approvals import ApprovalStore
from pipeline_builder.discovery import Catalog, infer_catalog, load_batch
from pipeline_builder.llm.base import Provider
from pipeline_builder.llm.pricing import Ledger, Price
from pipeline_builder.llm.settings import LLMSettings
from pipeline_builder.observability import EventLog
from pipeline_builder.orchestrator import RunContext

MAX_HANDOFFS = 1


@dataclass
class Investigation:
    incident: Incident
    results: list[Result] = field(default_factory=list)

    @property
    def outcome(self) -> str:
        return self.results[-1].outcome if self.results else "FAILED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "incident": self.incident.to_dict(),
            "outcome": self.outcome,
            "results": [r.to_dict() for r in self.results],
        }


def spec_for(agent: str, repair: RepairState) -> AgentSpec:
    return {SCHEMA: SCHEMA_AGENT, DATA_QUALITY: DQ_AGENT}.get(agent) or repair_agent(repair)


def context_from_batch(
    raw: Path,
    contract: Path,
    batch_date: date,
    run_id: str = "adhoc",
    previous_profile: dict[str, Any] | None = None,
    detect_drift: bool = True,
) -> tuple[InvestigationContext, str]:
    """Load a batch against a contract and check it, without building anything."""
    from pipeline_builder import drift, integrity
    from pipeline_builder.discovery import batch_fingerprint

    catalog, rules = contracts.load(contract)
    loaded = load_batch(raw)
    by_file = {f.file: t for t, (_, _, f) in loaded.items()}
    all_frames = {t: df for t, (_, df, _) in loaded.items()}
    inferred = infer_catalog({t: (p.name, df) for t, (p, df, _) in loaded.items()})
    frames = {t: all_frames[by_file[s.file]] for t, s in catalog.tables.items() if s.file in by_file}
    findings = drift.compare(catalog, rules, inferred, all_frames) if detect_drift else []
    broken = {(f.table, f.column) for f in drift.breaking(findings)}
    # Checks run on what the batch still has; what it lost is reported as drift.
    present = Catalog(
        {
            t: replace(s, columns=[c for c in s.columns if c.name in frames[t].columns])
            for t, s in catalog.tables.items()
            if t in frames
        },
        [
            f
            for f in catalog.foreign_keys
            if f.table in frames
            and f.ref_table in frames
            and f.column in frames[f.table].columns
            and f.ref_column in frames[f.ref_table].columns
        ],
    )
    usable = [
        r
        for r in rules
        if r.table in frames
        and all(c in frames[r.table].columns and (r.table, c) not in broken for c in r.columns)
        and (r.kwargs.get("ref_table") is None or r.kwargs["ref_table"] in frames)
    ]
    flags = validation.run_rules(usable, present, frames, batch_date)
    summary = validation.summarise(flags, present)
    rel = integrity.reconcile(present, frames, flags, "keep_flagged")
    store = contract if contracts.is_store(contract) else None
    ctx = InvestigationContext(
        run_id=run_id,
        batch_date=batch_date.isoformat(),
        catalog=present,
        frames=frames,
        rules=usable,
        flags=flags,
        summary=summary,
        inferred=inferred,
        contract_catalog=catalog,
        contract_rules=rules,
        contract_store=store,
        contract_history=[
            {"version": v.version, "parent": v.parent, "reason": v.reason, "created_at": v.created_at}
            for v in contracts.history(store)
        ]
        if store
        else [],
        previous_profile=previous_profile,
        drift=findings,
        integrity=rel,
        batch_date_obj=batch_date,
        contract_version=contracts.current_version(contract),
        raw=raw,
    )
    # Every file in the folder, as approvals.apply measures it: an extra file is a changed batch.
    return ctx, batch_fingerprint({t: f for t, (_, _, f) in loaded.items()})


def context_from_run(rc: RunContext, contract: Path | None = None) -> InvestigationContext:
    """Investigation context for a run that got as far as validation (and possibly dbt)."""
    assert rc.catalog is not None and rc.flags is not None and rc.summary is not None
    contract_catalog, contract_rules = contracts.load(contract) if contract else (None, None)
    store = contract if contract and contracts.is_store(contract) else None
    return InvestigationContext(
        run_id=rc.run_id,
        batch_date=rc.cfg.as_of.isoformat(),
        catalog=rc.catalog,
        frames=rc.frames,
        rules=rc.rules,
        flags=rc.flags,
        summary=rc.summary,
        contract_catalog=contract_catalog,
        contract_rules=contract_rules,
        contract_store=store,
        contract_version=rc.contract_version,
        raw=rc.cfg.raw,
        drift=rc.drift,
        integrity=rc.integrity,
        dbt=rc.dbt,
        dbt_dir=rc.dbt_dir,
        warehouse=rc.warehouse,
        workspace=rc.run_dir / "repair_workspace",
        batch_date_obj=rc.cfg.as_of,
    )


def _impact(ctx: InvestigationContext, change: dict[str, Any]) -> dict[str, Any]:
    t, c = change.get("table"), change.get("column")
    flags = ctx.flags
    rows = flags[(flags["table"] == t) & (flags["column"] == c)]["row"].nunique() if len(flags) else 0
    tables = ctx.summary[ctx.summary["table"] == t].to_dict(orient="records") if t else []
    return {"rows_flagged_on_column": int(rows), "table": tables[0] if tables else None}


def _evidence(r: Result) -> list[dict[str, Any]]:
    """Each cited call with what was actually run; the model's wording is kept but labelled as its claim."""
    calls = {c.call_id: c for c in r.calls}
    out = []
    for e in r.evidence:
        c = calls[e["tool_call_id"]]
        out.append(
            {"tool_call_id": c.call_id, "tool": c.tool, "arguments": c.arguments, "model_claim": e["finding"]}
        )
    return out


def _request_approval(
    store: ApprovalStore,
    inv: Investigation,
    r: Result,
    ctx: InvestigationContext,
    fingerprint: str,
    repair: RepairState,
) -> None:
    change = r.recommended_change
    assert change is not None
    if change["action"] == "apply_patch":
        patch = repair.patches[change["patch_id"]]
        record = patch_record(patch, repair)
        a = store.create(
            inv.incident.incident_id,
            ctx.run_id,
            change,
            original={"model": patch.model, "sha256": patch.base_sha256},
            proposed={"model": patch.model, "diff": patch.diff, "sha256": record["new_text_sha256"]},
            evidence=_evidence(r),
            validation=r.verification | {"results": record["results"]},
            impact={"model": patch.model},
            contract_version=ctx.contract_version,
            fingerprint=fingerprint,
            patch={
                "model": patch.model,
                "base_sha256": patch.base_sha256,
                "new_text": patch.new_text,
                "diff": patch.diff,
            },
        )
    else:
        catalog = ctx.contract_catalog or ctx.catalog
        rules = ctx.contract_rules or ctx.rules
        new_catalog, new_rules = changes.apply(change, catalog, rules)
        a = store.create(
            inv.incident.incident_id,
            ctx.run_id,
            change,
            original=changes.describe_current(change, catalog, rules),
            proposed=changes.describe_current(
                {**change, "values": []} if change["action"] == "map_renamed_column" else change,
                new_catalog,
                new_rules,
            ),
            evidence=_evidence(r),
            validation=r.verification,
            impact=_impact(ctx, change),
            contract_path=ctx.contract_store,
            contract_version=ctx.contract_version,
            fingerprint=fingerprint,
            raw_path=ctx.raw,
        )
    r.approval_id = a.approval_id


def run_investigations(
    ctx: InvestigationContext,
    incidents: list[Incident],
    provider: Provider | None,
    settings: LLMSettings,
    price: Price,
    ledger: Ledger | None,
    events: EventLog,
    approvals: ApprovalStore | None = None,
    fingerprint: str = "",
) -> list[Investigation]:
    out = []
    for inc in incidents:
        inv = Investigation(inc)
        repair = RepairState(max_attempts=settings.max_repair_attempts)
        agent, handoff_note, hops = inc.agent, None, 0
        while True:
            spec = spec_for(agent, repair)
            if provider is None:
                r = fallback.investigate(spec, inc, ctx, repair)
            else:
                r = investigate(
                    spec, inc, ctx, provider, settings, price, ledger, events, repair, handoff_note
                )
                if r.outcome == "FALLBACK_USED":
                    fb = fallback.investigate(spec, inc, ctx, repair)
                    inv.results.append(r)
                    r = fb
                    r.stop_reason = f"fallback after: {inv.results[-1].stop_reason}"
            inv.results.append(r)
            nxt = r.handoff_to
            if nxt in ("none", agent) or hops >= MAX_HANDOFFS or r.outcome == "APPROVAL_REQUIRED":
                break
            events.emit(
                run_id=ctx.run_id, incident_id=inc.incident_id, agent=agent, event="handoff", detail=nxt
            )
            handoff_note = f"{agent} agent concluded {r.root_cause}: {r.summary}"
            agent, hops = nxt, hops + 1
        final = inv.results[-1]
        if final.outcome == "APPROVAL_REQUIRED" and approvals is not None:
            _request_approval(approvals, inv, final, ctx, fingerprint, repair)
            events.emit(
                run_id=ctx.run_id,
                incident_id=inc.incident_id,
                event="approval_requested",
                approval_status="pending",
                detail=final.approval_id,
            )
        out.append(inv)
    return out


def write_report(folder: Path, ctx: InvestigationContext, investigations: list[Investigation]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "investigations.json"
    path.write_text(json.dumps([i.to_dict() for i in investigations], indent=2, default=str))
    (folder / "profile.json").write_text(json.dumps(profile_batch(ctx.catalog, ctx.frames), default=str))
    return path


def previous_profile(runs_dir: Path, exclude: str | None = None) -> dict[str, Any] | None:
    """The batch profile of the most recent earlier run, if one was recorded."""
    if not runs_dir.exists():
        return None
    for run in sorted((p for p in runs_dir.iterdir() if p.is_dir() and p.name != exclude), reverse=True):
        prof = run / "profile.json"
        if prof.exists():
            loaded: dict[str, Any] = json.loads(prof.read_text())
            return loaded
    return None
