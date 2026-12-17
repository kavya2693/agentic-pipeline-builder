"""Versioned data contracts.

A contract store is a folder of immutable versions (v0001, v0002, ...) and a CURRENT file
naming the one in force. A version is never edited: an approved change writes a new version
whose parent is the old one, and rollback moves CURRENT back. A plain folder holding
catalog.yml and rules.yml is still accepted as an unversioned contract.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pipeline_builder.discovery import Catalog
from pipeline_builder.validation import Rule, read_rules, write_rules

CURRENT = "CURRENT"
META = "contract.json"


@dataclass
class ContractVersion:
    version: str
    path: Path
    parent: str | None
    created_at: str
    reason: str
    content_sha256: str
    source_run_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        d = asdict(self)
        d["path"] = str(self.path)
        return d


def content_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in ("catalog.yml", "rules.yml"):
        h.update((folder / name).read_bytes())
    return h.hexdigest()


def is_store(path: Path) -> bool:
    return (path / CURRENT).exists()


def resolve(path: Path) -> Path:
    """The folder holding the catalog and rules to enforce: CURRENT for a store, else path itself."""
    if is_store(path):
        return path / (path / CURRENT).read_text().strip()
    if (path / "catalog.yml").exists() and (path / "rules.yml").exists():
        return path
    raise FileNotFoundError(f"{path} is neither a contract store nor a folder with catalog.yml and rules.yml")


def current_version(path: Path) -> str:
    """Version id in force, or the content hash prefix for an unversioned folder."""
    if is_store(path):
        return (path / CURRENT).read_text().strip()
    return "unversioned-" + content_hash(resolve(path))[:12]


def history(store: Path) -> list[ContractVersion]:
    out = []
    for d in sorted(store.glob("v[0-9][0-9][0-9][0-9]")):
        meta = json.loads((d / META).read_text())
        out.append(ContractVersion(**{**meta, "path": d}))
    return out


def _set_current(store: Path, version: str) -> None:
    tmp = store / (CURRENT + ".tmp")
    tmp.write_text(version + "\n")
    os.replace(tmp, store / CURRENT)


def _next_id(store: Path) -> str:
    existing = [int(d.name[1:]) for d in store.glob("v[0-9][0-9][0-9][0-9]")]
    return f"v{max(existing, default=0) + 1:04d}"


def write_version(
    store: Path,
    catalog: Catalog,
    rules: list[Rule],
    reason: str,
    source_run_id: str | None = None,
) -> ContractVersion:
    store.mkdir(parents=True, exist_ok=True)
    parent = current_version(store) if is_store(store) else None
    vid = _next_id(store)
    folder = store / vid
    folder.mkdir()
    catalog.write(folder / "catalog.yml")
    write_rules(rules, folder / "rules.yml")
    meta = ContractVersion(
        vid,
        folder,
        parent,
        datetime.now(UTC).isoformat(timespec="seconds"),
        reason,
        content_hash(folder),
        source_run_id,
    )
    (folder / META).write_text(json.dumps({k: v for k, v in meta.to_dict().items() if k != "path"}, indent=2))
    _set_current(store, vid)
    return meta


def freeze(source: Path, store: Path, reason: str, source_run_id: str | None = None) -> ContractVersion:
    """Copy a reviewed catalog.yml and rules.yml into the store as a new version."""
    folder = resolve(source)
    catalog = Catalog.from_dict(yaml.safe_load((folder / "catalog.yml").read_text()))
    return write_version(store, catalog, read_rules(folder / "rules.yml"), reason, source_run_id)


def rollback(store: Path) -> ContractVersion:
    versions = {v.version: v for v in history(store)}
    cur = versions[current_version(store)]
    if cur.parent is None:
        raise ValueError(f"{cur.version} has no earlier version to roll back to")
    _set_current(store, cur.parent)
    return versions[cur.parent]


def verify(store: Path) -> list[str]:
    """Versions whose files no longer match the hash recorded when they were written."""
    return [v.version for v in history(store) if content_hash(v.path) != v.content_sha256]


def load(path: Path) -> tuple[Catalog, list[Rule]]:
    folder = resolve(path)
    catalog = Catalog.from_dict(yaml.safe_load((folder / "catalog.yml").read_text()))
    return catalog, read_rules(folder / "rules.yml")
