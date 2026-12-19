#!/usr/bin/env python3
"""Head-to-head synthetic truth benchmark: v0.1.0-rc2 CUDA vs nextgen_mc CUDA.

Covers:
1. km_local_noisy (512x512x12, noise_rel=10, 6 hot px) & km_local_realscale (2048x2048x24)
2. 24 diverse 40-frame 4K counting-statistics movies (test-data/generate_realistic_motion.py),
   including outmodel sinusoidal warps, exponential early-jump + radial r^3 ice doming,
   low-dose / low-contrast / pedestal arms, and zero-motion negative controls.
3. Field RMS / P95 / Max error (A) in both frame-0 and centroid gauges.
4. Frequency-resolved signal transfer Re<S,T>/<T,T> and FRC across all 4 bands.
5. 68% / 95% Mahalanobis ellipse calibration of Laplace uncertainty Sigma_u and B_mot(r).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "test-data"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import generate_known_motion_fixture as km_gen
import generate_realistic_motion as rm_gen
import check_realistic_image as img_eval
from motion_field import read_motion_star, read_mrc

from research.nextgen_mc.cuda.wrapper import get_cuda_backend
from research.nextgen_mc.io import MovieData, load_movie
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction


# ---------------------------------------------------------------------------
# Custom out-of-model exponential early-jump + radial r^3 ice-doming motion
# ---------------------------------------------------------------------------
def displacement_exp_r3_doming(r: dict, f: int, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Fast exponential early-jump (tau=0.6 e/A^2) + strong radial r^3 doming + swirl."""
    t = f / float(r["frames"] - 1)
    dose = f * float(r["dose"])
    x, y = np.broadcast_arrays(x, y)
    # Global: very sharp early jump + slower creep
    g = np.array(
        [
            9.5 * (-np.expm1(-dose / 0.8)) + 3.5 * t,
            -6.5 * (-np.expm1(-dose / 1.2)) - 2.5 * t,
        ],
        dtype=np.float64,
    )
    u = x / float(r["nx"]) - 0.5
    v = y / float(r["ny"]) - 0.5
    r2 = u * u + v * v
    rad = np.sqrt(r2 + 1e-12)
    # Radial r^3 doming: displacement vector proportional to r^2 * (u, v) = r^3 * r_hat
    dome_t = (-np.expm1(-dose / 2.5)) + 0.35 * t
    # Plus subtle cubic shear + swirl
    lx = (18.0 * r2 * u - 4.5 * r2 * v + 2.0 * u) * dome_t
    ly = (18.0 * r2 * v + 4.5 * r2 * u - 1.8 * v) * dome_t
    return np.stack((lx + g[0], ly + g[1]), axis=-1)


