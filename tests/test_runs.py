"""Run identity, idempotent reruns, stale-artifact protection and contract versions."""

import hashlib
from pathlib import Path

import pytest

from pipeline_builder import contracts
from pipeline_builder.orchestrator import RunConfig, final_state, run, warehouse_run_id

from .conftest import AS_OF


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*.sql")) + sorted(root.rglob("*.yml")):
        # profiles.yml names the output folder's own warehouse path, so it differs by design.
        if "target" in p.parts or "logs" in p.parts or p.name == "profiles.yml":
            continue
        h.update(p.relative_to(root).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


def test_reruns_on_the_same_bytes_are_identical(drop: Path, tmp_path: Path) -> None:
    a = run(RunConfig(raw=drop / "raw", out=tmp_path / "a", as_of=AS_OF, run_dbt=False))
    b = run(RunConfig(raw=drop / "raw", out=tmp_path / "b", as_of=AS_OF, run_dbt=False))
    assert a.run_id != b.run_id
    assert a.fingerprint == b.fingerprint and len(a.fingerprint) == 64
    assert _tree_hash(tmp_path / "a" / "dbt") == _tree_hash(tmp_path / "b" / "dbt")
    assert (tmp_path / "a" / "rules.yml").read_bytes() == (tmp_path / "b" / "rules.yml").read_bytes()


def test_run_folder_and_warehouse_carry_the_run_id(drop: Path, tmp_path: Path) -> None:
    ctx = run(RunConfig(raw=drop / "raw", out=tmp_path, as_of=AS_OF, run_dbt=False))
    assert final_state(ctx) == "DONE"
    for name in ("manifest.json", "run_state.json", "catalog.yml", "rules.yml", "integrity.json"):
        assert (ctx.run_dir / name).exists(), name
    assert warehouse_run_id(ctx.warehouse) == ctx.run_id
    assert '"final_state": "DONE"' in (tmp_path / "latest_run.json").read_text()


def test_models_from_an_earlier_build_are_removed(drop: Path, tmp_path: Path) -> None:
    stray = tmp_path / "dbt" / "models" / "staging" / "stg_old_source.sql"
    stray.parent.mkdir(parents=True)
    stray.write_text("select 1")
    run(RunConfig(raw=drop / "raw", out=tmp_path, as_of=AS_OF, run_dbt=False))
    assert not stray.exists()


def test_contract_versions_rollback_and_tamper_check(drop: Path, tmp_path: Path) -> None:
    ctx = run(RunConfig(raw=drop / "raw", out=tmp_path / "gen", as_of=AS_OF, run_dbt=False))
    store = tmp_path / "contracts"
    v1 = contracts.freeze(tmp_path / "gen", store, "initial", ctx.run_id)
    catalog, rules = contracts.load(store)
    v2 = contracts.write_version(store, catalog, rules[:-1], "drop last rule")
    assert (v1.version, v2.version, v2.parent) == ("v0001", "v0002", "v0001")
    assert contracts.current_version(store) == "v0002"
    assert contracts.rollback(store).version == "v0001"
    assert contracts.current_version(store) == "v0001"
    with pytest.raises(ValueError, match="no earlier version"):
        contracts.rollback(store)
    (v2.path / "rules.yml").write_text("rules: []\n")
    assert contracts.verify(store) == ["v0002"]


def test_a_second_run_in_the_same_process_rebuilds_the_warehouse_on_disk(drop: Path, tmp_path: Path) -> None:
    # dbt-duckdb keeps the warehouse open between in-process invocations; landing must not
    # delete the file out from under it, or the rebuild goes to an unlinked file.
    run(RunConfig(raw=drop / "raw", out=tmp_path, as_of=AS_OF, force=True))
    second = run(RunConfig(raw=drop / "raw", out=tmp_path, as_of=AS_OF, force=True))
    assert final_state(second) == "DONE" and second.warehouse.exists()
    assert warehouse_run_id(second.warehouse) == second.run_id
