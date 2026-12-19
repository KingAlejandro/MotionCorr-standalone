#!/usr/bin/env python3
"""Generate the frozen TEST (or DEV manifest) known-motion census on scratch.

Groups movies sharing an identical noise-free expectation stack so each expectation
is computed once, then deleted after all movies in that group are written, keeping
scratch usage comfortably under the 50 GB budget.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from tools.mceval.truth.manifest import TEST_SCENE_SEED, build_dev_specs, build_test_specs
from tools.mceval.truth.metrics import LATTICE_MARGIN, LATTICE_N
from tools.mceval.truth.motion_specs import (
    SCHEMA,
    build_expectation,
    digest,
    generate_movie,
    make_scene,
    scene_key,
    scene_margin,
    truth_scene_2d,
)


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def write_dev_manifest(dev_root: Path, out_manifest: Path) -> None:
    specs = build_dev_specs()
    for sp in specs:
        mp = dev_root / sp["relpath"] / sp["movie_file"]
        if mp.exists():
            sp["movie_sha256"] = digest(mp)
            sp["movie_bytes"] = int(mp.stat().st_size)
            sp["star_sha256"] = digest(dev_root / sp["relpath"] / sp["input_star"])
        else:
            sp["movie_sha256"] = None
            sp["movie_bytes"] = None
            sp["star_sha256"] = None
    manifest = dict(
        schema="mceval-truth-manifest/1",
        split="dev",
        note="Existing PR #317 dev fixtures reused read-only (not held out; Welch window etc. tuned on s00-s02).",
        lattice=dict(n=LATTICE_N, margin=LATTICE_MARGIN, endpoints_inclusive=True),
        n_movies=len(specs),
        movies=specs,
    )
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    out_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Wrote DEV manifest ({len(specs)} movies) -> {out_manifest}", flush=True)


def generate_test_census(out_root: Path, out_manifest: Path, keep_expectations: bool = False, only_classes=None) -> None:
    specs = build_test_specs()
    if only_classes:
        wanted = set(only_classes)
        specs = [s for s in specs if s["movie_class"] in wanted]
    out_root.mkdir(parents=True, exist_ok=True)
    tmp_exp_dir = out_root / "_tmp_expectations"
    tmp_exp_dir.mkdir(parents=True, exist_ok=True)

    # Group by (scene_seed, nx, ny, margin) so the 2x-oversampled spline scene is built once per margin.
    # Group expectations by expectation_group.
    groups = defaultdict(list)
    for sp in specs:
        groups[sp["expectation_group"]].append(sp)

    scene_cache = {}
    total_bytes = 0
    for grp_name, members in groups.items():
        r0 = members[0]["recipe"]
        margin = scene_margin(r0)
        sc_key = (r0["scene_seed"], r0["nx"], r0["ny"], margin, r0["oversample"], r0["texture_rms"])
        if sc_key not in scene_cache:
            # Free previous scene if margin changed to cap peak RAM.
            scene_cache.clear()
            print(f"[scene] building scene seed={r0['scene_seed']} {r0['nx']}x{r0['ny']} margin={margin}...", flush=True)
            t0 = time.time()
            coeff, m_used = make_scene(r0)
            scene_cache[sc_key] = (coeff, m_used)
            print(f"[scene] built in {time.time() - t0:.1f}s", flush=True)
        coeff, m_used = scene_cache[sc_key]

        # Skip rebuilding expectation if every movie in this group already exists with RECEIPT.json.
        all_exist = all((out_root / sp["relpath"] / "RECEIPT.json").exists() and (out_root / sp["relpath"] / "movie.mrcs").exists() for sp in members)
        exp_path = tmp_exp_dir / f"{grp_name}.npy"
        exp_proof = None
        if not all_exist:
            print(f"[exp] building {grp_name} ({r0['frames']}x{r0['ny']}x{r0['nx']}, margin={m_used})...", flush=True)
            t0 = time.time()
            exp_proof = build_expectation(r0, exp_path, coeff=coeff, margin=m_used)
            print(f"[exp] built {grp_name} in {time.time() - t0:.1f}s closure={exp_proof['forward_inverse_max_px']:.2e}", flush=True)

        for sp in members:
            mdir = out_root / sp["relpath"]
            receipt_p = mdir / "RECEIPT.json"
            movie_p = mdir / "movie.mrcs"
            if receipt_p.exists() and movie_p.exists():
                rec = json.loads(receipt_p.read_text())
                print(f"[skip] {sp['id']} already exists ({rec['movie_bytes']/1e9:.2f} GB)", flush=True)
            else:
                rec = generate_movie(sp["recipe"], exp_path, mdir)
                print(f"[gen]  {sp['id']} ({rec['movie_bytes']/1e9:.2f} GB, sha={rec['files']['movie.mrcs'][:12]}, {rec['seconds']:.1f}s)", flush=True)
            sp["movie_sha256"] = rec["files"]["movie.mrcs"]
            sp["star_sha256"] = rec["files"]["input.star"]
            sp["movie_bytes"] = int(rec["movie_bytes"])
            sp["defects_applied"] = rec.get("defects_applied", {})
            if exp_proof is not None:
                sp["expectation_proof"] = exp_proof
            total_bytes += int(rec["movie_bytes"])

        if not keep_expectations and exp_path.exists():
            exp_path.unlink()

    if not keep_expectations and tmp_exp_dir.exists():
        try:
            tmp_exp_dir.rmdir()
        except OSError:
            pass

    # Save cached truth_scene_2d once (small: 3838x3710 float32 ~ 57 MB) for fast spectral transfer scoring.
    truth_2d_path = out_root / "truth_scene_2d.npy"
    truth_2d_side = truth_2d_path.with_suffix(".json")
    key0 = scene_key(specs[0]["recipe"]) if specs else None
    side_ok = truth_2d_side.is_file() and json.loads(truth_2d_side.read_text()) == key0
    if specs and not (truth_2d_path.exists() and side_ok):
        r0 = specs[0]["recipe"]
        sc_key = (r0["scene_seed"], r0["nx"], r0["ny"], scene_margin(r0), r0["oversample"], r0["texture_rms"])
        if sc_key in scene_cache:
            coeff, m_used = scene_cache[sc_key]
            t2d = truth_scene_2d(r0, coeff=coeff, margin=m_used)
        else:
            t2d = truth_scene_2d(r0)
        np.save(truth_2d_path, t2d)
        truth_2d_side.write_text(json.dumps(key0, indent=1) + "\n")
        print(f"[truth2d] saved {truth_2d_path} ({truth_2d_path.stat().st_size/1e6:.1f} MB)", flush=True)

    gen_src = Path(__file__).with_name("motion_specs.py")
    manifest = dict(
        schema="mceval-truth-manifest/1",
        split="test",
        frozen=True,
        scene_seed=TEST_SCENE_SEED,
        generator_script="tools/mceval/truth/generate_census.py",
        generator_sha256=digest(gen_src),
        source_commit=_git_head(),
        note="Held-out frozen TEST census (fresh scene_seed=918273, fresh noise seeds s10-s12). Reproducible from generate_census.py.",
        lattice=dict(n=LATTICE_N, margin=LATTICE_MARGIN, endpoints_inclusive=True),
        n_movies=len(specs),
        total_movie_bytes=int(total_bytes),
        movies=specs,
    )
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    out_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Wrote TEST manifest ({len(specs)} movies, {total_bytes/(1<<30):.2f} GiB) -> {out_manifest}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    gt = sub.add_parser("test")
    gt.add_argument("--out-root", type=Path, required=True)
    gt.add_argument("--manifest", type=Path, required=True)
    gt.add_argument("--keep-expectations", action="store_true")
    gt.add_argument("--classes", nargs="*", default=None)
    gd = sub.add_parser("dev-manifest")
    gd.add_argument("--dev-root", type=Path, required=True)
    gd.add_argument("--manifest", type=Path, required=True)
    args = ap.parse_args()
    if args.cmd == "test":
        generate_test_census(args.out_root, args.manifest, args.keep_expectations, args.classes)
    else:
        write_dev_manifest(args.dev_root, args.manifest)


if __name__ == "__main__":
    main()
