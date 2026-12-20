#!/usr/bin/env python3
"""Run benchmark arms (v1, v1_cubic, v2cpp, nextgen) against a frozen manifest split.

Records full provenance per movie+arm in RUN.json (commit, binary sha256, GPU UUID,
argv, exit code, wall/compute seconds) and never aborts the sweep on a single failure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from tools.mceval.truth.manifest import load_manifest  # noqa: E402
from tools.mceval.truth.metrics import interior_lattice  # noqa: E402


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(8 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _gpu_uuid() -> Optional[str]:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"],
            text=True,
        ).strip().splitlines()
        if not out:
            return None
        cvd = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
        if cvd:
            first = cvd.split(",")[0].strip()
            if first.startswith("GPU-"):
                return first
            if first.isdigit():
                idx = int(first)
                if 0 <= idx < len(out):
                    return out[idx].strip()
        return out[0].strip()
    except Exception:
        return None


def _run_motioncorr_movie(
    arm_name: str,
    binary: Path,
    binary_sha: str,
    commit: str,
    extra_flags: List[str],
    movie_dir: Path,
    out_dir: Path,
    movie_spec: dict,
    gpu_uuid: Optional[str],
    threads: int,
    timeout_sec: int,
) -> dict:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    r = movie_spec["recipe"]
    cmd = [
        str(binary),
        "--i", movie_spec["input_star"],
        "--o", str(out_dir),
        "--use_own",
        "--gpu", "0",
        "--j", str(threads),
        "--patch_x", str(movie_spec.get("patch_x", 5)),
        "--patch_y", str(movie_spec.get("patch_y", 5)),
        "--group_frames", "1",
        "--bin_factor", "1",
        "--seed", "1",
        "--save_noDW",
        "--first_frame_sum", "1",
        "--last_frame_sum", str(r["frames"]),
        "--skip_logfile",
    ] + list(extra_flags)
    if movie_spec.get("skip_defect", True):
        cmd.append("--skip_defect")

    t0 = time.perf_counter()
    exit_code = -1
    timed_out = False
    log_path = out_dir / "stdout.log"
    try:
        with log_path.open("w") as log:
            proc = subprocess.run(
                cmd, cwd=movie_dir, stdout=log, stderr=subprocess.STDOUT, timeout=timeout_sec
            )
            exit_code = int(proc.returncode)
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = -999
    wall_sec = time.perf_counter() - t0

    run_info = dict(
        arm=arm_name,
        movie_id=movie_spec["id"],
        commit=commit,
        binary=str(binary),
        binary_sha256=binary_sha,
        gpu_uuid=gpu_uuid,
        cuda_visible_devices=os.environ.get("CUDA_VISIBLE_DEVICES"),
        argv=cmd,
        exit_code=exit_code,
        timed_out=timed_out,
        wall_sec=float(wall_sec),
        compute_sec=float(wall_sec),
        skip_defect=bool(movie_spec.get("skip_defect", True)),
        movie_sha256=movie_spec.get("movie_sha256"),
    )
    (out_dir / "RUN.json").write_text(json.dumps(run_info, indent=2) + "\n")
    return run_info


def _run_nextgen_suite(
    nextgen_repo: Path,
    nextgen_commit: str,
    manifest: dict,
    fixtures_root: Path,
    out_root: Path,
    movie_ids: Optional[set],
    gpu_uuid: Optional[str],
    skip_existing: bool,
    save_sums: bool,
) -> List[dict]:
    sys.path.insert(0, str(nextgen_repo))
    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    from research.nextgen_mc.io import load_movie, write_mrc_2d
    from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction

    so_path = nextgen_repo / "research" / "nextgen_mc" / "cuda" / "libnextgen_mc_cuda.so"
    so_sha = _sha256(so_path) if so_path.exists() else None
    cuda_backend = get_cuda_backend(device_id=0)
    if cuda_backend is None:
        raise RuntimeError("nextgen_mc CUDA backend failed to initialize; check libnextgen_mc_cuda.so and CUDA_VISIBLE_DEVICES")

    lat_cfg = manifest["lattice"]
    rows = []
    for sp in manifest["movies"]:
        if movie_ids is not None and sp["id"] not in movie_ids:
            continue
        out_dir = out_root / sp["id"]
        if skip_existing and (out_dir / "RUN.json").exists():
            rows.append(json.loads((out_dir / "RUN.json").read_text()))
            continue
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        r = sp["recipe"]
        mpath = fixtures_root / sp["relpath"] / sp["movie_file"]
        x, y = interior_lattice(r["nx"], r["ny"], n=lat_cfg["n"], margin=lat_cfg["margin"])

        t0 = time.perf_counter()
        exit_code = 0
        err_msg = None
        compute_sec = None
        extra_meta: Dict[str, object] = {}
        try:
            movie = load_movie(
                mpath,
                pixel_size=float(r["pixel_size"]),
                voltage=float(r.get("voltage", 300.0)),
                dose_per_frame=float(r["dose"]),
                skip_defect=bool(sp.get("skip_defect", True)),
            )
            cfg = MotionCorrConfig(
                spatial_kind="bspline",
                temporal_kind="relaxation",
                bspline_grid=5,
                do_dose_weighting=False,
                use_velocity_blur=False,
                use_uncertainty_envelope=False,
                output_gauge="frame0",
                use_cuda=True,
                device_id=0,
            )
            res = run_motion_correction(movie, cfg, cuda_backend=cuda_backend)
            compute_sec = float(res.timings_sec["total_compute"])
            fld = res.eval_field(x, y, gauge="frame0", convention="applied")
            np.savez(out_dir / "field.npz", field_applied_px=fld.astype(np.float64), x=x, y=y)
            if save_sums and res.stage3 is not None:
                write_mrc_2d(out_dir / "sum.mrc", res.stage3.micrograph_nodw, pixel_size=float(r["pixel_size"]))
            extra_meta = dict(
                backend=res.backend,
                stage2_iters=int(res.stage2.n_iters),
                stage2_alpha_local=float(res.stage2.alpha_local),
                hot_pixels_cleaned=int(movie.hot_pixel_count),
                b_mot_mean_A2=float(res.stage2.b_mot_mean),
                timings_sec={k: float(v) for k, v in res.timings_sec.items()},
            )
        except Exception as exc:
            exit_code = 1
            err_msg = f"{type(exc).__name__}: {exc}"
        wall_sec = time.perf_counter() - t0
        run_info = dict(
            arm="nextgen",
            movie_id=sp["id"],
            commit=nextgen_commit,
            binary=str(so_path),
            binary_sha256=so_sha,
            gpu_uuid=gpu_uuid,
            cuda_visible_devices=os.environ.get("CUDA_VISIBLE_DEVICES"),
            exit_code=exit_code,
            error=err_msg,
            wall_sec=float(wall_sec),
            compute_sec=compute_sec if compute_sec is not None else float(wall_sec),
            skip_defect=bool(sp.get("skip_defect", True)),
            movie_sha256=sp.get("movie_sha256"),
            extra=extra_meta,
        )
        (out_dir / "RUN.json").write_text(json.dumps(run_info, indent=2) + "\n")
        print(f"[nextgen] {sp['id']:26s} exit={exit_code} compute={run_info['compute_sec']:.2f}s wall={wall_sec:.2f}s", flush=True)
        rows.append(run_info)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--fixtures-root", type=Path, required=True)
    ap.add_argument("--out-root", type=Path, required=True)
    ap.add_argument("--arm", choices=["v1", "v1_cubic", "v2cpp", "nextgen"], required=True)
    ap.add_argument("--binary", type=Path, help="MotionCorr binary (for v1, v1_cubic, v2cpp)")
    ap.add_argument("--nextgen-repo", type=Path, help="Repo root containing research/nextgen_mc (for nextgen)")
    ap.add_argument("--commit", required=True, help="Verified source commit SHA for provenance")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--movies", nargs="*", default=None, help="Optional subset of movie IDs")
    ap.add_argument("--skip-existing", action="store_true")
    ap.add_argument("--no-sums", action="store_true", help="Skip saving sum.mrc for nextgen (not recommended when scoring transfer)")
    args = ap.parse_args()

    manifest = load_manifest(args.manifest)
    arm_out = args.out_root / args.arm
    arm_out.mkdir(parents=True, exist_ok=True)
    gpu_uuid = _gpu_uuid()
    wanted = set(args.movies) if args.movies else None

    if args.arm == "nextgen":
        if not args.nextgen_repo:
            ap.error("--nextgen-repo required for --arm nextgen")
        _run_nextgen_suite(
            args.nextgen_repo.resolve(),
            args.commit,
            manifest,
            args.fixtures_root.resolve(),
            arm_out,
            wanted,
            gpu_uuid,
            args.skip_existing,
            save_sums=not args.no_sums,
        )
        return

    if not args.binary:
        ap.error(f"--binary required for --arm {args.arm}")
    binary = args.binary.resolve()
    bin_sha = _sha256(binary)
    extra_flags = {
        "v1": [],
        "v1_cubic": ["--local_interp", "cubic"],
        "v2cpp": ["--motion_engine", "v2"],
    }[args.arm]

    for sp in manifest["movies"]:
        if wanted is not None and sp["id"] not in wanted:
            continue
        out_dir = arm_out / sp["id"]
        if args.skip_existing and (out_dir / "RUN.json").exists():
            continue
        movie_dir = args.fixtures_root.resolve() / sp["relpath"]
        info = _run_motioncorr_movie(
            args.arm, binary, bin_sha, args.commit, extra_flags,
            movie_dir, out_dir, sp, gpu_uuid, args.threads, args.timeout,
        )
        print(f"[{args.arm}] {sp['id']:26s} exit={info['exit_code']} wall={info['wall_sec']:.2f}s", flush=True)


if __name__ == "__main__":
    main()
