"""Compare outlier and category-typo detectors on drops they were not tuned on.

Thresholds for each candidate are chosen on development drops (seeds 101 and 102) by the
rule "highest recall with at most 50 false alarms per 100k rows". The chosen settings are
then scored, unchanged, on held-out drops with other seeds and defect rates. Writes
outputs/detectors.json and outputs/detectors.md.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.datagen import generate
from pipeline_builder.discovery import Catalog, discover
from pipeline_builder.validation import ENUM_MIN_SHARE, GROUP_MIN_ROWS, _edit_distance, group_for

DEV = [(101, 0.005), (102, 0.005)]
HELD_OUT = [(s, r) for s in (7, 21, 42) for r in (0.005, 0.02, 0.05)]
FP_BUDGET_PER_100K = 50.0

Mask = Callable[[pd.Series, pd.DataFrame, str, Catalog, str], pd.Series]


def _numeric(df: pd.DataFrame, col: str, catalog: Catalog, table: str) -> pd.Series:
    c = catalog.tables[table].column(col)
    parsed, ok = tr.parse(df[col].where(df[col].notna(), ""), c.logical_type, c.formats)
    return pd.to_numeric(parsed.where(ok), errors="coerce").astype(float)


def p99_factor(k: float) -> Mask:
    def f(x: pd.Series, *_: Any) -> pd.Series:
        return x > x.quantile(0.99) * k

    return f


def iqr(k: float) -> Mask:
    def f(x: pd.Series, *_: Any) -> pd.Series:
        q1, q3 = x.quantile(0.25), x.quantile(0.75)
        return x > q3 + k * (q3 - q1)

    return f


def log_mad(z: float) -> Mask:
    def f(x: pd.Series, *_: Any) -> pd.Series:
        lx = np.log(x.where(x > 0))
        med = lx.median()
        mad = (lx - med).abs().median() * 1.4826
        return ((lx - med) / mad > z).fillna(False) if mad > 0 else pd.Series(False, index=x.index)

    return f


def group_ratio(r: float) -> Mask:
    def f(x: pd.Series, df: pd.DataFrame, table: str, catalog: Catalog, col: str) -> pd.Series:
        # Same group selection the validation agent uses when it writes the rule.
        found = group_for(df, x, [f.column for f in catalog.parents_of(table)])
        if found is None:
            return pd.Series(False, index=x.index)
        g = df[found[0]]
        med = x.groupby(g).transform("median")
        size = x.groupby(g).transform("count")
        return ((x > r * med) & (size >= GROUP_MIN_ROWS) & (med > 0)).fillna(False)

    return f


OUTLIER_CANDIDATES: dict[str, tuple[Callable[[float], Mask], list[float]]] = {
    "p99_times_k": (p99_factor, [3, 5, 10, 20]),
    "iqr_k": (iqr, [3, 5, 10, 20]),
    "log_mad_z": (log_mad, [4, 5, 6, 8, 10]),
    "group_median_ratio": (group_ratio, [5, 10, 20, 50]),
}


def typo_edit(value: str, share: pd.Series) -> bool:
    if not any(ch.isalnum() for ch in value):
        return True
    return any(
        o != value and s >= 10 * share[value] and _edit_distance(value, str(o)) <= max(1, len(str(o)) // 4)
        for o, s in share.items()
    )


def typo_similarity(threshold: float) -> Callable[[str, pd.Series], bool]:
    def f(value: str, share: pd.Series) -> bool:
        if typo_edit(value, share):
            return True
        for o, s in share.items():
            o = str(o)
            if o == value or s < 10 * share[value]:
                continue
            truncated = len(value) >= 4 and o.startswith(value)
            if truncated or SequenceMatcher(None, value, o).ratio() >= threshold:
                return True
        return False

    return f


TYPO_CANDIDATES: dict[str, list[tuple[str, Callable[[str, pd.Series], bool]]]] = {
    "edit_distance": [("-", typo_edit)],
    "edit_plus_similarity": [(str(t), typo_similarity(t)) for t in (0.75, 0.8, 0.85, 0.9)],
}


def load(seed: int, rate: float, work: Path, scale: float) -> dict[str, Any]:
    root = work / f"s{seed}_r{rate}"
    if not (root / "raw").exists():
        generate(root, scale=scale, defect_rate=rate, seed=seed)
    catalog, frames = discover(root / "raw")
    defects = pd.read_csv(root / "ground_truth" / "defects.csv")
    return {"catalog": catalog, "frames": frames, "defects": defects, "seed": seed, "rate": rate}


def _defect_rows(d: pd.DataFrame, kind: str | None = None) -> set[tuple[str, int]]:
    sel = d if kind is None else d[d["defect"] == kind]
    return set(zip(sel["table"], sel["row"].astype(int), strict=True))


def score_outliers(drop: dict[str, Any], mask_fn: Mask) -> dict[str, float]:
    catalog, frames, defects = drop["catalog"], drop["frames"], drop["defects"]
    flagged: set[tuple[str, int]] = set()
    rows = 0
    for t, s in catalog.tables.items():
        df = frames[t]
        rows += len(df)
        for c in s.columns:
            if c.logical_type not in ("integer", "decimal") or c.is_identifier or c.name in s.primary_key:
                continue
            x = _numeric(df, c.name, catalog, t)
            m = mask_fn(x, df, t, catalog, c.name)
            flagged |= {(t, int(i)) for i in df.index[m.to_numpy(dtype=bool)]}
    target = _defect_rows(defects, "outlier_value")
    any_defect = _defect_rows(defects)
    return {
        "recall": round(len(flagged & target) / max(len(target), 1), 4),
        "false_alarms_per_100k": round(1e5 * len(flagged - any_defect) / rows, 1),
    }


def score_typos(drop: dict[str, Any], fn: Callable[[str, pd.Series], bool]) -> dict[str, float]:
    catalog, frames, defects = drop["catalog"], drop["frames"], drop["defects"]
    flagged: set[tuple[str, int]] = set()
    legit_dropped = 0
    rows = 0
    for t, s in catalog.tables.items():
        df = frames[t]
        rows += len(df)
        for c in s.columns:
            if c.logical_type != "string" or c.is_identifier:
                continue
            norm = df[c.name].dropna().astype(str).str.strip().str.lower()
            share = norm.value_counts(normalize=True)
            if len(share) > 100:
                continue
            kept = share[share >= ENUM_MIN_SHARE]
            valid = {v for v in kept.index if not fn(v, kept)}
            if not 0 < len(valid) <= 25 or kept[list(valid)].sum() < 0.99:
                continue
            bad = norm[~norm.isin(valid)]
            flagged |= {(t, int(i)) for i in bad.index}
            legit_dropped += int("disputed" in kept.index and "disputed" not in valid)
    target = _defect_rows(defects, "invalid_enum")
    any_defect = _defect_rows(defects)
    return {
        "recall": round(len(flagged & target) / max(len(target), 1), 4),
        "false_alarms_per_100k": round(1e5 * len(flagged - any_defect) / rows, 1),
        "rare_valid_value_rejected": legit_dropped,
    }


def choose(results: dict[str, dict[str, float]]) -> str:
    ok = {k: v for k, v in results.items() if v["false_alarms_per_100k"] <= FP_BUDGET_PER_100K}
    pool = ok or results
    return max(pool, key=lambda k: (pool[k]["recall"], -pool[k]["false_alarms_per_100k"]))


def _mean(rows: list[dict[str, float]]) -> dict[str, float]:
    return {k: round(float(np.mean([r[k] for r in rows])), 4) for k in rows[0]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", type=Path, default=Path("data/detectors"))
    ap.add_argument("--scale", type=float, default=0.05)
    ap.add_argument("--report", type=Path, default=Path("outputs"))
    args = ap.parse_args()

    dev = [load(s, r, args.work, args.scale) for s, r in DEV]
    held = [load(s, r, args.work, args.scale) for s, r in HELD_OUT]
    out: dict[str, Any] = {"scale": args.scale, "dev": DEV, "held_out": HELD_OUT, "outliers": {}, "typos": {}}

    for name, (make, grid) in OUTLIER_CANDIDATES.items():
        tuned = {str(k): _mean([score_outliers(d, make(k)) for d in dev]) for k in grid}
        k = choose(tuned)
        per_drop = {f"seed {d['seed']} rate {d['rate']}": score_outliers(d, make(float(k))) for d in held}
        mean = _mean(list(per_drop.values()))
        out["outliers"][name] = {"chosen": k, "dev": tuned, "held_out": per_drop, "mean": mean}
        print(name, k, out["outliers"][name]["mean"])

    for name, variants in TYPO_CANDIDATES.items():
        tuned = {label: _mean([score_typos(d, fn) for d in dev]) for label, fn in variants}
        label = choose(tuned)
        fn = dict(variants)[label]
        per_drop = {f"seed {d['seed']} rate {d['rate']}": score_typos(d, fn) for d in held}
        mean = _mean(list(per_drop.values()))
        out["typos"][name] = {"chosen": label, "dev": tuned, "held_out": per_drop, "mean": mean}
        print(name, label, out["typos"][name]["mean"])

    args.report.mkdir(parents=True, exist_ok=True)
    (args.report / "detectors.json").write_text(json.dumps(out, indent=2))
    lines = [
        "# Detector comparison",
        "",
        f"Scale {args.scale}. Thresholds chosen on dev drops {DEV} (highest recall at <= "
        f"{FP_BUDGET_PER_100K:g} false alarms per 100k rows), then scored unchanged on 9 held-out drops "
        "(seeds 7, 21, 42 x defect rates 0.5%, 2%, 5%).",
        "",
        "## Numeric outliers (injected: unit price x100)",
        "",
        "| method | chosen | held-out recall | false alarms / 100k rows | worst-drop recall |",
        "|---|---|---|---|---|",
    ]
    for name, r in out["outliers"].items():
        worst = min(v["recall"] for v in r["held_out"].values())
        lines.append(
            f"| {name} | {r['chosen']} | {r['mean']['recall']:.1%} "
            f"| {r['mean']['false_alarms_per_100k']:.1f} | {worst:.1%} |"
        )
    lines += [
        "",
        "## Category typos (injected: misspelled status and payment method)",
        "",
        "| method | chosen | held-out recall | false alarms / 100k rows | rare valid value rejected |",
        "|---|---|---|---|---|",
    ]
    for name, r in out["typos"].items():
        lines.append(
            f"| {name} | {r['chosen']} | {r['mean']['recall']:.1%} "
            f"| {r['mean']['false_alarms_per_100k']:.1f} | {r['mean']['rare_valid_value_rejected']:.2f} |"
        )
    (args.report / "detectors.md").write_text("\n".join(lines) + "\n")
    print((args.report / "detectors.md").read_text())


if __name__ == "__main__":
    main()