def inverse_custom(disp_fn, r: dict, f: int, x: np.ndarray, y: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    x, y = np.broadcast_arrays(x, y)
    qx, qy = x.copy(), y.copy()
    for _ in range(32):
        d = disp_fn(r, f, qx, qy)
        ax, ay = x - d[..., 0], y - d[..., 1]
        if max(float(np.max(np.abs(ax - qx))), float(np.max(np.abs(ay - qy)))) < 2e-10:
            qx, qy = ax, ay
            break
        qx, qy = ax, ay
    d = disp_fn(r, f, qx, qy)
    e = max(float(np.max(np.abs(qx + d[..., 0] - x))), float(np.max(np.abs(qy + d[..., 1] - y))))
    if e > 1e-7:
        raise ValueError(f"Custom inverse closure failed: {e}")
    return qx, qy


def ensure_expectation(
    r: dict,
    exp_path: Path,
    disp_fn,
) -> Path:
    """Create or reuse cached noise-free expectation stack."""
    meta_path = exp_path.with_suffix(".json")
    if exp_path.exists() and meta_path.exists():
        return exp_path
    exp_path.parent.mkdir(parents=True, exist_ok=True)
    from scipy.ndimage import map_coordinates

    coeff, margin = rm_gen.scene(r)
    s = r["oversample"]
    tmp_path = exp_path.with_suffix(".tmp.npy")
    movie = np.lib.format.open_memmap(
        tmp_path, mode="w+", dtype="<f4", shape=(r["frames"], r["ny"], r["nx"])
    )
    closure = 0.0
    for f in range(r["frames"]):
        for y0 in range(0, r["ny"], 64):
            y, x = np.mgrid[y0 : min(y0 + 64, r["ny"]), : r["nx"]].astype(float)
            qx, qy = inverse_custom(disp_fn, r, f, x, y)
            d = disp_fn(r, f, qx, qy)
            closure = max(
                closure,
                float(np.max(np.abs(qx + d[..., 0] - x))),
                float(np.max(np.abs(qy + d[..., 1] - y))),
            )
            movie[f, y0 : y0 + len(y)] = 1.0 + map_coordinates(
                coeff, [(qy + margin) * s, (qx + margin) * s], order=3, prefilter=False, mode="mirror"
            )
        movie.flush()
    del movie
    tmp_path.rename(exp_path)
    proof = {"forward_inverse_max_px": closure}
    meta_path.write_text(json.dumps({"recipe": r, "proof": proof}, indent=2) + "\n")
    return exp_path


def materialize_counting_movie(r: dict, exp_path: Path, out_dir: Path) -> Path:
    """Generate a single Poisson counting-statistics MRC movie + input.star."""
    movie_path = out_dir / "movie.mrcs"
    if movie_path.exists() and (out_dir / "input.star").exists():
        return movie_path
    out_dir.mkdir(parents=True, exist_ok=True)
    a = np.load(exp_path, mmap_mode="r", allow_pickle=False)
    rng = np.random.Generator(np.random.PCG64(r["noise_seed"]))
    lo, hi, total, total2, n = float("inf"), -float("inf"), 0.0, 0.0, 0
    with movie_path.open("wb") as fh:
        fh.write(bytes(1024))
        for frame in a:
            c = rng.poisson(frame.astype(np.float64) * r["dose"])
            pixels = (r["pedestal"] + r["scale"] * (c - r["dose"])).astype("<f4")
            pixels.tofile(fh)
            lo = min(lo, float(pixels.min()))
            hi = max(hi, float(pixels.max()))
            total += pixels.sum(dtype=float)
            total2 += np.square(pixels, dtype=float).sum()
            n += pixels.size
        mean = total / n
        fh.seek(0)
        fh.write(
            rm_gen.mrc_header(
                r, lo, hi, mean, float(np.sqrt(max(0.0, total2 / n - mean * mean)))
            )
        )
    (out_dir / "input.star").write_text(
        km_gen.STAR_TEMPLATE.format(
            pixel_size=r["pixel_size"], voltage=300.0, movie="movie.mrcs"
        )
    )
    return movie_path


def field_error_stats(est_applied: np.ndarray, truth_applied: np.ndarray, apix: float) -> Dict[str, float]:
    """Compute RMS, P95, Max 2D Euclidean field error in Angstroms."""
    e = (est_applied - truth_applied) * float(apix)
    mag = np.hypot(e[..., 0], e[..., 1])
    return {
        "rms_A": float(np.sqrt(np.mean(mag * mag))),
        "p95_A": float(np.percentile(mag, 95.0)),
        "max_A": float(np.max(mag)),
    }


def centroid_gauge(field: np.ndarray) -> np.ndarray:
    """Subtract per-position temporal mean so rigid micrograph shift is separated."""
    return field - np.mean(field, axis=0, keepdims=True)


def run_v1_motioncorr(
    binary: Path,
    movie_dir: Path,
    out_dir: Path,
    patch_x: int,
    patch_y: int,
    skip_defect: bool,
    n_frames: int,
) -> Tuple[Path, Path, float]:
    """Run v0.1.0-rc2 CUDA binary on a single movie.star fixture."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(binary),
        "--i", "input.star",
        "--o", str(out_dir),
        "--use_own",
        "--gpu", "0",
        "--j", "8",
        "--patch_x", str(patch_x),
        "--patch_y", str(patch_y),
        "--group_frames", "1",
        "--bin_factor", "1",
        "--seed", "1",
        "--save_noDW",
        "--first_frame_sum", "1",
        "--last_frame_sum", str(n_frames),
        "--skip_logfile",
    ]
    if skip_defect:
        cmd.append("--skip_defect")

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd, cwd=movie_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    elapsed = time.perf_counter() - t0
    (out_dir / "v1_stdout.log").write_text(proc.stdout)
    if proc.returncode != 0:
        raise RuntimeError(f"v1 motioncorr failed (rc={proc.returncode}): {proc.stdout[-800:]}")

    # Find produced .star and .mrc
    stars = sorted(p for p in out_dir.glob("*.star") if p.name != "corrected_micrographs.star")
    mrcs = sorted(p for p in out_dir.glob("*.mrc") if not p.name.endswith("_DW.mrc"))
    if not stars or not mrcs:
        raise RuntimeError(f"Missing v1 outputs in {out_dir}: stars={stars}, mrcs={mrcs}")
    return stars[0], mrcs[0], elapsed


def evaluate_calibration(
    res,
    x: np.ndarray,
    y: np.ndarray,
    truth_forward: np.ndarray,
) -> Dict[str, float]:
    """Check 68% and 95% 2D Mahalanobis ellipse coverage of Laplace Sigma_u (centroid gauge)."""
    # Use dose-weighted centroid gauge for both estimate and truth so global gauge matches exactly!
    w = res.basis.gauge_weights[:, None, None]
    truth_c = truth_forward - np.sum(w * truth_forward, axis=0, keepdims=True)
    est_c = res.basis.eval_field(res.stage2.theta, x, y, gauge="centroid")
    cov = res.basis.point_displacement_covariance(res.stage2.Sigma_theta, x, y, gauge="centroid")

    err = est_c - truth_c  # (N, P, 2)
    # Invert 2x2 covariances vectorized
    a = cov[..., 0, 0] + 1e-12
    b = cov[..., 0, 1]
    d = cov[..., 1, 1] + 1e-12
    det = np.maximum(a * d - b * b, 1e-24)
    ex, ey = err[..., 0], err[..., 1]
    d2 = (d * ex * ex - 2.0 * b * ex * ey + a * ey * ey) / det

    # Theoretical chi^2_2 thresholds: 68.27% -> 2.2957, 95% -> 5.9915
    cov68 = float(np.mean(d2 <= 2.2957489))
    cov95 = float(np.mean(d2 <= 5.9914645))
    pred_rms_px = float(np.sqrt(np.mean(a + d)))
    emp_rms_px = float(np.sqrt(np.mean(ex * ex + ey * ey)))
    return {
        "cov68": cov68,
        "cov95": cov95,
        "median_d2": float(np.median(d2)),
        "mean_d2": float(np.mean(d2)),
        "pred_rms_px": pred_rms_px,
        "emp_rms_px": emp_rms_px,
        "b_mot_mean_A2": float(res.stage2.b_mot_mean),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v1-binary", type=Path, required=True)
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--out-json", type=Path, required=True)
    ap.add_argument("--n-realistic", type=int, default=24)
    args = ap.parse_args()

    cuda_backend = get_cuda_backend(device_id=0)
    print(f"Benchmarking with CUDA backend: {cuda_backend is not None}", flush=True)

    results: Dict[str, object] = {
        "cuda_backend": cuda_backend is not None,
        "known_motion_cases": [],
        "realistic_cases": [],
        "ablation_cases": [],
    }

    # -----------------------------------------------------------------------
    # Part 1: km_local_noisy & km_local_realscale
    # -----------------------------------------------------------------------
    km_dir = args.scratch / "fixtures_km"
    km_dir.mkdir(parents=True, exist_ok=True)
    for case_name in ("km_local_noisy", "km_local_realscale"):
        cfg_km = km_gen.CASES[case_name]
        case_dir = km_dir / case_name
        movie_path = case_dir / f"{case_name}.mrcs"
        star_path = case_dir / "input.star"
        if not movie_path.exists():
            print(f"[KM] Generating {case_name}...", flush=True)
            case_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "test-data" / "generate_known_motion_fixture.py"),
                 "--outdir", str(case_dir), "--case", case_name, "--include-heavy"],
                check=True,
            )
            star_src = case_dir / f"{case_name}.star"
            star_path.write_text(star_src.read_text())

        nx, ny, nf = cfg_km["nx"], cfg_km["ny"], cfg_km["n_frames"]
        apix = km_gen.PIXEL_SIZE
        # Fixed 33x33 interior evaluation lattice
        xs = np.linspace(16, nx - 17, 33)
        ys = np.linspace(16, ny - 17, 33)
        xx, yy = np.meshgrid(xs, ys, indexing="xy")
        xf, yf = xx.ravel(), yy.ravel()
        frames_arr = np.arange(nf, dtype=np.float64)
        truth_fwd = km_gen.injected_motion(frames_arr, xf, yf, nx, ny, nf, cfg_km["local_scale"])
        truth_app = -truth_fwd

        # Run v1
        v1_out = args.scratch / "runs_km" / f"v1_{case_name}"
        if v1_out.exists():
            import shutil
            shutil.rmtree(v1_out)
        v1_star, _, v1_sec = run_v1_motioncorr(
            args.v1_binary, case_dir, v1_out,
            patch_x=cfg_km["patch_x"], patch_y=cfg_km["patch_y"],
            skip_defect=cfg_km["skip_defect"], n_frames=nf,
        )
        v1_model = read_motion_star(v1_star)
        v1_field = v1_model.field(v1_model.frames, xf, yf)  # applied convention (N, P, 2)

        # Run nextgen_mc
        t0 = time.perf_counter()
        movie = load_movie(
            movie_path, pixel_size=apix, voltage=km_gen.VOLTAGE,
            dose_per_frame=km_gen.DOSE_PER_FRAME, skip_defect=cfg_km["skip_defect"],
        )
        ng_cfg = MotionCorrConfig(
            spatial_kind="bspline", temporal_kind="relaxation",
            bspline_grid=4 if nx <= 512 else 5,
            do_dose_weighting=False, use_velocity_blur=False,
            output_gauge="frame0", use_cuda=(cuda_backend is not None),
        )
        ng_res = run_motion_correction(movie, ng_cfg, cuda_backend=cuda_backend)
        ng_wall = time.perf_counter() - t0
        ng_field_f0 = ng_res.eval_field(xf, yf, gauge="frame0", convention="applied")

        row = {
            "case": case_name,
            "shape": [nf, ny, nx],
            "v1": {
                "frame0": field_error_stats(v1_field, truth_app, apix),
                "centroid": field_error_stats(centroid_gauge(v1_field), centroid_gauge(truth_app), apix),
                "wall_sec": v1_sec,
            },
            "nextgen": {
                "frame0": field_error_stats(ng_field_f0, truth_app, apix),
                "centroid": field_error_stats(centroid_gauge(ng_field_f0), centroid_gauge(truth_app), apix),
                "calibration": evaluate_calibration(ng_res, xf, yf, truth_fwd),
                "compute_sec": ng_res.timings_sec["total_compute"],
                "wall_sec": ng_wall,
                "alpha_local": ng_res.stage2.alpha_local,
                "hot_pixels_cleaned": movie.hot_pixel_count,
            },
        }
        results["known_motion_cases"].append(row)
        print(
            f"[KM] {case_name}: v1 RMS={row['v1']['frame0']['rms_A']:.4f} A (c={row['v1']['centroid']['rms_A']:.4f} A) "
            f"vs nextgen RMS={row['nextgen']['frame0']['rms_A']:.4f} A (c={row['nextgen']['centroid']['rms_A']:.4f} A) "
            f"cov68={row['nextgen']['calibration']['cov68']:.3f} cov95={row['nextgen']['calibration']['cov95']:.3f}",
            flush=True,
        )

    # -----------------------------------------------------------------------
    # Part 2: 24 diverse 40-frame 4K realistic counting-statistics movies
    # -----------------------------------------------------------------------
    rm_dir = args.scratch / "fixtures_realistic"
    exp_dir = rm_dir / "expectations"
    exp_dir.mkdir(parents=True, exist_ok=True)

    # Build cached truth scene (shared across all 4096x4096 movies with scene_seed=238267)
    r_base = rm_gen.recipe("dose1", seed=0)
    truth_npy = exp_dir / "truth_scene_4096.npy"
    if truth_npy.exists():
        truth_scene_4096 = np.load(truth_npy)
    else:
        print("[RM] Building 4096x4096 continuous truth scene...", flush=True)
        truth_scene_4096 = img_eval.truth_scene(r_base)
        np.save(truth_npy, truth_scene_4096)

    # Ensure 4 expectation caches: inmodel, outmodel, exp_r3_doming, zero
    exp_inmodel = ensure_expectation(
        rm_gen.recipe("dose1", seed=0), exp_dir / "exp_inmodel_4096x40.npy", rm_gen.displacement
    )
    exp_outmodel = ensure_expectation(
        rm_gen.recipe("outmodel", seed=0), exp_dir / "exp_outmodel_4096x40.npy", rm_gen.displacement
    )
    r_dome = rm_gen.recipe("dose1", seed=0, motion="exp_r3_doming")
    exp_dome = ensure_expectation(
        r_dome, exp_dir / "exp_r3_doming_4096x40.npy", displacement_exp_r3_doming
    )
    r_zero = rm_gen.recipe("dose1", seed=0, control="zero")
    exp_zero = ensure_expectation(
        r_zero, exp_dir / "exp_zero_4096x40.npy", rm_gen.displacement
    )

    # 24-movie diverse census
    census_spec = [
        # (name, recipe_kwargs, exp_path, disp_fn)
        ("dose05-s00", dict(condition="dose05", seed=0), exp_inmodel, rm_gen.displacement),
        ("dose05-s01", dict(condition="dose05", seed=1), exp_inmodel, rm_gen.displacement),
        ("dose05-s02", dict(condition="dose05", seed=2), exp_inmodel, rm_gen.displacement),
        ("dose1-s00", dict(condition="dose1", seed=0), exp_inmodel, rm_gen.displacement),
        ("dose1-s01", dict(condition="dose1", seed=1), exp_inmodel, rm_gen.displacement),
        ("dose1-s02", dict(condition="dose1", seed=2), exp_inmodel, rm_gen.displacement),
        ("dose2-s00", dict(condition="dose2", seed=0), exp_inmodel, rm_gen.displacement),
        ("dose2-s01", dict(condition="dose2", seed=1), exp_inmodel, rm_gen.displacement),
        ("dose4-s00", dict(condition="dose4", seed=0), exp_inmodel, rm_gen.displacement),
        ("dose4-s01", dict(condition="dose4", seed=1), exp_inmodel, rm_gen.displacement),
        ("pedestal0-s00", dict(condition="pedestal0", seed=0), exp_inmodel, rm_gen.displacement),
        ("pedestal32-s00", dict(condition="pedestal32", seed=0), exp_inmodel, rm_gen.displacement),
        ("contrast025-s00", dict(condition="contrast025", seed=0), exp_inmodel, rm_gen.displacement),
        ("contrast025-s01", dict(condition="contrast025", seed=1), exp_inmodel, rm_gen.displacement),
        ("contrast4-s00", dict(condition="contrast4", seed=0), exp_inmodel, rm_gen.displacement),
        ("outmodel-s00", dict(condition="outmodel", seed=0), exp_outmodel, rm_gen.displacement),
        ("outmodel-s01", dict(condition="outmodel", seed=1), exp_outmodel, rm_gen.displacement),
        ("outmodel-s02", dict(condition="outmodel", seed=2), exp_outmodel, rm_gen.displacement),
        ("exp_r3_doming-d1-s00", dict(condition="dose1", seed=10, motion="exp_r3_doming"), exp_dome, displacement_exp_r3_doming),
        ("exp_r3_doming-d1-s01", dict(condition="dose1", seed=11, motion="exp_r3_doming"), exp_dome, displacement_exp_r3_doming),
        ("exp_r3_doming-d1-s02", dict(condition="dose1", seed=12, motion="exp_r3_doming"), exp_dome, displacement_exp_r3_doming),
        ("exp_r3_doming-d05-s00", dict(condition="dose05", seed=13, motion="exp_r3_doming"), exp_dome, displacement_exp_r3_doming),
        ("zero_control-s00", dict(condition="dose1", seed=20, control="zero"), exp_zero, rm_gen.displacement),
        ("zero_control-s01", dict(condition="dose1", seed=21, control="zero"), exp_zero, rm_gen.displacement),
    ][: args.n_realistic]

    # Fixed 129x129 interior lattice matching tools/check_realistic_motion.py
    lx_grid, ly_grid = np.meshgrid(np.linspace(32, 4096 - 33, 129), np.linspace(32, 4096 - 33, 129))
    lx_f, ly_f = lx_grid.ravel(), ly_grid.ravel()
    # Coarser 17x17 lattice for fast Mahalanobis calibration check
    cx_grid, cy_grid = np.meshgrid(np.linspace(64, 4096 - 65, 17), np.linspace(64, 4096 - 65, 17))
    cx_f, cy_f = cx_grid.ravel(), cy_grid.ravel()

    for name, r_kw, exp_path, disp_fn in census_spec:
        cond = r_kw["condition"]
        seed = r_kw["seed"]
        extra = {k: v for k, v in r_kw.items() if k not in ("condition", "seed")}
        r = rm_gen.recipe(cond, seed, **extra)
        apix = r["pixel_size"]

        m_dir = rm_dir / "movies" / name
        movie_path = materialize_counting_movie(r, exp_path, m_dir)

        truth_fwd = np.stack([disp_fn(r, f, lx_f, ly_f) for f in range(r["frames"])])
        truth_app = -truth_fwd
        truth_fwd_cal = np.stack([disp_fn(r, f, cx_f, cy_f) for f in range(r["frames"])])

        # Run v1 CUDA
        v1_out = args.scratch / "runs_realistic" / f"v1_{name}"
        if v1_out.exists():
            import shutil
            shutil.rmtree(v1_out)
        v1_star, v1_mrc, v1_sec = run_v1_motioncorr(
            args.v1_binary, m_dir, v1_out,
            patch_x=5, patch_y=5, skip_defect=True, n_frames=r["frames"],
        )
        v1_model = read_motion_star(v1_star)
        v1_field = v1_model.field(v1_model.frames, lx_f, ly_f)
        v1_img, _ = read_mrc(v1_mrc)
        v1_img_metrics = img_eval.evaluate_sum(r, v1_img[0], truth_scene_4096)

        # Run nextgen_mc CUDA
        t0 = time.perf_counter()
        movie = load_movie(
            movie_path, pixel_size=apix, voltage=300.0,
            dose_per_frame=r["dose"], skip_defect=True,
        )
        ng_cfg = MotionCorrConfig(
            spatial_kind="bspline",
            temporal_kind="relaxation",
            bspline_grid=5,
            do_dose_weighting=False,
            use_velocity_blur=False,
            use_uncertainty_envelope=False,
            output_gauge="frame0",
            use_cuda=(cuda_backend is not None),
        )
        ng_res = run_motion_correction(movie, ng_cfg, cuda_backend=cuda_backend)
        ng_wall = time.perf_counter() - t0
        ng_field_f0 = ng_res.eval_field(lx_f, ly_f, gauge="frame0", convention="applied")
        ng_img_metrics = img_eval.evaluate_sum(r, ng_res.stage3.micrograph_nodw, truth_scene_4096)
        cal = evaluate_calibration(ng_res, cx_f, cy_f, truth_fwd_cal)

        row = {
            "name": name,
            "condition": cond,
            "motion_type": r["control"] or r["motion"],
            "dose": r["dose"],
            "v1": {
                "frame0": field_error_stats(v1_field, truth_app, apix),
                "centroid": field_error_stats(centroid_gauge(v1_field), centroid_gauge(truth_app), apix),
                "transfer_inband": v1_img_metrics["interior"]["transfer_inband"],
                "frc_inband": v1_img_metrics["interior"]["frc_inband"],
                "bands": v1_img_metrics["interior"]["bands"],
                "wall_sec": v1_sec,
            },
            "nextgen": {
                "frame0": field_error_stats(ng_field_f0, truth_app, apix),
                "centroid": field_error_stats(centroid_gauge(ng_field_f0), centroid_gauge(truth_app), apix),
                "transfer_inband": ng_img_metrics["interior"]["transfer_inband"],
                "frc_inband": ng_img_metrics["interior"]["frc_inband"],
                "bands": ng_img_metrics["interior"]["bands"],
                "calibration": cal,
                "compute_sec": ng_res.timings_sec["total_compute"],
                "timings": ng_res.timings_sec,
                "wall_sec": ng_wall,
                "alpha_local": ng_res.stage2.alpha_local,
                "b_mot_mean_A2": ng_res.stage2.b_mot_mean,
            },
        }
        results["realistic_cases"].append(row)
        print(
            f"[RM] {name:22s} | v1 f0={row['v1']['frame0']['rms_A']:.4f}A (T={row['v1']['transfer_inband']:.4f}, {v1_sec:.2f}s) "
            f"| NG f0={row['nextgen']['frame0']['rms_A']:.4f}A c={row['nextgen']['centroid']['rms_A']:.4f}A "
            f"(T={row['nextgen']['transfer_inband']:.4f}, {ng_res.timings_sec['total_compute']:.2f}s) "
            f"| cov68={cal['cov68']:.2f} cov95={cal['cov95']:.2f}",
            flush=True,
        )

        # Clean up large raw .mrcs after evaluation for non-ablation movies to save disk?
        # Scratch has 632 GB free and 24 movies * 2.6 GB = 62 GB (fine!), keep first 3 for ablation.

    # -----------------------------------------------------------------------
    # Part 3: Basis Ablation (relaxation vs bspline_t; bspline vs poly3_radial)
    # -----------------------------------------------------------------------
    for abl_name in ("dose1-s00", "outmodel-s00", "exp_r3_doming-d1-s00"):
        match = [c for c in census_spec if c[0] == abl_name]
        if not match:
            continue
        name, r_kw, exp_path, disp_fn = match[0]
        extra = {k: v for k, v in r_kw.items() if k not in ("condition", "seed")}
        r = rm_gen.recipe(r_kw["condition"], r_kw["seed"], **extra)
        movie = load_movie(
            rm_dir / "movies" / name / "movie.mrcs",
            pixel_size=r["pixel_size"], voltage=300.0, dose_per_frame=r["dose"], skip_defect=True,
        )
        truth_app = -np.stack([disp_fn(r, f, lx_f, ly_f) for f in range(r["frames"])])
        for sp_kind, t_kind in (
            ("bspline", "relaxation"),
            ("bspline", "bspline"),
            ("poly3_radial", "relaxation"),
            ("poly3_radial", "poly3"),
        ):
            cfg_a = MotionCorrConfig(
                spatial_kind=sp_kind, temporal_kind=t_kind, bspline_grid=5,
                do_dose_weighting=False, run_reconstruction=False,
                use_cuda=(cuda_backend is not None),
            )
            res_a = run_motion_correction(movie, cfg_a, cuda_backend=cuda_backend)
            f0 = res_a.eval_field(lx_f, ly_f, gauge="frame0", convention="applied")
            results["ablation_cases"].append(
                {
                    "movie": name,
                    "spatial_kind": sp_kind,
                    "temporal_kind": t_kind,
                    "n_params": res_a.basis.n_params,
                    "frame0": field_error_stats(f0, truth_app, r["pixel_size"]),
                    "centroid": field_error_stats(centroid_gauge(f0), centroid_gauge(truth_app), r["pixel_size"]),
                    "compute_sec": res_a.timings_sec["total_compute"],
                }
            )

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(results, indent=2) + "\n")
    print(f"Wrote synthetic benchmark results to {args.out_json}", flush=True)


if __name__ == "__main__":
    main()
