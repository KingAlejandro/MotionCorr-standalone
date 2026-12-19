#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Regression test for EER background prefetch fallback on CUDA session OOM.

Movie 0 runs on the resident CUDA path and launches background EER prefetch for
Movie 1. Movie 1 arrives with `prefetched_available == true`, then an injected
cudaMalloc OOM fails `movie_session->initialize()`, forcing the
`else if (prefetched_available)` fallback branch. Before the fix, resetting the
prefetched movie left the local `EERRenderer` unread and crashed with
"renderNFrames called before ready". With the fix, Movie 1 re-opens the EER
renderer, completes cleanly on the fallback path, and matches the reference MRC.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "test-data" / "formats"))
import encoders as E  # noqa: E402

STAR_HEAD = (
    "# version 30001\n\ndata_optics\n\nloop_\n"
    "_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n"
    "_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n"
    "_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\n"
    "opticsGroup1 1 1.000 300.0 2.7 0.1\n\n"
    "# version 30001\n\ndata_movies\n\nloop_\n"
    "_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n"
)


def make_eer(path, size, n_groups, group, seed):
    rng = np.random.default_rng(seed)
    fractions = []
    bx = rng.integers(64, size - 64, size=16)
    by = rng.integers(64, size - 64, size=16)
    for f in range(n_groups * group):
        g = f // group
        dx, dy = g, -g
        bg = rng.integers(0, size * size, size=1200, dtype=np.int64)
        bi = rng.integers(0, len(bx), size=1200)
        ox = np.clip(bx[bi] + dx + rng.normal(0, 3.0, size=1200).astype(np.int64), 0, size - 1)
        oy = np.clip(by[bi] + dy + rng.normal(0, 3.0, size=1200).astype(np.int64), 0, size - 1)
        pos = np.unique(np.concatenate([bg, oy * size + ox]))
        sym = rng.integers(0, 16, size=pos.size, dtype=np.int64)
        fractions.append((pos, sym))
    E.write_eer(path, fractions, size, 65000)


def run_mc(binary, workdir, outdir, env_extra=None):
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(binary),
        "--i", "movies.star",
        "--o", str(outdir) + "/",
        "--use_own",
        "--j", "2",
        "--gpu", "0",
        "--seed", "1",
        "--angpix", "1.0",
        "--voltage", "300",
        "--patch_x", "1",
        "--patch_y", "1",
        "--bfactor", "150",
        "--eer_grouping", "10",
        "--eer_upsampling", "1",
        "--skip_logfile",
    ]
    env = os.environ.copy()
    env["MOTIONCORR_MOVIE_PREFETCH"] = "1"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(cmd, cwd=str(workdir), env=env, capture_output=True, text=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve()

    with tempfile.TemporaryDirectory(prefix="mc-eer-pref-fallback-") as tmp:
        root = Path(tmp)
        size = 2048
        make_eer(root / "movie_0.eer", size, n_groups=3, group=10, seed=101)
        make_eer(root / "movie_1.eer", size, n_groups=3, group=10, seed=202)
        (root / "movies.star").write_text(STAR_HEAD + "movie_0.eer 1\nmovie_1.eer 1\n")

        # 1. Reference run with MC_FAULT_TRACE=1 to capture outputs and discover
        #    movie 1's session initialize() cudaMalloc ordinal (d_Isum = size*size*4).
        ref_dir = root / "ref"
        ref = run_mc(binary, root, ref_dir, {"MC_FAULT_TRACE": "1"})
        if ref.returncode != 0:
            raise AssertionError(f"Reference EER run failed ({ref.returncode}):\n{ref.stdout}\n{ref.stderr}")

        sz_isum = size * size * 4
        # Collect all cudaMalloc ordinals allocating exactly sz_isum:
        # Movie 0 allocates d_Isum in initialize() and output sum in reconstruction;
        # Movie 1's first sz_isum allocation (index 2) is its initialize() d_Isum.
        isum_ordinals = [
            int(m.group(1))
            for m in re.finditer(r"cudaMalloc\s+#(\d+)\s+size=(\d+)", ref.stderr)
            if int(m.group(2)) == sz_isum
        ]
        if len(isum_ordinals) < 3:
            raise AssertionError(
                f"Expected at least 3 sz_isum ({sz_isum} B) allocations in trace, found {isum_ordinals}.\n"
                f"STDERR:\n{ref.stderr}"
            )
        movie1_init_ordinal = isum_ordinals[2]

        # 2. Fault-injected run: fail movie 1's CudaMovieSession::initialize()
        #    after movie 0 launched EER prefetch for movie 1.
        flt_dir = root / "flt"
        flt = run_mc(binary, root, flt_dir, {"MC_FAULT_ORDINAL": str(movie1_init_ordinal)})
        combined = flt.stdout + "\n" + flt.stderr
        if flt.returncode != 0:
            raise AssertionError(
                f"EER prefetch fallback failed with rc={flt.returncode} (ordinal={movie1_init_ordinal}):\n{combined}"
            )
        if "renderNFrames called before ready" in combined:
            raise AssertionError(f"EER renderer was left unread on fallback:\n{combined}")

        log1 = (flt_dir / "movie_1.log").read_text() if (flt_dir / "movie_1.log").exists() else combined
        if "Failed to initialize CUDA movie session, falling back to streaming pipeline" not in log1:
            raise AssertionError(
                f"Did not observe session initialize() fallback on movie_1 (ordinal={movie1_init_ordinal}):\n{log1}"
            )

        for name in ("movie_0.mrc", "movie_1.mrc"):
            a = np.frombuffer((ref_dir / name).read_bytes(), dtype="<f4", offset=1024)
            b = np.frombuffer((flt_dir / name).read_bytes(), dtype="<f4", offset=1024)
            max_abs = float(np.abs(a - b).max())
            if max_abs > 1e-4:
                raise AssertionError(f"{name}: fallback output diverged from reference (max_abs={max_abs:.3e})")

        print(f"PASS: EER prefetch fallback succeeded at ordinal {movie1_init_ordinal}, both MRCs match reference")


if __name__ == "__main__":
    main()
