"""Human approval for material changes, persisted in SQLite.

An investigation that recommends a contract change or a model patch stops at a pending
request. Nothing changes until a reviewer approves it and someone applies it, and applying
re-checks everything: the request has not expired, the contract is still the version the
recommendation was made against, the batch is the same bytes, the model file has not been
edited since, and the change still passes its deterministic verification. Applied contract
changes become a new contract version, so rollback is a pointer move; applied patches keep
the original file text for rollback.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pipeline_builder import contracts
from pipeline_builder.agents import changes
from pipeline_builder.discovery import batch_fingerprint, load_batch

PENDING, APPROVED, REJECTED, APPLIED, ROLLED_BACK, STALE, REVALIDATION_FAILED = (
    "pending",
    "approved",
    "rejected",
    "applied",
    "rolled_back",
    "stale",
    "revalidation_failed",
)
DEFAULT_TTL_HOURS = 72

SCHEMA = """
create table if not exists approvals (
    approval_id text primary key,
    incident_id text not null,
    run_id text not null,
    kind text not null,
    status text not null,
    contract_path text,
    contract_version text,
    batch_fingerprint text,
    raw_path text,
    change_json text not null,
    original_json text not null,
    proposed_json text not null,
    evidence_json text not null,
    validation_json text not null,
    impact_json text not null,
    patch_json text,
    created_at text not null,
    expires_at text not null,
    reviewer text,
    reviewed_at text,
    note text,
    applied_at text,
    applied_version text,
    history_json text not null
)
"""


class ApprovalError(RuntimeError):
    pass


@dataclass
class Approval:
    approval_id: str
    incident_id: str
    run_id: str
    kind: str
    status: str
    contract_path: str | None
    contract_version: str | None
    batch_fingerprint: str | None
    raw_path: str | None
    change: dict[str, Any]
    original: dict[str, Any]
    proposed: dict[str, Any]
    evidence: list[dict[str, Any]]
    validation: dict[str, Any]
    impact: dict[str, Any]
    patch: dict[str, Any] | None
    created_at: str
    expires_at: str
    reviewer: str | None = None
    reviewed_at: str | None = None
    note: str | None = None
    applied_at: str | None = None
    applied_version: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> datetime:
    return datetime.now(UTC)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


MODEL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,120}")


def _model_file(dbt_dir: Path, model: str) -> Path | None:
    """The model's file inside the project's models folder; never a link or a path outside it."""
    if not MODEL_NAME.fullmatch(model):
        raise ApprovalError(f"{model!r} is not a model name")
    root = (dbt_dir / "models").resolve()
    for path in root.rglob(f"{model}.sql"):
        if not path.is_symlink() and path.resolve().is_relative_to(root):
            return path
    return None


JSON_FIELDS = ("change", "original", "proposed", "evidence", "validation", "impact", "patch", "history")


class ApprovalStore:
    def __init__(self, path: Path, now: Any = _now) -> None:
        self.path = path
        self.now = now
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con, con:
            con.execute(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con

    def _row(self, row: sqlite3.Row) -> Approval:
        d = dict(row)
        for f in JSON_FIELDS:
            raw = d.pop(f"{f}_json")
            d[f] = json.loads(raw) if raw else None
        return Approval(**d)

    def get(self, approval_id: str) -> Approval:
        with closing(self._connect()) as con:
            row = con.execute("select * from approvals where approval_id = ?", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalError(f"no approval {approval_id!r}")
        return self._row(row)

    def requests(self, status: str | None = None) -> list[Approval]:
        q = "select * from approvals"
        args: tuple[str, ...] = ()
        if status:
            q, args = q + " where status = ?", (status,)
        with closing(self._connect()) as con:
            return [self._row(r) for r in con.execute(q + " order by created_at", args)]

    def _save(self, a: Approval) -> None:
        d = a.to_dict()
        cols = {k: v for k, v in d.items() if k not in JSON_FIELDS}
        cols.update(
            {f"{f}_json": json.dumps(d[f], default=str) if d[f] is not None else None for f in JSON_FIELDS}
        )
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        with closing(self._connect()) as con, con:
            con.execute(f"insert or replace into approvals ({names}) values ({marks})", tuple(cols.values()))

    def _transition(self, a: Approval, status: str, who: str | None, note: str = "") -> Approval:
        a.history.append(
            {
                "at": self.now().isoformat(timespec="seconds"),
                "from": a.status,
                "to": status,
                "by": who,
                "note": note,
            }
        )
        a.status = status
        self._save(a)
        return a

    def create(
        self,
        incident_id: str,
        run_id: str,
        change: dict[str, Any],
        original: dict[str, Any],
        proposed: dict[str, Any],
        evidence: list[dict[str, Any]],
        validation: dict[str, Any],
        impact: dict[str, Any],
        contract_path: Path | None = None,
        contract_version: str | None = None,
        fingerprint: str | None = None,
        raw_path: Path | None = None,
        patch: dict[str, Any] | None = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
    ) -> Approval:
        kind = "patch" if change["action"] in changes.PATCH_ACTIONS else "contract"
        if kind == "contract" and change["action"] not in changes.CONTRACT_ACTIONS:
            raise ApprovalError(f"{change['action']} is not an approvable change")
        key = _sha(patch["new_text"]) if patch else None
        for a in self.requests(PENDING):
            if a.incident_id != incident_id or a.change != change:
                continue
            if self._expired(a):
                self._transition(a, STALE, "investigation", "expired; superseded by a new request")
            elif (_sha(a.patch["new_text"]) if a.patch else None) == key:
                return a
        now = self.now()
        a = Approval(
            approval_id="apr-" + uuid.uuid4().hex[:10],
            incident_id=incident_id,
            run_id=run_id,
            kind=kind,
            status=PENDING,
            contract_path=str(contract_path) if contract_path else None,
            contract_version=contract_version,
            batch_fingerprint=fingerprint,
            raw_path=str(raw_path) if raw_path else None,
            change=change,
            original=original,
            proposed=proposed,
            evidence=evidence,
            validation=validation,
            impact=impact,
            patch=patch,
            created_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(hours=ttl_hours)).isoformat(timespec="seconds"),
        )
        a.history.append({"at": a.created_at, "from": None, "to": PENDING, "by": "investigation", "note": ""})
        self._save(a)
        return a

    def _decide(self, approval_id: str, status: str, reviewer: str, note: str) -> Approval:
        if not reviewer.strip():
            raise ApprovalError("a reviewer name is required")
        a = self.get(approval_id)
        if a.status != PENDING:
            raise ApprovalError(f"{approval_id} is {a.status}, not pending")
        if self._expired(a):
            self._transition(a, STALE, reviewer, "expired before review")
            raise ApprovalError(f"{approval_id} expired before review and is now stale")
        a.reviewer, a.reviewed_at, a.note = reviewer, self.now().isoformat(timespec="seconds"), note
        return self._transition(a, status, reviewer, note)

    def approve(self, approval_id: str, reviewer: str, note: str = "") -> Approval:
        return self._decide(approval_id, APPROVED, reviewer, note)

    def reject(self, approval_id: str, reviewer: str, note: str = "") -> Approval:
        return self._decide(approval_id, REJECTED, reviewer, note)

    def _expired(self, a: Approval) -> bool:
        return self.now() > datetime.fromisoformat(a.expires_at)

    def _claim(self, a: Approval, busy: str) -> None:
        """Move the row to a working status only if nobody else has; two appliers cannot both pass."""
        with closing(self._connect()) as con, con:
            cur = con.execute(
                "update approvals set status = ? where approval_id = ? and status = ?",
                (busy, a.approval_id, a.status),
            )
        if cur.rowcount != 1:
            raise ApprovalError(f"{a.approval_id} is being changed by another process")

    def _release(self, a: Approval) -> None:
        with closing(self._connect()) as con, con:
            con.execute("update approvals set status = ? where approval_id = ?", (a.status, a.approval_id))

    def apply(self, approval_id: str, actor: str, dbt_dir: Path | None = None) -> Approval:
        a = self.get(approval_id)
        if a.status != APPROVED:
            raise ApprovalError(f"{approval_id} is {a.status}; only approved requests can be applied")
        if self._expired(a):
            return self._transition(a, STALE, actor, "expired")
        self._claim(a, "applying")
        try:
            if a.kind == "patch":
                return self._apply_patch(a, actor, dbt_dir)
            return self._apply_contract(a, actor)
        except BaseException:
            self._release(a)
            raise

    def _apply_contract(self, a: Approval, actor: str) -> Approval:
        store = Path(a.contract_path or "")
        if not contracts.is_store(store):
            return self._transition(a, STALE, actor, "contract is not a versioned store")
        current = contracts.current_version(store)
        if current != a.contract_version:
            return self._transition(a, STALE, actor, f"contract moved from {a.contract_version} to {current}")
        catalog, rules = contracts.load(store)
        frames = {}
        if a.raw_path:
            loaded = load_batch(Path(a.raw_path))
            if batch_fingerprint({t: f for t, (_, _, f) in loaded.items()}) != a.batch_fingerprint:
                return self._transition(a, STALE, actor, "batch files changed since the proposal")
            by_file = {f.file: df for _, (_, df, f) in loaded.items()}
            frames = {t: by_file[s.file] for t, s in catalog.tables.items() if s.file in by_file}
        check = changes.verify(a.change, catalog, rules, frames)
        if not check.ok:
            a.validation = {**a.validation, "revalidation": asdict(check)}
            return self._transition(a, REVALIDATION_FAILED, actor, "; ".join(check.reasons))
        new_catalog, new_rules = changes.apply(a.change, catalog, rules)
        version = contracts.write_version(
            store, new_catalog, new_rules, f"approval {a.approval_id}: {a.change['action']}", a.run_id
        )
        a.applied_at, a.applied_version = self.now().isoformat(timespec="seconds"), version.version
        a.validation = {**a.validation, "revalidation": asdict(check)}
        return self._transition(a, APPLIED, actor, f"contract {current} -> {version.version}")

    def _apply_patch(self, a: Approval, actor: str, dbt_dir: Path | None) -> Approval:
        if dbt_dir is None or not a.patch:
            raise ApprovalError("applying a patch needs the dbt project folder")
        if _sha(a.patch["new_text"]) != a.proposed.get("sha256"):
            raise ApprovalError("stored patch text does not match the reviewed proposal")
        target = _model_file(dbt_dir, a.patch["model"])
        if target is None:
            return self._transition(a, STALE, actor, f"model {a.patch['model']} no longer exists")
        current = target.read_text()
        if _sha(current) != a.patch["base_sha256"]:
            return self._transition(a, STALE, actor, "model file changed since the patch was validated")
        a.patch = {**a.patch, "original_text": current}
        target.write_text(a.patch["new_text"])
        a.applied_at = self.now().isoformat(timespec="seconds")
        return self._transition(a, APPLIED, actor, f"patched {target.name}")

    def rollback(self, approval_id: str, actor: str, dbt_dir: Path | None = None) -> Approval:
        a = self.get(approval_id)
        if a.status != APPLIED:
            raise ApprovalError(f"{approval_id} is {a.status}; only applied changes can be rolled back")
        self._claim(a, "rolling_back")
        try:
            return self._rollback(a, actor, dbt_dir)
        except BaseException:
            self._release(a)
            raise

    def _rollback(self, a: Approval, actor: str, dbt_dir: Path | None) -> Approval:
        if a.kind == "contract":
            store = Path(a.contract_path or "")
            current = contracts.current_version(store)
            if current != a.applied_version:
                raise ApprovalError(f"contract has moved on to {current}; roll that back first")
            back = contracts.rollback(store)
            return self._transition(a, ROLLED_BACK, actor, f"contract {current} -> {back.version}")
        if a.patch is None or dbt_dir is None:
            raise ApprovalError("rolling back a patch needs the dbt project folder")
        target = _model_file(dbt_dir, a.patch["model"])
        if target is None:
            raise ApprovalError(f"model {a.patch['model']} no longer exists")
        if _sha(target.read_text()) != _sha(a.patch["new_text"]):
            raise ApprovalError("model file changed after the patch was applied")
        target.write_text(a.patch["original_text"])
        return self._transition(a, ROLLED_BACK, actor, f"restored {target.name}")
