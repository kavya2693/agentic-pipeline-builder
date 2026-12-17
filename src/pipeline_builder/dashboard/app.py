"""Local dashboard over the artifacts a run, an investigation and an evaluation write.

It reads files only; nothing here computes, simulates or fills in a number that is not on
disk. Every page says which file it reads and what to run when that file is missing.

    pipeline-builder dashboard --data . --port 8502
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
import yaml

PAGES = (
    "Overview",
    "Schema Discovery",
    "Data Quality",
    "Agent Investigation",
    "Pipeline Repair",
    "Evaluation",
)


def data_root() -> Path:
    if "--data" in sys.argv:
        return Path(sys.argv[sys.argv.index("--data") + 1])
    return Path(os.environ.get("PIPELINE_BUILDER_DATA", "."))


def read_json(path: Path) -> Any:
    return json.loads(path.read_text()) if path.exists() else None


def missing(path: Path, command: str) -> None:
    st.info(f"No `{path}` yet. Create it with:\n\n```\n{command}\n```")


def latest_run(gen: Path) -> Path | None:
    latest = read_json(gen / "latest_run.json")
    if not latest:
        return None
    folder = gen / "runs" / latest["run_id"]
    return folder if folder.exists() else None


def investigations(gen: Path) -> list[Path]:
    root = gen / "investigations"
    return (
        sorted((p for p in root.iterdir() if (p / "investigations.json").exists()), reverse=True)
        if root.exists()
        else []
    )


def approvals(gen: Path) -> pd.DataFrame:
    db = gen / "approvals.db"
    if not db.exists():
        return pd.DataFrame()
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
        return pd.read_sql(
            "select approval_id, incident_id, kind, status, change_json, contract_version, created_at, "
            "expires_at, reviewer, applied_version, patch_json from approvals order by created_at desc",
            con,
        )


def overview(root: Path, gen: Path) -> None:
    run = latest_run(gen)
    if run is None:
        missing(gen / "latest_run.json", "pipeline-builder run --raw data/raw --batch-date 2026-02-01")
        return
    manifest = read_json(run / "manifest.json") or {}
    c = st.columns(4)
    c[0].metric("Final state", manifest.get("final_state", "?"))
    c[1].metric("Run", manifest.get("run_id", "?")[:22])
    c[2].metric("Contract", manifest.get("contract_version") or "learned")
    c[3].metric("Batch date", manifest.get("batch_date", manifest.get("as_of", "?")))
    st.caption(f"Read from `{run}`")
    states = read_json(run / "run_state.json") or []
    st.subheader("State machine")
    st.dataframe(pd.DataFrame(states), hide_index=True, width="stretch")
    files = manifest.get("files") or {}
    if files:
        st.subheader("Source files (fingerprinted)")
        st.dataframe(pd.DataFrame(files).T[["file", "rows", "bytes", "sha256"]], width="stretch")
    metrics = read_json(root / "outputs" / "metrics.json")
    if metrics and metrics.get("run_id") == manifest.get("run_id"):
        st.subheader("Scored against the answer key")
        keys = ["type_accuracy", "pk_found", "fk_found", "dq_recall", "dq_precision", "seconds_raw_to_built"]
        st.json({k: metrics[k] for k in keys if k in metrics})


def schema_page(gen: Path) -> None:
    run = latest_run(gen)
    if run is None or not (run / "catalog.yml").exists():
        missing(gen / "runs/<run>/catalog.yml", "pipeline-builder run --raw data/raw --batch-date 2026-02-01")
        return
    catalog = yaml.safe_load((run / "catalog.yml").read_text())
    table = st.selectbox("Table", sorted(catalog["tables"]))
    t = catalog["tables"][table]
    st.caption(f"{t['file']} · {t['row_count']:,} rows · primary key {t['primary_key']}")
    cols = pd.DataFrame(t["columns"])[
        ["name", "logical_type", "formats", "null_rate", "distinct_ratio", "warnings"]
    ]
    st.dataframe(cols, hide_index=True, width="stretch")
    fks = [f for f in catalog["foreign_keys"] if table in (f["table"], f["ref_table"])]
    if fks:
        st.subheader("Relationships")
        st.dataframe(pd.DataFrame(fks), hide_index=True, width="stretch")
    drift = read_json(run / "drift.json") or []
    st.subheader("Drift against the contract")
    if drift:
        st.dataframe(pd.DataFrame(drift), hide_index=True, width="stretch")
    else:
        st.write("None recorded for this run (no contract, or no drift).")


def quality_page(gen: Path) -> None:
    run = latest_run(gen)
    if run is None or not (run / "quarantine.json").exists():
        missing(
            gen / "runs/<run>/quarantine.json", "pipeline-builder run --raw data/raw --batch-date 2026-02-01"
        )
        return
    q = pd.DataFrame(read_json(run / "quarantine.json"))
    st.subheader("Quarantine by table")
    st.bar_chart(q.set_index("table")["quarantine_rate"])
    st.dataframe(q, hide_index=True, width="stretch")
    integrity = read_json(run / "integrity.json") or []
    if integrity:
        st.subheader("Referential integrity after quarantine")
        st.dataframe(
            pd.DataFrame(integrity).drop(columns=["impact"], errors="ignore"),
            hide_index=True,
            width="stretch",
        )
    rules = yaml.safe_load((run / "rules.yml").read_text())["rules"] if (run / "rules.yml").exists() else []
    if rules:
        st.subheader(f"Contract rules ({len(rules)})")
        st.dataframe(
            pd.DataFrame(rules)[["id", "expectation", "severity", "evidence"]],
            hide_index=True,
            width="stretch",
        )


def _results(folder: Path) -> list[dict[str, Any]]:
    return read_json(folder / "investigations.json") or []


def investigation_page(gen: Path) -> None:
    runs = investigations(gen)
    if not runs:
        missing(
            gen / "investigations",
            "pipeline-builder investigate --raw <batch> --contract <store> "
            "--batch-date 2026-02-01 --provider none",
        )
        return
    folder = st.selectbox("Investigation run", runs, format_func=lambda p: p.name)
    data = _results(folder)
    rows = [
        {
            "incident": i["incident"]["incident_id"],
            "kind": i["incident"]["kind"],
            "subject": ".".join(x for x in (i["incident"]["table"], i["incident"]["column"]) if x),
            "agent": i["results"][-1]["agent"],
            "investigator": i["results"][-1]["provider"],
            "outcome": i["outcome"],
            "root cause": i["results"][-1]["root_cause"],
            "approval": i["results"][-1]["approval_id"],
        }
        for i in data
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if not data:
        return
    pick = st.selectbox("Incident", [r["incident"] for r in rows])
    inv = next(i for i in data if i["incident"]["incident_id"] == pick)
    for r in inv["results"]:
        st.markdown(f"**{r['agent']} agent · {r['provider']} {r['model']} → {r['outcome']}**")
        # Model-written text is shown as plain text, never rendered as markdown.
        st.text(f"Stop reason: {r['stop_reason']}\nSummary (model's words): {r['summary']}")
        if r["calls"]:
            st.dataframe(pd.DataFrame(r["calls"]), hide_index=True, width="stretch")
        if r["evidence"]:
            st.markdown("Evidence: each item cites a tool call that ran; the finding is the model's claim")
            st.dataframe(pd.DataFrame(r["evidence"]), hide_index=True, width="stretch")
        if r["recommended_change"]:
            st.markdown("Recommended change")
            st.json(r["recommended_change"])
        if r["verification"]:
            st.markdown("Deterministic verification")
            st.json(r["verification"])
    events = folder / "events.jsonl"
    if events.exists():
        with st.expander("Event log"):
            st.dataframe(pd.read_json(events, lines=True), hide_index=True, width="stretch")
    a = approvals(gen)
    if len(a):
        st.subheader("Approval requests")
        st.dataframe(a.drop(columns=["patch_json"]), hide_index=True, width="stretch")
        st.caption(
            "Approve, apply and roll back with `pipeline-builder approvals ...`; this page is read-only."
        )


def repair_page(gen: Path) -> None:
    repairs = [
        (folder, i)
        for folder in investigations(gen)
        for i in _results(folder)
        if i["incident"]["kind"] == "dbt_failure"
    ]
    if not repairs:
        st.info(
            "No dbt failure has been investigated yet. Repairs are proposed when a run's dbt build fails "
            "and the run is investigated; see docs/agents.md."
        )
    for folder, inv in repairs:
        r = inv["results"][-1]
        st.markdown(
            f"**{folder.name} · {inv['incident']['incident_id']} → {r['outcome']}** ({r['root_cause']})"
        )
        st.dataframe(pd.DataFrame(r["calls"]), hide_index=True, width="stretch")
        st.json(r["verification"])
    a = approvals(gen)
    patches = a[a["kind"] == "patch"] if len(a) else a
    if len(patches):
        st.subheader("Patch approvals")
        for _, row in patches.iterrows():
            patch = json.loads(row["patch_json"] or "{}")
            st.markdown(f"`{row['approval_id']}` · {row['status']} · model `{patch.get('model')}`")
            st.code(patch.get("diff", ""), language="diff")


def evaluation_page(root: Path) -> None:
    folder = root / "outputs" / "eval"
    files = sorted(folder.glob("*/results.json")) if folder.exists() else []
    if not files:
        missing(folder, "pipeline-builder eval --arm deterministic && pipeline-builder eval --arm mock")
        return
    loaded = [read_json(f) for f in files]
    st.subheader("Arms (kept separate; see each label)")
    table = pd.DataFrame(
        [
            {"run": f.parent.name, "model": d["meta"].get("model") or "-", **d["summary"]}
            for f, d in zip(files, loaded, strict=True)
        ]
    )
    st.dataframe(table, hide_index=True, width="stretch")
    for f, d in zip(files, loaded, strict=True):
        with st.expander(f"{f.parent.name}: {d['meta']['label']}"):
            st.caption(f"{d['meta']['data']} · generated {d['meta']['generated_at']}")
            st.dataframe(pd.DataFrame(d["cases"]), hide_index=True, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Pipeline builder", layout="wide")
    root = data_root()
    gen = root / "generated"
    st.sidebar.title("Pipeline builder")
    page = st.sidebar.radio("Page", PAGES)
    st.sidebar.warning("All data shown is synthetic, produced by the repository's generator.")
    st.sidebar.caption(f"Reading artifacts under `{root.resolve()}`")
    st.title(page)
    {
        "Overview": lambda: overview(root, gen),
        "Schema Discovery": lambda: schema_page(gen),
        "Data Quality": lambda: quality_page(gen),
        "Agent Investigation": lambda: investigation_page(gen),
        "Pipeline Repair": lambda: repair_page(gen),
        "Evaluation": lambda: evaluation_page(root),
    }[page]()


main()
