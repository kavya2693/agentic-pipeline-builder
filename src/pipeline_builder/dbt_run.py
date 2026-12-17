"""Run `dbt build` on the generated project and read back what passed."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

# Messages that mean the environment, not the project, was at fault. A retry can succeed.
TRANSIENT_MARKERS = (
    "could not set lock",
    "conflicting lock",
    "database is locked",
    "resource temporarily unavailable",
    "connection reset",
    "connection refused",
    "timed out",
    "timeout",
    "too many open files",
)


@dataclass
class DbtResult:
    ok: bool
    models: Counter[str] = field(default_factory=Counter)
    tests: Counter[str] = field(default_factory=Counter)
    warned_tests: dict[str, int] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    seconds: float = 0.0
    error: str = ""

    @property
    def transient(self) -> bool:
        text = " ".join([self.error, *self.failed]).lower()
        return not self.ok and any(m in text for m in TRANSIENT_MARKERS)


def run_dbt(
    project: Path, warehouse: Path, batch_date: date, command: str = "build", select: str | None = None
) -> DbtResult:
    from dbt.cli.main import dbtRunner  # imported late: dbt is slow to import and not needed elsewhere

    # dbt resolves --target-path against the project directory, so every path is made absolute.
    project = project.resolve()
    results = project / "target" / "run_results.json"
    # A results file left by an earlier invocation must never be read as this run's outcome.
    results.unlink(missing_ok=True)
    started = datetime.now(UTC)
    os.environ["WAREHOUSE_PATH"] = str(warehouse.resolve())
    os.environ.setdefault("DO_NOT_TRACK", "1")
    args = [
        command,
        "--project-dir",
        str(project),
        "--profiles-dir",
        str(project),
        "--log-path",
        str(project / "logs"),
        "--target-path",
        str(project / "target"),
        "--vars",
        json.dumps({"batch_date": batch_date.isoformat()}),
        "--quiet",
    ]
    if select:
        args += ["--select", select]
    # dbt renders project Jinja, and env_var() can read the environment: keep credentials out of reach.
    hidden = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith(("OPENAI_", "LLM_"))}
    try:
        res = dbtRunner().invoke(args)
    finally:
        os.environ.update(hidden)
    out = read_results(results, bool(res.success), not_before=started)
    if res.exception is not None:
        out.ok = False
        out.error = f"{type(res.exception).__name__}: {res.exception}"
    return out


def read_results(path: Path, success: bool, not_before: datetime | None = None) -> DbtResult:
    if not path.exists():
        return DbtResult(ok=False, failed=["dbt produced no run_results.json"])
    data = json.loads(path.read_text())
    generated = data.get("metadata", {}).get("generated_at")
    if not_before is not None and generated:
        when = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        # dbt stamps generated_at with second resolution; allow for the truncation.
        if when.timestamp() < not_before.timestamp() - 1:
            return DbtResult(
                ok=False, failed=[f"run_results.json is from an earlier invocation ({generated})"]
            )
    out = DbtResult(ok=success, seconds=round(float(data.get("elapsed_time", 0.0)), 1))
    for r in data["results"]:
        uid: str = r["unique_id"]
        status: str = r["status"]
        if uid.startswith("model."):
            out.models[status] += 1
        elif uid.startswith("test."):
            out.tests[status] += 1
            if status == "warn":
                out.warned_tests[uid.split(".")[2]] = int(r.get("failures") or 0)
        if status in ("error", "fail"):
            out.failed.append(f"{uid}: {r.get('message')}")
    return out
