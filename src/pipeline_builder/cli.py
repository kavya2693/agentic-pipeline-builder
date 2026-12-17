"""pipeline-builder: raw folder in, catalog + rules + dbt project + Airflow DAG out, then dbt build."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from pipeline_builder import agent_cli, contracts, evaluate, validation
from pipeline_builder.builder import PARENT_POLICIES
from pipeline_builder.describe import ollama_client
from pipeline_builder.discovery import _singular
from pipeline_builder.orchestrator import RunConfig, RunContext, final_state, run, warehouse_run_id


class StaleWarehouseError(RuntimeError):
    """The warehouse was landed by a different run than the one being reported."""


def _check_warehouse(ctx: RunContext) -> None:
    landed = warehouse_run_id(ctx.warehouse.resolve())
    if landed != ctx.run_id:
        raise StaleWarehouseError(f"warehouse holds run {landed}, not {ctx.run_id}")


def sql_vs_pandas(ctx: RunContext) -> dict[str, Any]:
    """Rows the dbt quarantine rejected vs rows the pandas runner blocked, per table."""
    assert ctx.catalog is not None and ctx.flags is not None
    _check_warehouse(ctx)
    blocked = ctx.flags[ctx.flags["severity"] == "block"]
    warned = ctx.flags[ctx.flags["severity"] == "warn"]
    out: dict[str, Any] = {}
    with duckdb.connect(str(ctx.warehouse.resolve())) as con:
        for t in ctx.catalog.tables:
            sql_rows = {
                int(r[0]) for r in con.execute(f"select _row_id from main.stg_{t}__rejected").fetchall()
            }
            pd_rows = set(blocked.loc[blocked["table"] == t, "row"].astype(int))
            sql_warn = {
                int(r[0])
                for r in con.execute(
                    f"select _row_id from main.stg_{t}__checked where len(warned_rules) > 0"
                ).fetchall()
            }
            pd_warn = set(warned.loc[warned["table"] == t, "row"].astype(int))
            out[t] = {
                "sql": len(sql_rows),
                "pandas": len(pd_rows),
                "both": len(sql_rows & pd_rows),
                "only_sql": len(sql_rows - pd_rows),
                "only_pandas": len(pd_rows - sql_rows),
                "warn_only_sql": len(sql_warn - pd_warn),
                "warn_only_pandas": len(pd_warn - sql_warn),
            }
    return out


def mart_counts(ctx: RunContext) -> dict[str, int]:
    assert ctx.plan is not None
    _check_warehouse(ctx)
    names = (
        [f"dim_{_singular(t)}" for t in ctx.plan.dims]
        + [f"fct_{t}" for t in ctx.plan.facts]
        + [f"agg_{t}_daily" for t in ctx.plan.daily]
    )
    with duckdb.connect(str(ctx.warehouse.resolve())) as con:
        return {n: int(con.execute(f"select count(*) from main.{n}").fetchone()[0]) for n in names}  # type: ignore[index]


def generated_size(out: Path) -> dict[str, int]:
    files = [p for p in (out / "dbt").rglob("*") if p.is_file() and p.suffix in {".sql", ".yml"}]
    files = [p for p in files if "target" not in p.parts and "logs" not in p.parts]
    dag = list((out / "airflow").rglob("*.py"))
    return {
        "dbt_files": len(files),
        "dbt_lines": sum(len(p.read_text().splitlines()) for p in files),
        "dag_lines": sum(len(p.read_text().splitlines()) for p in dag),
        "rules": 0,
    }


def score(ctx: RunContext, truth_dir: Path) -> dict[str, Any]:
    assert ctx.catalog is not None and ctx.flags is not None
    truth, defects = evaluate.load_truth(truth_dir)
    schema = evaluate.score_schema(ctx.catalog, truth, ctx.cfg.raw)
    agent = evaluate.score_flags(ctx.flags, defects)
    naive = evaluate.score_flags(
        validation.run_rules(validation.naive_rules(ctx.catalog), ctx.catalog, ctx.frames, ctx.cfg.as_of),
        defects,
    )
    freq_only_rules = validation.build_rules(ctx.catalog, ctx.frames, typo_check=False)
    freq_only = evaluate.score_flags(
        validation.run_rules(freq_only_rules, ctx.catalog, ctx.frames, ctx.cfg.as_of), defects
    )
    return {
        "schema": schema,
        "dq": {"agent": agent, "naive_baseline": naive, "agent_without_typo_check": freq_only},
        "false_alarms_by_rule": evaluate.false_alarms_by_rule(ctx.flags, defects),
    }


def write_report(metrics: dict[str, Any], path: Path) -> None:
    lines = ["# Run report", "", f"Final state: **{metrics['final_state']}**", ""]
    lines += [
        f"Run `{metrics.get('run_id', '')}`, batch date {metrics.get('as_of', '')}, "
        f"input fingerprint `{str(metrics.get('fingerprint', ''))[:16]}`"
        + (f", contract {metrics['contract_version']}" if metrics.get("contract_version") else "")
        + ".",
        "",
    ]
    lines += ["## State log", "", "| state | attempt | event | seconds | failure |", "|---|---|---|---|---|"]
    lines += [
        f"| {e['state']} | {e['attempt']} | {e['event']} | {e['seconds']} | "
        f"{(e.get('failure_class', '') + ': ' + e['detail'][:80]) if e.get('detail') else ''} |"
        for e in metrics["state_log"]
    ]
    if metrics.get("drift"):
        lines += ["", "## Drift against the contract", "", "| kind | table | column | breaking | evidence |"]
        lines += ["|---|---|---|---|---|"]
        lines += [
            f"| {d['kind']} | {d['table']} | {d['column']} | {d['breaking']} | {d['evidence'][:90]} |"
            for d in metrics["drift"]
        ]
    if metrics.get("format_warnings"):
        lines += ["", "## Columns kept as text with an unrecognised format", ""]
        lines += [f"- {k}: {v}" for k, v in metrics["format_warnings"].items()]
    if metrics.get("integrity"):
        lines += [
            "",
            f"## Relationships after quarantine (policy: {metrics['integrity'][0]['policy']})",
            "",
            "| relationship | source orphans | broken by parent quarantine | parent keys | held | amounts |",
            "|---|---|---|---|---|---|",
        ]
        for r in metrics["integrity"]:
            amounts = ", ".join(f"{k} {v:,.2f}" for k, v in r["impact"].items()) or "-"
            lines.append(
                f"| {r['relationship']} | {r['source_orphans']:,} | {r['broken_by_parent_quarantine']:,} "
                f"| {r['parent_keys_quarantined']:,} | {r['held_rows']:,} | {amounts} |"
            )
    if "schema" in metrics:
        s = metrics["schema"]
        lines += [
            "",
            "## Schema inference vs answer key",
            "",
            "| method | columns typed correctly |",
            "|---|---|",
        ]
        for k, v in s["types"].items():
            lines.append(f"| {k} | {v['correct']}/{v['total']} ({v['accuracy']:.1%}) |")
        pk, fk = s["primary_keys"], s["foreign_keys"]
        lines += [
            "",
            f"Primary keys: {pk['correct']}/{pk['total']}. Foreign keys: {fk['correct']}/{fk['true']} found, "
            f"{fk['found'] - fk['correct']} spurious "
            f"(precision {fk['precision']:.0%}, recall {fk['recall']:.0%}).",
        ]
        lines += ["", "## Defects caught vs injected", ""]
        lines += ["| rule set | recall | flagged rows | row precision |", "|---|---|---|---|"]
        for k, v in metrics["dq"].items():
            lines.append(f"| {k} | {v['recall']:.1%} | {v['flagged_rows']:,} | {v['row_precision']:.1%} |")
        lines += ["", "| defect | injected | agent caught | recall |", "|---|---|---|---|"]
        for k, v in metrics["dq"]["agent"]["by_defect"].items():
            lines.append(f"| {k} | {v['injected']:,} | {v['caught']:,} | {v['recall']:.1%} |")
        lines += ["", "| rule | rows flagged with no injected defect |", "|---|---|"]
        lines += [f"| {k} | {v:,} |" for k, v in metrics["false_alarms_by_rule"].items()]
    if "dbt" in metrics:
        d = metrics["dbt"]
        lines += [
            "",
            "## dbt build",
            "",
            f"Models: {d['models']}. Tests: {d['tests']}. Elapsed {d['seconds']} s.",
            "",
            f"Warned tests (failing rows): {d['warned_tests']}",
            "",
            "| table | rejected by dbt SQL | blocked by pandas | both | only SQL | only pandas |",
            "|---|---|---|---|---|---|",
        ]
        for t, v in metrics.get("sql_vs_pandas", {}).items():
            lines.append(
                f"| {t} | {v['sql']:,} | {v['pandas']:,} | {v['both']:,} "
                f"| {v['only_sql']} | {v['only_pandas']} |"
            )
        lines += [
            "",
            "Mart row counts: " + ", ".join(f"{k} {v:,}" for k, v in metrics.get("marts", {}).items()),
        ]
    path.write_text("\n".join(lines) + "\n")


def cmd_run(args: argparse.Namespace) -> int:
    generate = ollama_client(args.llm) if args.llm else None
    cfg = RunConfig(
        raw=args.raw,
        out=args.out,
        as_of=date.fromisoformat(args.batch_date) if args.batch_date else date.today(),
        max_quarantine_rate=args.max_quarantine_rate,
        force=args.force,
        generate=generate,
        run_dbt=not args.no_dbt,
        contract=args.contract,
        parent_policy=args.parent_policy,
        detect_drift=not args.no_drift,
    )
    ctx = run(cfg)
    state = final_state(ctx)
    metrics: dict[str, Any] = {
        "final_state": state,
        "run_id": ctx.run_id,
        "as_of": cfg.as_of.isoformat(),
        "fingerprint": ctx.fingerprint,
        "contract_version": ctx.contract_version,
        "state_log": ctx.log,
        "drift": [d.to_dict() for d in ctx.drift],
        "integrity": ctx.integrity,
    }
    if ctx.catalog is not None:
        metrics["format_warnings"] = {
            f"{t}.{c.name}": "; ".join(c.warnings)
            for t, s in ctx.catalog.tables.items()
            for c in s.columns
            if c.warnings
        }
    if ctx.summary is not None:
        metrics["quarantine"] = ctx.summary.to_dict(orient="records")
        metrics["rules"] = len(ctx.rules)
    if ctx.descriptions is not None:
        metrics["descriptions"] = {
            "model_leads": ctx.descriptions.model_leads,
            "model_rejected": ctx.descriptions.model_rejected,
        }
    if ctx.dbt is not None:
        metrics["dbt"] = {
            "ok": ctx.dbt.ok,
            "models": dict(ctx.dbt.models),
            "tests": dict(ctx.dbt.tests),
            "warned_tests": ctx.dbt.warned_tests,
            "failed": ctx.dbt.failed,
            "seconds": ctx.dbt.seconds,
        }
        if ctx.dbt.ok:
            metrics["sql_vs_pandas"] = sql_vs_pandas(ctx)
            metrics["marts"] = mart_counts(ctx)
    if (cfg.out / "dbt").exists():
        size = generated_size(cfg.out)
        size["rules"] = len(ctx.rules)
        metrics["generated"] = size
    metrics["seconds_raw_to_built"] = round(sum(e["seconds"] for e in ctx.log), 1)
    if args.truth and ctx.flags is not None:
        metrics.update(score(ctx, args.truth))

    args.report.mkdir(parents=True, exist_ok=True)
    (args.report / "metrics.json").write_text(json.dumps(metrics, indent=2, default=str))
    (ctx.run_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, default=str))
    write_report(metrics, args.report / "report.md")
    if ctx.summary is not None:
        print(ctx.summary.to_string(index=False))
    print((args.report / "report.md").read_text())
    return 0 if state == "DONE" else 1


def cmd_contract(args: argparse.Namespace) -> int:
    if args.action == "freeze":
        v = contracts.freeze(args.source, args.store, args.reason)
        print(f"{v.version} written to {v.path} (parent {v.parent})")
    elif args.action == "history":
        cur = contracts.current_version(args.store)
        for v in contracts.history(args.store):
            mark = "*" if v.version == cur else " "
            print(f"{mark} {v.version}  parent={v.parent}  {v.created_at}  {v.reason}")
    elif args.action == "rollback":
        v = contracts.rollback(args.store)
        print(f"CURRENT is now {v.version}")
    elif args.action == "verify":
        bad = contracts.verify(args.store)
        print("all versions match their recorded hashes" if not bad else f"modified: {', '.join(bad)}")
        return 1 if bad else 0
    return 0


def _add_contract(sub: Any) -> None:
    c = sub.add_parser("contract", help="freeze, list, verify or roll back versioned contracts")
    c.add_argument("action", choices=["freeze", "history", "rollback", "verify"])
    c.add_argument("--store", type=Path, default=Path("contracts"))
    c.add_argument(
        "--source", type=Path, default=Path("generated"), help="folder with reviewed catalog/rules"
    )
    c.add_argument("--reason", default="reviewed contract")
    c.set_defaults(func=cmd_contract)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="pipeline-builder", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="discover, validate, build and dbt build one raw folder")
    r.set_defaults(func=cmd_run)
    r.add_argument("--raw", type=Path, required=True)
    r.add_argument("--out", type=Path, default=Path("generated"))
    r.add_argument("--report", type=Path, default=Path("outputs"))
    r.add_argument("--truth", type=Path, default=None, help="answer key folder; enables scoring")
    r.add_argument(
        "--batch-date",
        "--as-of",
        dest="batch_date",
        default=None,
        help="the batch's effective date; upper bound of date windows (default: today)",
    )
    r.add_argument("--parent-policy", choices=PARENT_POLICIES, default="keep_flagged")
    r.add_argument("--no-drift", action="store_true", help="skip drift detection against the contract")
    r.add_argument("--max-quarantine-rate", type=float, default=0.05)
    r.add_argument("--force", action="store_true", help="build even if a table exceeds the quarantine limit")
    r.add_argument("--llm", default=None, help="optional Ollama model for column description leads")
    r.add_argument("--no-dbt", action="store_true")
    r.add_argument(
        "--contract",
        type=Path,
        default=None,
        help="contract store or folder with a reviewed catalog.yml and rules.yml to enforce",
    )
    _add_contract(sub)
    agent_cli.add_commands(sub)
    args = ap.parse_args(argv)
    pd.set_option("display.width", 140)
    sys.exit(args.func(args))
