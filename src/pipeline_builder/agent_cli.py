"""Commands for incident investigation, approvals, evaluation and the dashboard."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

from pipeline_builder.agents.coordinator import (
    Investigation,
    context_from_batch,
    previous_profile,
    run_investigations,
    write_report,
)
from pipeline_builder.agents.incidents import detect
from pipeline_builder.approvals import ApprovalError, ApprovalStore
from pipeline_builder.llm.base import Provider, ProviderError
from pipeline_builder.llm.factory import make_provider
from pipeline_builder.llm.pricing import Ledger, Price, price_for
from pipeline_builder.llm.settings import LLMSettings
from pipeline_builder.observability import EventLog
from pipeline_builder.orchestrator import new_run_id

PAID = ("openai",)


class SpendNotConfirmedError(SystemExit):
    pass


def model_setup(
    provider: str | None, confirm_spend: bool, out: Path, budget: float | None = None
) -> tuple[LLMSettings, Provider | None, Price, Ledger | None]:
    """Settings, provider, price and spending ledger. A paid provider needs explicit confirmation."""
    settings = LLMSettings.from_env()
    if provider:
        settings.provider = provider
    if budget is not None:
        settings.max_budget_usd = budget
    if settings.provider in PAID and not confirm_spend:
        raise SpendNotConfirmedError(
            f"provider {settings.provider} makes paid API calls (budget ${settings.max_budget_usd:.2f}). "
            "Pass --confirm-spend to allow them, or --provider none for the deterministic investigator."
        )
    try:
        model = make_provider(settings)
    except ProviderError as exc:
        raise SystemExit(f"cannot start provider {settings.provider}: {exc}") from None
    price = price_for(settings)
    ledger = Ledger(out / "llm_ledger.json", settings.max_budget_usd) if settings.provider in PAID else None
    return settings, model, price, ledger


def print_investigations(invs: list[Investigation]) -> None:
    print(f"{'incident':16} {'kind':32} {'subject':32} {'outcome':22} {'cause':26} approval")
    for inv in invs:
        r = inv.results[-1]
        subject = ".".join(x for x in (inv.incident.table, inv.incident.column) if x) or "-"
        print(
            f"{inv.incident.incident_id:16} {inv.incident.kind:32} {subject:32} {inv.outcome:22} "
            f"{r.root_cause:26} {r.approval_id or ''}"
        )


def cmd_investigate(args: argparse.Namespace) -> int:
    run_id = new_run_id()
    folder = args.out / "investigations" / run_id
    ctx, fp = context_from_batch(
        args.raw,
        args.contract,
        date.fromisoformat(args.batch_date),
        run_id,
        previous_profile(args.out / "investigations", exclude=run_id),
    )
    incidents = detect(ctx, fp)
    if args.kind:
        incidents = [i for i in incidents if i.kind in args.kind]
    incidents = incidents[: args.max_incidents]
    if args.list:
        for i in incidents:
            print(f"{i.incident_id}  {i.agent:12} {i.kind:32} {i.summary}")
        return 0
    settings, provider, price, ledger = model_setup(args.provider, args.confirm_spend, args.out)
    approvals = ApprovalStore(args.out / "approvals.db")
    events = EventLog(folder / "events.jsonl")
    events.emit(run_id=run_id, event="settings", detail=json.dumps(settings.describe()))
    invs = run_investigations(ctx, incidents, provider, settings, price, ledger, events, approvals, fp)
    path = write_report(folder, ctx, invs)
    print_investigations(invs)
    print(f"\n{len(invs)} incidents; report {path}; events {folder / 'events.jsonl'}")
    if ledger is not None:
        print(f"estimated spend ${ledger.spent_usd:.4f} of ${ledger.limit_usd:.2f}")
    return 0


def _show(a: Any) -> None:
    print(json.dumps({k: v for k, v in a.to_dict().items() if k != "patch"}, indent=2, default=str))
    if a.patch:
        print(a.patch.get("diff", ""))


def cmd_approvals(args: argparse.Namespace) -> int:
    store = ApprovalStore(args.db)
    try:
        if args.action == "list":
            for a in store.requests(args.status):
                c = a.change
                target = f"{c.get('table')}.{c.get('column')}"
                print(
                    f"{a.approval_id}  {a.status:20} {a.incident_id}  {c['action']} {target}",
                    c.get("values") or "",
                )
            return 0
        if not args.id:
            raise ApprovalError("an approval id is required")
        if args.action == "show":
            _show(store.get(args.id))
            return 0
        if args.action in ("approve", "reject") and not args.reviewer:
            raise ApprovalError("--reviewer is required")
        if args.action == "approve":
            a = store.approve(args.id, args.reviewer, args.note)
        elif args.action == "reject":
            a = store.reject(args.id, args.reviewer, args.note)
        elif args.action == "apply":
            a = store.apply(args.id, args.reviewer or "cli", args.dbt_dir)
        else:
            a = store.rollback(args.id, args.reviewer or "cli", args.dbt_dir)
    except ApprovalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{a.approval_id}: {a.status}  {a.history[-1]['note']}")
    return 0 if a.status not in ("stale", "revalidation_failed") else 1


def cmd_eval(args: argparse.Namespace) -> int:
    from pipeline_builder.evals import harness

    provider = None
    price, ledger = None, None
    settings = LLMSettings(provider="none")
    if args.arm == "real":
        settings, provider, price, ledger = model_setup(
            None, args.confirm_spend, args.work, args.max_budget_usd
        )
        if provider is None:
            raise SystemExit("the real arm needs LLM_PROVIDER=openai or ollama")
    name = f"{args.arm}-{args.seed}" + (f"-{args.tag}" if args.tag else "")
    cases = harness.run_arm(
        args.arm, args.work, settings, provider, price, ledger, args.only, args.seed, name
    )
    path = harness.write(args.arm, cases, args.out / name, settings, provider, args.seed)
    print(path.read_text())
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    app = Path(__file__).parent / "dashboard" / "app.py"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(app),
        "--server.port",
        str(args.port),
        "--server.address",
        "127.0.0.1",
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
        "--",
        "--data",
        str(args.data),
    ]
    return subprocess.call(cmd)


def add_commands(sub: Any) -> None:
    i = sub.add_parser("investigate", help="detect incidents in a batch and investigate them")
    i.add_argument("--raw", type=Path, required=True)
    i.add_argument("--contract", type=Path, required=True, help="contract store to check the batch against")
    i.add_argument("--batch-date", required=True)
    i.add_argument("--out", type=Path, default=Path("generated"))
    i.add_argument(
        "--provider",
        choices=["openai", "ollama", "none"],
        default=None,
        help="overrides LLM_PROVIDER; none = deterministic investigator",
    )
    i.add_argument("--confirm-spend", action="store_true", help="allow paid model API calls")
    i.add_argument("--max-incidents", type=int, default=20)
    i.add_argument("--kind", action="append", help="only incidents of this kind (repeatable)")
    i.add_argument("--list", action="store_true", help="list incidents without investigating")
    i.set_defaults(func=cmd_investigate)

    a = sub.add_parser("approvals", help="review, apply and roll back recommended changes")
    a.add_argument("action", choices=["list", "show", "approve", "reject", "apply", "rollback"])
    a.add_argument("id", nargs="?")
    a.add_argument("--db", type=Path, default=Path("generated/approvals.db"))
    a.add_argument("--status", default=None)
    a.add_argument("--reviewer", default=None)
    a.add_argument("--note", default="")
    a.add_argument("--dbt-dir", type=Path, default=Path("generated/dbt"))
    a.set_defaults(func=cmd_approvals)

    e = sub.add_parser("eval", help="run the incident scenarios through one evaluation arm")
    e.add_argument("--arm", choices=["deterministic", "mock", "real"], required=True)
    e.add_argument("--work", type=Path, default=Path("generated/eval"))
    e.add_argument("--out", type=Path, default=Path("outputs/eval"))
    e.add_argument("--seed", type=int, default=7)
    e.add_argument("--tag", default="", help="suffix for the output folder, to keep an earlier run")
    e.add_argument("--only", action="append", help="only this scenario (repeatable)")
    e.add_argument("--max-budget-usd", type=float, default=None)
    e.add_argument("--confirm-spend", action="store_true")
    e.set_defaults(func=cmd_eval)

    d = sub.add_parser("dashboard", help="local dashboard over generated artifacts")
    d.add_argument("--port", type=int, default=8502)
    d.add_argument("--data", type=Path, default=Path("."))
    d.set_defaults(func=cmd_dashboard)
