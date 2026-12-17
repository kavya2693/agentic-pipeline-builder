"""Tools for the pipeline repair agent.

Repairs are structured operations on generated model files, never free text: replace one
ref, replace one source table, rename one column reference, or restore the model the
builder generates from the contract. A proposed patch is checked statically, then applied to
a copy of the dbt project and warehouse in a scratch workspace and compiled and tested
there. The real project, warehouse, contract and source data are never written by a tool;
applying a validated patch is a separate, human-approved step.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pipeline_builder.agents.context import InvestigationContext
from pipeline_builder.agents.redact import EMAIL_RE, KEY_RE, clean, looks_like_instruction
from pipeline_builder.agents.tools import Tool, ident, obj, text

_KEYWORDS = (
    "select from where and or not as on join left right inner outer full cross group by order "
    "having union all distinct case when then else end is null in like between cast try_cast "
    "with limit ref source config if endif for endfor set true false"
)
SQL_WORDS = frozenset(_KEYWORDS.split())
OPERATIONS = ("replace_ref", "replace_source_table", "rename_column_reference", "restore_generated_model")
REF_RE = re.compile(r"ref\(\s*'([A-Za-z0-9_]+)'\s*\)")
SOURCE_RE = re.compile(r"source\(\s*'raw'\s*,\s*'([A-Za-z0-9_]+)'\s*\)")
MAX_MODEL_CHARS = 3_000


@dataclass
class Patch:
    patch_id: str
    model: str
    operation: str
    old: str | None
    new: str | None
    base_sha256: str
    new_text: str
    diff: str
    checks: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("new_text")
        return d


@dataclass
class RepairState:
    patches: dict[str, Patch] = field(default_factory=dict)
    validated: set[str] = field(default_factory=set)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_attempts: int = 2


def _models(ctx: InvestigationContext) -> dict[str, Path]:
    assert ctx.dbt_dir is not None
    return {p.stem: p for p in (ctx.dbt_dir / "models").rglob("*.sql")}


def _model_path(ctx: InvestigationContext, model: str) -> Path:
    models = _models(ctx)
    if model not in models:
        raise ValueError(f"unknown model {model!r}")
    return models[model]


def _sha(text_: str) -> str:
    return hashlib.sha256(text_.encode()).hexdigest()


def _regenerated(ctx: InvestigationContext, model: str) -> str | None:
    """What the builder writes for this model from the run's catalog and rules."""
    from pipeline_builder import builder
    from pipeline_builder.describe import describe

    tmp = Path(ctx.workspace or ".") / "_regenerated"
    if not tmp.exists():
        desc = describe(ctx.catalog, ctx.rules)
        builder.write_dbt_project(tmp, ctx.catalog, ctx.rules, desc, Path("warehouse.duckdb"))
    found = list(tmp.rglob(f"{model}.sql"))
    return found[0].read_text() if found else None


def _sanitised_sql(sql: str) -> str:
    """Model files are editable by anyone with repo access: screen every line, code and comments alike."""
    lines = []
    for line in sql.splitlines():
        if looks_like_instruction(line):
            line = "-- <removed: instruction-like text>"
        else:
            line = EMAIL_RE.sub("<email>", KEY_RE.sub("<secret>", line))
        lines.append(line)
    out = "\n".join(lines)
    return out if len(out) <= MAX_MODEL_CHARS else out[:MAX_MODEL_CHARS] + "\n-- truncated"


def inspect_dbt_failure(ctx: InvestigationContext) -> dict[str, Any]:
    if ctx.dbt is None:
        return {"error": "no dbt result in this run"}
    failures = []
    for f in ctx.dbt.failed[:6]:
        node, _, message = f.partition(": ")
        if not node.startswith(("model.", "test.", "seed.", "snapshot.")):
            continue
        kind = "other"
        if re.search(r"depends on a node named|not found.*ref|Model .* was not found", message, re.I):
            kind = "missing_ref"
        elif re.search(r"source .* was not found|depends on a source", message, re.I):
            kind = "missing_source"
        elif re.search(r"Binder Error|column .* not found|Referenced column", message, re.I):
            kind = "missing_column"
        elif re.search(r"Parser Error|syntax error", message, re.I):
            kind = "syntax"
        failures.append({"node": clean(node, 160), "kind": kind, "message": clean(message, 300)})
    if not failures and ctx.dbt.error:
        # Parse and compile errors stop dbt before any node runs; the model is named in the message.
        m = re.search(r"Model '(model\.[A-Za-z0-9_.]+)'", ctx.dbt.error)
        kind = "missing_ref" if "depends on a node named" in ctx.dbt.error else "compile_error"
        if m:
            failures.append({"node": m.group(1), "kind": kind, "message": clean(ctx.dbt.error, 300)})
    return {"ok": ctx.dbt.ok, "dbt_error": clean(ctx.dbt.error, 300), "failures": failures}


