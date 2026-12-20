#!/usr/bin/env python3
"""Produce benchmark arms conforming to the tools/mceval/refine arm contract.

Each output arm directory contains:
  - 24 dose-weighted micrographs: 20170629_<id>_frameImage.mrc
  - 24 unweighted micrographs:    20170629_<id>_frameImage_noDW.mrc
  - provenance.json (commit, binary sha256, command, exit codes, payload sha256, GPU UUID)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List

import numpy as np

from .common import (
    MOVIE_STEMS,
    TUTORIAL_ANGPIX,
    TUTORIAL_DOSE_PER_FRAME,
    TUTORIAL_VOLTAGE,
    read_mrc_2d,
    sha256_file,
    validate_arm_dir,
    write_mrc_2d,
    write_provenance,
)


def _gpu_uuid(gpu_index: int) -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "-i", str(gpu_index), "--query-gpu=uuid", "--format=csv,noheader"],
            text=True,
        )
        return out.strip().splitlines()[0].strip()
    except Exception:
        return "unknown"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def produce_motioncorr_arm(
    arm: str,
    out_dir: Path,
    work_dir: Path,
    binary: Path,
    tutorial_dir: Path,
    commit: str,
    extra_flags: List[str],
    gpu_index: int,
    threads: int,
    lock_file: Path,
) -> None:
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    (work_dir / "Movies").symlink_to(tutorial_dir / "Movies")
    shutil.copyfile(tutorial_dir / "movies.star", work_dir / "movies.star")

    cmd = [
        str(binary),
        "--i", "movies.star",
        "--o", "MotionCorr",
        "--use_own",
        "--gpu", "0",
        "--j", str(threads),
        "--dose_weighting",
        "--save_noDW",
        "--dose_per_frame", str(TUTORIAL_DOSE_PER_FRAME),
        "--patch_x", "5",
        "--patch_y", "5",
        "--bfactor", "150",
        "--gainref", str(tutorial_dir / "Movies" / "gain.mrc"),
        *extra_flags,
    ]
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"

    t0 = time.monotonic()
    log_path = work_dir / "motioncorr.log"
    wrapped = ["flock", str(lock_file), *cmd]
    with open(log_path, "w") as log_fh:
        proc = subprocess.run(wrapped, cwd=work_dir, env=env, stdout=log_fh, stderr=subprocess.STDOUT)
    wall_s = time.monotonic() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"motioncorr failed (rc={proc.returncode}); see {log_path}")

    mc_movies = work_dir / "MotionCorr" / "Movies"
    for stem in MOVIE_STEMS:
        src_dw = mc_movies / f"{stem}.mrc"
        src_nodw = mc_movies / f"{stem}_noDW.mrc"
        if not src_dw.is_file() or not src_nodw.is_file():
            raise FileNotFoundError(f"Expected {src_dw} and {src_nodw}")
        shutil.copy2(src_dw, out_dir / f"{stem}.mrc")
        shutil.copy2(src_nodw, out_dir / f"{stem}_noDW.mrc")

    write_provenance(
        out_dir,
        {
            "arm": arm,
            "engine": "motioncorr",
            "commit": commit,
            "binary_path": str(binary),
            "binary_sha256": sha256_file(binary),
            "command": shlex.join(cmd),
            "exit_codes": {"motioncorr": int(proc.returncode)},
            "wall_s": round(wall_s, 3),
            "gpu_uuid": _gpu_uuid(gpu_index),
            "gpu_index": int(gpu_index),
            "host": socket.gethostname(),
            "created_utc": _utc_now(),
        },
    )
    validate_arm_dir(out_dir, verify_hashes=True)
    print(f"[produce_arm] {arm}: wrote 24 DW + 24 noDW to {out_dir} in {wall_s:.2f}s", flush=True)


def produce_nextgen_arm(
    arm: str,
    out_dir: Path,
    nextgen_repo: Path,
    tutorial_dir: Path,
    commit: str,
    gpu_index: int,
    lock_file: Path,
) -> None:
    """Produce nextgen_mc f0_pure arm (frame0 gauge, Grant-Grigorieff DW + noDW)."""
    import fcntl

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
    os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    sys.path.insert(0, str(nextgen_repo))

    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    from research.nextgen_mc.io import load_movie, parse_movies_star
    from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction
    from research.nextgen_mc.stage3_reconstruct import run_stage3_reconstruct

    cuda_so = nextgen_repo / "research" / "nextgen_mc" / "cuda" / "libnextgen_mc_cuda.so"
    if not cuda_so.is_file():
        raise FileNotFoundError(f"Missing nextgen CUDA library: {cuda_so}")

    optics, movie_paths = parse_movies_star(tutorial_dir / "movies.star")
    gain_path = tutorial_dir / "Movies" / "gain.mrc"
    apix = float(optics["pixel_size"])
    voltage = float(optics["voltage"])
    cfg = MotionCorrConfig(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        do_dose_weighting=True,
        use_velocity_blur=True,
        use_uncertainty_envelope=True,
        use_dose_envelope_in_align=True,
        remove_fixed_pattern=True,
        output_gauge="frame0",
        use_cuda=True,
        device_id=0,
    )

    t0 = time.monotonic()
    exit_codes: Dict[str, int] = {}
    with open(lock_file, "w") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        backend = get_cuda_backend(device_id=0)
        if backend is None:
            raise RuntimeError("nextgen CUDA backend failed to initialize")
        for mpath in movie_paths:
            stem = mpath.stem
            movie = load_movie(
                mpath,
                gain_path=gain_path,
                pixel_size=apix,
                voltage=voltage,
                dose_per_frame=TUTORIAL_DOSE_PER_FRAME,
                skip_defect=False,
            )
            res = run_motion_correction(movie, cfg, cuda_backend=backend)
            s3_pure = run_stage3_reconstruct(
                frames=movie.frames,
                basis=res.basis,
                theta=res.stage2.theta,
                Sigma_theta=None,
                pixel_size=apix,
                voltage=voltage,
                dose_per_frame=TUTORIAL_DOSE_PER_FRAME,
                do_dose_weighting=True,
                use_velocity_blur=False,
                use_uncertainty_envelope=False,
                gauge="frame0",
                fft_size=cfg.recon_fft_size,
                pad=cfg.recon_pad,
                cuda_backend=backend,
            )
            write_mrc_2d(out_dir / f"{stem}.mrc", s3_pure.micrograph_dw, angpix=apix)
            write_mrc_2d(out_dir / f"{stem}_noDW.mrc", s3_pure.micrograph_nodw, angpix=apix)
            exit_codes[stem] = 0
            print(f"  [nextgen:{arm}] {stem} total={res.timings_sec['total_compute']:.2f}s", flush=True)
    wall_s = time.monotonic() - t0

    write_provenance(
        out_dir,
        {
            "arm": arm,
            "engine": "nextgen_mc_f0_pure",
            "commit": commit,
            "binary_path": str(cuda_so),
            "binary_sha256": sha256_file(cuda_so),
            "command": (
                f"nextgen_mc f0_pure bspline=5 relaxation gauge=frame0 "
                f"dose_per_frame={TUTORIAL_DOSE_PER_FRAME} angpix={apix} voltage={voltage} "
                f"stage3_velocity_blur=False stage3_uncertainty_envelope=False"
            ),
            "exit_codes": exit_codes,
            "wall_s": round(wall_s, 3),
            "gpu_uuid": _gpu_uuid(gpu_index),
            "gpu_index": int(gpu_index),
            "host": socket.gethostname(),
            "created_utc": _utc_now(),
        },
    )
    validate_arm_dir(out_dir, verify_hashes=True)
    print(f"[produce_arm] {arm}: wrote 24 DW + 24 noDW to {out_dir} in {wall_s:.2f}s", flush=True)


def _deterministic_seed(tag: str) -> int:
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little")


def produce_noise_control_arm(
    arm: str,
    out_dir: Path,
    source_arm_dir: Path,
    noise_fraction: float,
) -> None:
    """Add independent Gaussian noise with variance f * var(micrograph) per file."""
    if noise_fraction <= 0:
        raise ValueError(f"noise_fraction must be > 0, got {noise_fraction}")
    src_prov = validate_arm_dir(source_arm_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    stats: Dict[str, Dict[str, float]] = {}
    for stem in MOVIE_STEMS:
        for suffix in (".mrc", "_noDW.mrc"):
            arr, angpix, _ = read_mrc_2d(source_arm_dir / f"{stem}{suffix}")
            if angpix <= 0:
                angpix = TUTORIAL_ANGPIX
            var = float(np.var(arr, dtype=np.float64))
            sigma = float(np.sqrt(noise_fraction * var))
            rng = np.random.default_rng(_deterministic_seed(f"{arm}:{noise_fraction}:{stem}{suffix}"))
            noisy = arr.astype(np.float64) + rng.normal(0.0, sigma, size=arr.shape)
            write_mrc_2d(out_dir / f"{stem}{suffix}", noisy.astype(np.float32), angpix=angpix)
            stats[f"{stem}{suffix}"] = {"src_var": var, "noise_sigma": sigma}
    wall_s = time.monotonic() - t0

    write_provenance(
        out_dir,
        {
            "arm": arm,
            "engine": f"noise_control_f{noise_fraction}",
            "commit": src_prov["commit"],
            "binary_path": src_prov["binary_path"],
            "binary_sha256": src_prov["binary_sha256"],
            "source_arm": str(source_arm_dir),
            "noise_fraction": float(noise_fraction),
            "command": f"additive_gaussian_noise source={source_arm_dir.name} f={noise_fraction} deterministic_sha256_seed",
            "exit_codes": {"noise_control": 0},
            "wall_s": round(wall_s, 3),
            "gpu_uuid": "cpu-only",
            "host": socket.gethostname(),
            "created_utc": _utc_now(),
        },
    )
    validate_arm_dir(out_dir, verify_hashes=True)
    print(f"[produce_arm] {arm}: wrote 24 DW + 24 noDW (f={noise_fraction}) to {out_dir} in {wall_s:.2f}s", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Produce a benchmark arm directory.")
    sub = ap.add_subparsers(dest="kind", required=True)

    pm = sub.add_parser("motioncorr")
    pm.add_argument("--arm", required=True)
    pm.add_argument("--out", type=Path, required=True)
    pm.add_argument("--work", type=Path, required=True)
    pm.add_argument("--binary", type=Path, required=True)
    pm.add_argument("--tutorial-dir", type=Path, required=True)
    pm.add_argument("--commit", required=True)
    pm.add_argument("--extra-flag", action="append", default=[])
    pm.add_argument("--gpu", type=int, default=3)
    pm.add_argument("--j", type=int, default=8)
    pm.add_argument("--lock", type=Path, default=Path("/tmp/motioncorr-gpu3-correctness.lock"))

    pn = sub.add_parser("nextgen")
    pn.add_argument("--arm", default="nextgen")
    pn.add_argument("--out", type=Path, required=True)
    pn.add_argument("--nextgen-repo", type=Path, required=True)
    pn.add_argument("--tutorial-dir", type=Path, required=True)
    pn.add_argument("--commit", required=True)
    pn.add_argument("--gpu", type=int, default=3)
    pn.add_argument("--lock", type=Path, default=Path("/tmp/motioncorr-gpu3-correctness.lock"))

    pc = sub.add_parser("noise_control")
    pc.add_argument("--arm", required=True)
    pc.add_argument("--out", type=Path, required=True)
    pc.add_argument("--source-arm", type=Path, required=True)
    pc.add_argument("--fraction", type=float, required=True)

    args = ap.parse_args()
    if args.kind == "motioncorr":
        produce_motioncorr_arm(
            arm=args.arm,
            out_dir=args.out,
            work_dir=args.work,
            binary=args.binary,
            tutorial_dir=args.tutorial_dir,
            commit=args.commit,
            extra_flags=args.extra_flag,
            gpu_index=args.gpu,
            threads=args.j,
            lock_file=args.lock,
        )
    elif args.kind == "nextgen":
        produce_nextgen_arm(
            arm=args.arm,
            out_dir=args.out,
            nextgen_repo=args.nextgen_repo,
            tutorial_dir=args.tutorial_dir,
            commit=args.commit,
            gpu_index=args.gpu,
            lock_file=args.lock,
        )
    elif args.kind == "noise_control":
        produce_noise_control_arm(
            arm=args.arm,
            out_dir=args.out,
            source_arm_dir=args.source_arm,
            noise_fraction=args.fraction,
        )


if __name__ == "__main__":
    main()
