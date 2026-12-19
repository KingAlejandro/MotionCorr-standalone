#!/usr/bin/env python3
"""Engine-agnostic scorer and scoreboard generator for the known-motion truth benchmark.

Score a single new arm:
  python3 -m tools.mceval.truth.score_arm score \
    --manifest tools/mceval/truth/manifest_test.json \
    --fixtures-root /mnt/clathrin/alex-research-20261219/evalTruth/test_fixtures \
    --arm-dir /path/to/my_arm_outputs \
    --arm-name my_new_arm \
    --format motion_star \
    --out results_my_new_arm.json

Combine per-arm JSON files into a merged results JSON + markdown scoreboard:
  python3 -m tools.mceval.truth.score_arm merge \
    --inputs v1.json v1_cubic.json v2cpp.json nextgen.json \
    --baseline v1 \
    --out-json combined.json \
    --out-md scoreboard.md
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from tools.mceval.truth.adapters import load_arm_output, read_sum_2d  # noqa: E402
from tools.mceval.truth.crb import compute_poisson_crb_spec, poisson_fisher_moments_from_unit_scene  # noqa: E402
from tools.mceval.truth.manifest import load_manifest, manifest_sha256  # noqa: E402
from tools.mceval.truth.metrics import field_metrics, interior_lattice, transfer_metrics  # noqa: E402
from tools.mceval.truth.motion_specs import displacement, make_scene, scene_key, scene_margin, truth_scene_2d  # noqa: E402


def _mean_finite(vals: List[Optional[float]]) -> Optional[float]:
    xs = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return float(np.mean(xs)) if xs else None


def _summarize_rows(rows: List[dict]) -> dict:
    ok_rows = [r for r in rows if not r["field"]["failed"]]
    rel_rms = [r["field"]["relative"]["rms_A"] for r in ok_rows if r["field"]["relative"] is not None]
    rel_p95 = [r["field"]["relative"]["p95_A"] for r in ok_rows if r["field"]["relative"] is not None]
    rel_max = [r["field"]["relative"]["max_A"] for r in ok_rows if r["field"]["relative"] is not None]
    bmot = [r["field"]["b_mot_A2"] for r in ok_rows if r["field"]["b_mot_A2"] is not None]
    f0_rms = [r["field"]["absolute_frame0"]["rms_A"] for r in ok_rows if r["field"]["absolute_frame0"] is not None]
    c_rms = [r["field"]["absolute_centroid"]["rms_A"] for r in ok_rows if r["field"]["absolute_centroid"] is not None]
    t_in = [r["transfer"]["transfer_inband"] for r in ok_rows if r.get("transfer") is not None]
    t_hi = [r["transfer"]["transfer_hi"] for r in ok_rows if r.get("transfer") is not None]
    frc_in = [r["transfer"]["frc_inband"] for r in ok_rows if r.get("transfer") is not None]
    wall = [r.get("wall_sec") for r in rows]
    comp = [r.get("compute_sec") for r in rows]

    # CRB efficiency: compute pooled CRB / mean(MSE) over applicable non-failed rows (exact crb_audit convention).
    crb_rows = [r for r in ok_rows if r["field"]["crb"].get("applicable") and r["field"]["crb"].get("mse_px2") is not None]
    eta_pooled = None
    eta_mean = None
    if crb_rows:
        mean_crb = float(np.mean([r["field"]["crb"]["crb_px2"] for r in crb_rows]))
        mean_mse = float(np.mean([r["field"]["crb"]["mse_px2"] for r in crb_rows]))
        eta_pooled = float(mean_crb / mean_mse) if mean_mse > 0 else None
        eta_mean = _mean_finite([r["field"]["crb"]["eta"] for r in crb_rows])

    return dict(
        n_total=len(rows),
        n_failed=sum(1 for r in rows if r["field"]["failed"]),
        rel_rms_A=_mean_finite(rel_rms),
        rel_p95_A=_mean_finite(rel_p95),
        rel_max_A=float(max(rel_max)) if rel_max else None,
        b_mot_A2=_mean_finite(bmot),
        abs_frame0_rms_A=_mean_finite(f0_rms),
        abs_centroid_rms_A=_mean_finite(c_rms),
        transfer_inband=_mean_finite(t_in),
        transfer_hi=_mean_finite(t_hi),
        frc_inband=_mean_finite(frc_in),
        eta_pooled=eta_pooled,
        eta_mean=eta_mean,
        n_crb=len(crb_rows),
        wall_sec_mean=_mean_finite(wall),
        compute_sec_mean=_mean_finite(comp),
    )


def score_arm(
    manifest_path: Path,
    fixtures_root: Path,
    arm_dir: Optional[Path],
    arm_name: str,
    fmt: str,
    out_json: Path,
    drop_sums: bool = False,
    truth_2d_override: Optional[Path] = None,
) -> dict:
    manifest = load_manifest(manifest_path)
    lat = manifest["lattice"]
    truth_cache: Dict[tuple, np.ndarray] = {}
    fisher_cache: Dict[tuple, np.ndarray] = {}
    crb_cache: Dict[tuple, dict] = {}

    # Preload a cached 2D truth scene if present next to fixtures_root. It is reused only
    # when its sidecar JSON records the same scene_key as the recipe; shape alone cannot
    # tell a stale cache from another census apart.
    t2d_pre, t2d_pre_key = None, None
    for cand in (truth_2d_override, fixtures_root / "truth_scene_2d.npy",
                 fixtures_root / "expectations" / "truth_scene_4096.npy"):
        if cand is not None and cand.exists():
            side = cand.with_suffix(".json")
            if side.is_file():
                t2d_pre, t2d_pre_key = np.load(cand), json.loads(side.read_text())
            else:
                print(f"[truth2d] ignoring {cand}: no {side.name} scene_key sidecar", flush=True)
            break

    rows = []
    provenance_commits = set()
    provenance_binaries = set()
    provenance_gpus = set()

    for sp in manifest["movies"]:
        r = sp["recipe"]
        nx, ny, nf = int(r["nx"]), int(r["ny"]), int(r["frames"])
        x, y = interior_lattice(nx, ny, n=lat["n"], margin=lat["margin"])
        truth_app = -np.stack([displacement(r, f, x, y) for f in range(nf)], axis=0)

        # Load / cache truth_scene_2d for transfer and Poisson CRB.
        m_key = int(r.get("margin", scene_margin(r)))
        sc_key = (int(r["scene_seed"]), nx, ny, m_key, int(r["oversample"]), float(r["texture_rms"]))
        if sc_key not in truth_cache:
            if t2d_pre is not None and t2d_pre_key == scene_key(r) and t2d_pre.shape == (ny, nx):
                truth_cache[sc_key] = t2d_pre
            else:
                print(f"[truth2d] synthesizing scene seed={sc_key[0]} {nx}x{ny}...", flush=True)
                coeff, m_used = make_scene(r)
                truth_cache[sc_key] = truth_scene_2d(r, coeff=coeff, margin=m_used)
        t2d = truth_cache[sc_key]

        # CRB cache keyed by (sc_key, dose, n_frames).
        crb_px2 = None
        crb_reason = sp.get("crb_reason")
        if sp.get("crb_applicable"):
            fk = (sc_key, float(r["dose"]))
            if fk not in fisher_cache:
                fisher_cache[fk] = poisson_fisher_moments_from_unit_scene(
                    1.0 + t2d.astype(np.float64), float(r["dose"]), nx, ny
                )
            ck = (fk, nf, lat["n"], lat["margin"])
            if ck not in crb_cache:
                crb_cache[ck] = compute_poisson_crb_spec(
                    1.0 + t2d.astype(np.float64), float(r["dose"]), nx, ny, nf, x, y, moments=fisher_cache[fk]
                )
            crb_px2 = crb_cache[ck]["crb_px2"]

        arm_movie_dir = (arm_dir / sp["id"]) if arm_dir is not None else None
        out = load_arm_output(fmt, arm_movie_dir, r, x, y)
        run_meta = out.extra.get("run") or {}
        if run_meta.get("commit"):
            provenance_commits.add(str(run_meta["commit"]))
        if run_meta.get("binary_sha256"):
            provenance_binaries.add(str(run_meta["binary_sha256"]))
        if run_meta.get("gpu_uuid"):
            provenance_gpus.add(str(run_meta["gpu_uuid"]))

        f_metrics = field_metrics(
            out.field_applied_px,
            truth_app,
            pixel_size=float(r["pixel_size"]),
            crb_px2=crb_px2,
            crb_reason=crb_reason,
            exit_code=out.exit_code,
        )

        tr_metrics = None
        if out.sum_mrc_path is not None and out.sum_mrc_path.exists() and not f_metrics["failed"]:
            try:
                img2d = read_sum_2d(out.sum_mrc_path)
                if np.all(np.isfinite(img2d)):
                    tr_metrics = transfer_metrics(r, img2d, t2d)
            except Exception as exc:
                tr_metrics = {"error": f"{type(exc).__name__}: {exc}"}

        if drop_sums and out.sum_mrc_path is not None and out.sum_mrc_path.exists():
            # Keep STAR / field.npz / RUN.json; drop large 2D MRC after scoring transfer.
            out.sum_mrc_path.unlink()

        row = dict(
            id=sp["id"],
            movie_class=sp["movie_class"],
            seed_label=sp["seed_label"],
            dose=float(r["dose"]),
            frames=nf,
            exit_code=out.exit_code,
            wall_sec=out.wall_sec,
            compute_sec=out.compute_sec,
            field=f_metrics,
            transfer=tr_metrics,
        )
        rows.append(row)
        status = "FAIL" if f_metrics["failed"] else "OK"
        rel_s = f"{f_metrics['relative']['rms_A']:.4f}A" if f_metrics["relative"] else "nan"
        t_s = f"{tr_metrics['transfer_inband']:.4f}" if (tr_metrics and "transfer_inband" in tr_metrics) else "-"
        eta_s = f"{f_metrics['crb']['eta']:.3f}" if (f_metrics["crb"].get("eta") is not None) else "-"
        print(f"[{arm_name}] {sp['id']:26s} {status:4s} rel={rel_s:>8s} T={t_s:>6s} eta={eta_s:>6s}", flush=True)

    by_class: Dict[str, List[dict]] = defaultdict(list)
    for row in rows:
        by_class[row["movie_class"]].append(row)

    summary = {
        "overall": _summarize_rows(rows),
        "by_class": {cls: _summarize_rows(rs) for cls, rs in by_class.items()},
    }

    result = dict(
        schema="mceval-truth-results/1",
        split=manifest["split"],
        arm=arm_name,
        format=fmt,
        manifest_path=str(manifest_path),
        manifest_sha256=manifest_sha256(manifest_path),
        provenance=dict(
            commits=sorted(provenance_commits),
            binary_sha256=sorted(provenance_binaries),
            gpu_uuids=sorted(provenance_gpus),
        ),
        lattice=lat,
        summary=summary,
        movies=rows,
    )
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(f"Wrote scored results -> {out_json}", flush=True)
    return result


def _fmt(v: Optional[float], digits: int = 4) -> str:
    if v is None or not math.isfinite(float(v)):
        return "—"
    return f"{float(v):.{digits}f}"


def _ratio(v: Optional[float], base: Optional[float]) -> str:
    if v is None or base is None or base == 0 or not math.isfinite(float(v)) or not math.isfinite(float(base)):
        return "—"
    return f"{float(v) / float(base):.2f}x"


def render_scoreboard_md(combined: dict, baseline: str) -> str:
    arms = list(combined["arms"].keys())
    split = combined["split"].upper()
    lines = [
        f"### {split} scoreboard (baseline: `{baseline}`)",
        "",
        "Columns show `RMS(r)` [Å] (ratio vs baseline), `B_mot` [Å²] (ratio vs baseline), `η` (CRB/MSE where applicable), `T_inband`, `T_hi`, and failures.",
        "",
    ]
    header = "| Class | Arm | RMS(r) Å (vs base) | B_mot Å² (vs base) | frame0 Å | centroid Å | η | T_inband | T_hi | fail |"
    sep = "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    lines.extend([header, sep])

    # Collect class order from first arm.
    classes = list(next(iter(combined["arms"].values()))["summary"]["by_class"].keys()) + ["overall"]
    for cls in classes:
        base_s = (
            combined["arms"][baseline]["summary"]["overall"]
            if cls == "overall"
            else combined["arms"][baseline]["summary"]["by_class"].get(cls, {})
        )
        for arm in arms:
            arm_sum = combined["arms"][arm]["summary"]
            s = arm_sum["overall"] if cls == "overall" else arm_sum["by_class"].get(cls, {})
            rms_s = f"{_fmt(s.get('rel_rms_A'), 4)} ({_ratio(s.get('rel_rms_A'), base_s.get('rel_rms_A'))})" if arm != baseline else _fmt(s.get("rel_rms_A"), 4)
            bm_s = f"{_fmt(s.get('b_mot_A2'), 3)} ({_ratio(s.get('b_mot_A2'), base_s.get('b_mot_A2'))})" if arm != baseline else _fmt(s.get("b_mot_A2"), 3)
            lines.append(
                f"| `{cls}` | `{arm}` | {rms_s} | {bm_s} | {_fmt(s.get('abs_frame0_rms_A'), 4)} | {_fmt(s.get('abs_centroid_rms_A'), 4)} | {_fmt(s.get('eta_pooled'), 3)} | {_fmt(s.get('transfer_inband'), 4)} | {_fmt(s.get('transfer_hi'), 4)} | {s.get('n_failed', 0)}/{s.get('n_total', 0)} |"
            )
    return "\n".join(lines) + "\n"


def merge_results(input_paths: List[Path], baseline: str, out_json: Path, out_md: Optional[Path]) -> None:
    arms: Dict[str, dict] = {}
    split = None
    manifest_hash = None
    for p in input_paths:
        data = json.loads(p.read_text())
        if split is None:
            split = data["split"]
            manifest_hash = data["manifest_sha256"]
        elif data["manifest_sha256"] != manifest_hash:
            raise ValueError(f"Manifest hash mismatch in {p}: {data['manifest_sha256']} != {manifest_hash}")
        arms[data["arm"]] = data
    if baseline not in arms:
        raise ValueError(f"Baseline arm {baseline!r} not present in inputs: {list(arms)}")
    combined = dict(
        schema="mceval-truth-combined/1",
        split=split,
        manifest_sha256=manifest_hash,
        baseline=baseline,
        arms=arms,
    )
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(combined, indent=2, allow_nan=False) + "\n")
    md = render_scoreboard_md(combined, baseline)
    if out_md:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md)
    print(f"Wrote combined results -> {out_json}", flush=True)
    if out_md:
        print(f"Wrote scoreboard -> {out_md}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("score")
    sc.add_argument("--manifest", type=Path, required=True)
    sc.add_argument("--fixtures-root", type=Path, required=True)
    sc.add_argument("--arm-dir", type=Path, default=None)
    sc.add_argument("--arm-name", required=True)
    sc.add_argument("--format", choices=["motion_star", "field_npz", "truth"], required=True)
    sc.add_argument("--out", type=Path, required=True)
    sc.add_argument("--drop-sums", action="store_true", help="Delete sum.mrc after scoring transfer metrics to save scratch space")
    sc.add_argument("--truth-2d", type=Path, default=None)

    mg = sub.add_parser("merge")
    mg.add_argument("--inputs", type=Path, nargs="+", required=True)
    mg.add_argument("--baseline", default="v1")
    mg.add_argument("--out-json", type=Path, required=True)
    mg.add_argument("--out-md", type=Path, default=None)

    args = ap.parse_args()
    if args.cmd == "score":
        score_arm(
            args.manifest, args.fixtures_root, args.arm_dir, args.arm_name,
            args.format, args.out, drop_sums=args.drop_sums, truth_2d_override=args.truth_2d,
        )
    else:
        merge_results(args.inputs, args.baseline, args.out_json, args.out_md)


if __name__ == "__main__":
    main()