def inspect_generated_model(ctx: InvestigationContext, model: str) -> dict[str, Any]:
    current = _model_path(ctx, model).read_text()
    regenerated = _regenerated(ctx, model)
    diff = ""
    if regenerated is not None and regenerated != current:
        diff = "".join(
            difflib.unified_diff(
                regenerated.splitlines(True), current.splitlines(True), "generated", "on_disk", n=1
            )
        )[:1500]
    return {
        "model": model,
        "sql": _sanitised_sql(current),
        "matches_generator_output": regenerated == current,
        "diff_from_generator_output": _sanitised_sql(diff) if diff else "",
    }


def inspect_schema_contract(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    if table not in ctx.catalog.tables:
        return {"error": f"unknown table {table!r}"}
    s = ctx.catalog.tables[table]
    return {
        "table": table,
        "columns": {c.name: c.logical_type for c in s.columns},
        "primary_key": s.primary_key,
        "references": [f"{f.column} -> {f.ref_table}.{f.ref_column}" for f in ctx.catalog.parents_of(table)],
    }


def _graph(ctx: InvestigationContext) -> dict[str, dict[str, list[str]]]:
    graph = {}
    for name, path in _models(ctx).items():
        sql = path.read_text()
        graph[name] = {
            "refs": sorted(set(REF_RE.findall(sql))),
            "sources": sorted(set(SOURCE_RE.findall(sql))),
        }
    return graph


def inspect_dependency_graph(ctx: InvestigationContext) -> dict[str, Any]:
    graph = _graph(ctx)
    missing = {m: [r for r in g["refs"] if r not in graph] for m, g in graph.items()}
    return {
        "models": graph,
        "unresolved_refs": {m: r for m, r in missing.items() if r},
        "source_tables": sorted(ctx.catalog.tables),
    }


def identify_affected_models(ctx: InvestigationContext, model: str) -> dict[str, Any]:
    graph = _graph(ctx)
    if model not in graph:
        return {"error": f"unknown model {model!r}"}
    affected: set[str] = set()
    frontier = {model}
    while frontier:
        nxt = {m for m, g in graph.items() if set(g["refs"]) & frontier} - affected
        affected |= nxt
        frontier = nxt
    return {"model": model, "downstream": sorted(affected)}


def propose_structured_patch(
    ctx: InvestigationContext,
    state: RepairState,
    model: str,
    operation: str,
    old: str | None,
    new: str | None,
) -> dict[str, Any]:
    path = _model_path(ctx, model)
    current = path.read_text()
    graph = _graph(ctx)
    if operation == "restore_generated_model":
        new_text = _regenerated(ctx, model)
        if new_text is None:
            return {"error": f"the builder does not generate a model named {model!r}"}
        if new_text == current:
            return {"error": "model already matches the generator output"}
    else:
        if not old or not new:
            return {"error": f"{operation} needs old and new"}
        if operation == "replace_ref":
            if new not in graph or new == model:
                return {"error": f"{new!r} is not another model in the project"}
            pattern = rf"ref\(\s*'{re.escape(old)}'\s*\)"
            replacement = f"ref('{new}')"
        elif operation == "replace_source_table":
            if new not in ctx.catalog.tables:
                return {"error": f"{new!r} is not a source table in the contract"}
            pattern = rf"source\(\s*'raw'\s*,\s*'{re.escape(old)}'\s*\)"
            replacement = f"source('raw', '{new}')"
        else:
            known = {c.name for s in ctx.catalog.tables.values() for c in s.columns}
            known |= {f"{c}__text" for c in known}
            if new not in known:
                return {"error": f"{new!r} is not a column in the contract"}
            if old.lower() in SQL_WORDS:
                return {"error": f"{old!r} is a SQL or Jinja keyword, not a column reference"}
            pattern = rf"\b{re.escape(old)}\b"
            replacement = new
        new_text, n = re.subn(pattern, replacement, current)
        if n == 0:
            return {"error": f"{old!r} does not occur in {model} for {operation}"}
    patch_id = f"p{len(state.patches) + 1}"
    diff = "".join(
        difflib.unified_diff(current.splitlines(True), new_text.splitlines(True), model, model, n=1)
    )
    patch = Patch(patch_id, model, operation, old, new, _sha(current), new_text, diff)
    state.patches[patch_id] = patch
    return {"patch_id": patch_id, "diff": _sanitised_sql(diff), "applied": False}


def validate_candidate_patch(ctx: InvestigationContext, state: RepairState, patch_id: str) -> dict[str, Any]:
    patch = state.patches.get(patch_id)
    if patch is None:
        return {"error": f"unknown patch {patch_id!r}"}
    graph = _graph(ctx)
    refs = set(REF_RE.findall(patch.new_text))
    sources = set(SOURCE_RE.findall(patch.new_text))
    checks = {
        "refs_resolve": sorted(refs - set(graph)) == [],
        "unresolved_refs": sorted(refs - set(graph)),
        "sources_in_contract": sorted(sources - set(ctx.catalog.tables)) == [],
        "self_reference": patch.model in refs,
        "file_unchanged_since_proposal": _sha(_model_path(ctx, patch.model).read_text()) == patch.base_sha256,
    }
    checks["ok"] = checks["refs_resolve"] and checks["sources_in_contract"] and not checks["self_reference"]
    patch.checks = checks
    return {"patch_id": patch_id, **checks}


def _workspace(ctx: InvestigationContext, patch: Patch) -> Path:
    assert ctx.dbt_dir is not None and ctx.workspace is not None
    ws = ctx.workspace / patch.patch_id
    if ws.exists():
        shutil.rmtree(ws)
    shutil.copytree(
        ctx.dbt_dir, ws / "dbt", ignore=shutil.ignore_patterns("target", "logs", "build_info.json")
    )
    rel = _model_path(ctx, patch.model).relative_to(ctx.dbt_dir)
    (ws / "dbt" / rel).write_text(patch.new_text)
    if ctx.warehouse is not None and ctx.warehouse.exists():
        shutil.copy2(ctx.warehouse, ws / "warehouse.duckdb")
        # Recent writes may still sit in DuckDB's write-ahead log next to the file.
        wal = ctx.warehouse.with_name(ctx.warehouse.name + ".wal")
        if wal.exists():
            shutil.copy2(wal, ws / "warehouse.duckdb.wal")
    return ws


def _attempt(state: RepairState, patch_id: str) -> str | None:
    if patch_id not in state.validated and len(state.validated) >= state.max_attempts:
        return f"repair attempt limit ({state.max_attempts}) reached; no further patches can be tested"
    state.validated.add(patch_id)
    return None


def _dbt(ctx: InvestigationContext, patch: Patch, command: str, select: str) -> dict[str, Any]:
    from pipeline_builder.dbt_run import run_dbt

    ws = _workspace(ctx, patch)
    res = run_dbt(ws / "dbt", ws / "warehouse.duckdb", ctx.batch_date_obj, command, select=select)
    return {
        "ok": res.ok,
        "models": dict(res.models),
        "tests": dict(res.tests),
        "failed": [clean(f, 300) for f in res.failed[:5]],
        "error": clean(res.error, 300),
    }


def compile_candidate_model(ctx: InvestigationContext, state: RepairState, patch_id: str) -> dict[str, Any]:
    patch = state.patches.get(patch_id)
    if patch is None:
        return {"error": f"unknown patch {patch_id!r}"}
    if limit := _attempt(state, patch_id):
        return {"error": limit}
    out = _dbt(ctx, patch, "compile", patch.model)
    state.results.setdefault(patch_id, {})["compile"] = out
    return {"patch_id": patch_id, "compiled": out["ok"], **out}


def run_isolated_tests(ctx: InvestigationContext, state: RepairState, patch_id: str) -> dict[str, Any]:
    patch = state.patches.get(patch_id)
    if patch is None:
        return {"error": f"unknown patch {patch_id!r}"}
    if limit := _attempt(state, patch_id):
        return {"error": limit}
    out = _dbt(ctx, patch, "build", f"+{patch.model}+")
    state.results.setdefault(patch_id, {})["build"] = out
    return {"patch_id": patch_id, "workspace": "isolated copy", **out}


def compare_before_and_after_results(
    ctx: InvestigationContext, state: RepairState, patch_id: str
) -> dict[str, Any]:
    if patch_id not in state.results or "build" not in state.results[patch_id]:
        return {"error": "run_isolated_tests has not been run for this patch"}
    before = inspect_dbt_failure(ctx)
    after = state.results[patch_id]["build"]
    return {
        "patch_id": patch_id,
        "before": {"ok": before.get("ok"), "failures": len(before.get("failures", []))},
        "after": {
            "ok": after["ok"],
            "failures": len(after["failed"]),
            "models": after["models"],
            "tests": after["tests"],
        },
        "resolved": bool(after["ok"]) and not before.get("ok", True),
    }


def build_repair_tools(state: RepairState) -> list[Tool]:
    def bind(fn: Any) -> Any:
        return lambda ctx, **kw: fn(ctx, state, **kw)

    model = ident("model name, e.g. stg_orders")
    pid = text("patch id from propose_structured_patch", 8)
    return [
        Tool(
            "inspect_dbt_failure",
            "Failed dbt nodes with a classified error kind and redacted message.",
            obj({}),
            inspect_dbt_failure,
        ),
        Tool(
            "inspect_generated_model",
            "A model's SQL and whether it still matches what the builder generates, with the difference.",
            obj({"model": model}),
            inspect_generated_model,
        ),
        Tool(
            "inspect_schema_contract",
            "Contracted columns, key and references of a source table.",
            obj({"table": ident("table name")}),
            inspect_schema_contract,
        ),
        Tool(
            "inspect_dependency_graph",
            "Each model's refs and sources, and refs that point at no model.",
            obj({}),
            inspect_dependency_graph,
        ),
        Tool(
            "identify_affected_models",
            "Models downstream of a model.",
            obj({"model": model}),
            identify_affected_models,
        ),
        Tool(
            "propose_structured_patch",
            "Stage one allowed operation on one generated model. Nothing is applied. "
            "restore_generated_model ignores old and new.",
            obj(
                {
                    "model": model,
                    "operation": {"type": "string", "enum": list(OPERATIONS)},
                    "old": ident("identifier to replace, or null", nullable=True),
                    "new": ident("replacement identifier, or null", nullable=True),
                }
            ),
            bind(propose_structured_patch),
        ),
        Tool(
            "validate_candidate_patch",
            "Static checks on a staged patch: refs resolve, sources exist, file unchanged since proposal.",
            obj({"patch_id": pid}),
            bind(validate_candidate_patch),
        ),
        Tool(
            "compile_candidate_model",
            "Compile the patched model in an isolated copy of the project. Counts as a repair attempt.",
            obj({"patch_id": pid}),
            bind(compile_candidate_model),
        ),
        Tool(
            "run_isolated_tests",
            "dbt build of the patched model, its parents and children on a warehouse copy. One attempt.",
            obj({"patch_id": pid}),
            bind(run_isolated_tests),
        ),
        Tool(
            "compare_before_and_after_results",
            "The original failure next to the isolated build result for a patch.",
            obj({"patch_id": pid}),
            bind(compare_before_and_after_results),
        ),
    ]


def patch_record(patch: Patch, state: RepairState) -> dict[str, Any]:
    return {
        **patch.public(),
        "results": state.results.get(patch.patch_id, {}),
        "new_text_sha256": _sha(patch.new_text),
    }


def save_patch(patch: Patch, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{patch.patch_id}.json"
    path.write_text(json.dumps({**patch.public(), "new_text": patch.new_text}, indent=2))
    return path
