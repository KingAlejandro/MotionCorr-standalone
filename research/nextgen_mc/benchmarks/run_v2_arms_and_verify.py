#!/usr/bin/env python3
"""End-to-end v2 engine verification, attribution arms (evalRefine format),
fixed-pose 3D LOMO screen, and RELION 5 output validation.

Subcommands:
  known-motion  Rerun #317's 26-fixture known-motion suite (incl. exp_r3_doming-d05)
                and compare against trackD v1 and #317 results.
  arms          Generate the 5 new attribution arm directories directly in
                <eval_refine>/arms/eng_*/ using evalRefine's schema_version=1
                provenance.json and validate_arm_dir(verify_hashes=True).
                Saves RELION motion STARs + corrected_micrographs.star under
                <scratch>/relion_star/<arm>/.
  screen        Screen the 5 new arms + existing arms/nextgen with #317's
                fixed-pose 6-parameter smooth origin-registered RELION 5.0 3D
                + 24-fold LOMO jackknife vs v1. (Screen only, not re-refinement.)
  check-relion  Validate generated MRCs, motion STARs, and corrected_micrographs.star
                with RELION 5 tools (relion_star_handler, ctffind, relion_motion_refine).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy.ndimage import map_coordinates

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(REPO_ROOT / "test-data"))

import check_realistic_image as img_eval  # noqa: E402
import generate_known_motion_fixture as km_gen  # noqa: E402
import generate_realistic_motion as rm_gen  # noqa: E402
from motion_field import read_motion_star  # noqa: E402
from research.nextgen_mc.attribution import (  # noqa: E402
    _eval_field_on_grid,
    reconstruct_v1_field_ng_warp,
)
from research.nextgen_mc.benchmarks.bench_known_motion import (  # noqa: E402
    centroid_gauge,
    displacement_exp_r3_doming,
    field_error_stats,
)
from research.nextgen_mc.benchmarks.bench_tutorial_24 import TUTORIAL_DIR  # noqa: E402
from research.nextgen_mc.benchmarks.finish_tutorial_and_relion3d import (  # noqa: E402
    RELION_BIN_DIR,
    _container_env,
)
from research.nextgen_mc.benchmarks.run_final_speed_and_3d_lomo import (  # noqa: E402
    compute_paired_lomo_jackknife,
    eval_origin_registered_arm,
)
from research.nextgen_mc.cuda.wrapper import get_cuda_backend  # noqa: E402
from research.nextgen_mc.gain_refinement import build_loo_refined_gains  # noqa: E402
from research.nextgen_mc.io import load_movie, parse_movies_star, write_mrc_2d  # noqa: E402
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction  # noqa: E402
from research.nextgen_mc.relion_io import (  # noqa: E402
    compute_accum_motion_angstrom,
    write_corrected_micrographs_star,
    write_relion_motion_star,
)
from research.nextgen_mc.stage1_weights import (  # noqa: E402
    equivalent_300kv_doses,
    grant_grigorieff_amp,
)


ENG_ARM_NAMES = (
    "eng_ngfield_bilinear",
    "eng_ngfield_cubic",
    "eng_v1field_ngwarp",
    "eng_ng_defects",
    "eng_ng_defects_gain",
)

SCREEN_ARM_NAMES = (
    "nextgen",
    "eng_ngfield_bilinear",
    "eng_ngfield_cubic",
    "eng_v1field_ngwarp",
    "eng_ng_defects",
    "eng_ng_defects_gain",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gpu_uuid(visible_index: int = 0) -> str:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"],
        text=True,
    )
    uuids = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if visible_index < len(uuids):
        return uuids[visible_index]
    return uuids[0] if uuids else "unknown"


def _load_refine_common(eval_refine: Path):
    tools_dir = str(eval_refine / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from mceval.refine import common as refine_common

    return refine_common


def _spatial_warp_threaded(
    frames: np.ndarray,
    basis,
    theta: np.ndarray,
    pixel_size: float,
    voltage: float,
    dose_per_frame: float,
    interp: str,
    gauge: str = "frame0",
    max_workers: int = 12,
) -> Tuple[np.ndarray, np.ndarray]:
    """Fast multithreaded v1-style global FFT + real-space bilinear/cubic warp."""
    n_frames, ny, nx = frames.shape
    order = 1 if interp == "bilinear" else 3
    u_g, u_loc_grid, _ = _eval_field_on_grid(
        basis, theta, nx=nx, ny=ny, gauge=gauge, grid_n=65
    )
    gy, gx = u_loc_grid.shape[1], u_loc_grid.shape[2]
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
    doses_300 = equivalent_300kv_doses(
        n_frames, dose_per_frame, voltage, pre_exposure=0.0, midpoint=False
    )
    H_dose = grant_grigorieff_amp(k_inv_ang, doses_300).astype(np.float64)
    dw_norm = np.sqrt(float(n_frames)) / np.sqrt(np.sum(H_dose * H_dose, axis=0) + 1e-12)

    row_f = np.linspace(0.0, float(gy - 1), ny, dtype=np.float64)
    col_f = np.linspace(0.0, float(gx - 1), nx, dtype=np.float64)
    iy0 = np.clip(np.floor(row_f).astype(np.int32), 0, max(0, gy - 2))
    ix0 = np.clip(np.floor(col_f).astype(np.int32), 0, max(0, gx - 2))
    wy = (row_f - iy0).astype(np.float32)
    wx = (col_f - ix0).astype(np.float32)
    base_y = np.arange(ny, dtype=np.float32)[:, None]
    base_x = np.arange(nx, dtype=np.float32)[None, :]

    def _one_frame(t: int) -> Tuple[np.ndarray, np.ndarray]:
        ft = np.fft.rfft2(frames[t].astype(np.float64))
        ph_x = 2.0 * np.pi * kx * u_g[t, 0]
        ph_y = 2.0 * np.pi * ky * u_g[t, 1]
        mx = np.exp(1j * ph_x)
        if nx % 2 == 0:
            mx[:, -1] = np.cos(np.pi * u_g[t, 0])
        my = np.exp(1j * ph_y)
        if ny % 2 == 0:
            my[ny // 2, :] = np.cos(np.pi * u_g[t, 1])
        f_sh = ft * (my * mx)
        img_nodw = np.fft.irfft2(f_sh, s=(ny, nx)).astype(np.float32)
        img_dw = np.fft.irfft2(f_sh * (H_dose[t] * dw_norm), s=(ny, nx)).astype(np.float32)

        ux_g = u_loc_grid[t, :, :, 0].astype(np.float32)
        uy_g = u_loc_grid[t, :, :, 1].astype(np.float32)
        ux_row = ux_g[:, ix0] * (1.0 - wx)[None, :] + ux_g[:, np.minimum(ix0 + 1, gx - 1)] * wx[None, :]
        uy_row = uy_g[:, ix0] * (1.0 - wx)[None, :] + uy_g[:, np.minimum(ix0 + 1, gx - 1)] * wx[None, :]
        ux_full = ux_row[iy0, :] * (1.0 - wy)[:, None] + ux_row[np.minimum(iy0 + 1, gy - 1), :] * wy[:, None]
        uy_full = uy_row[iy0, :] * (1.0 - wy)[:, None] + uy_row[np.minimum(iy0 + 1, gy - 1), :] * wy[:, None]

        coords = np.empty((2, ny, nx), dtype=np.float32)
        coords[0] = base_y + uy_full
        coords[1] = base_x + ux_full
        w_nd = map_coordinates(img_nodw, coords, order=order, mode="nearest", prefilter=(order == 3))
        w_dw = map_coordinates(img_dw, coords, order=order, mode="nearest", prefilter=(order == 3))
        return w_nd, w_dw

    acc_nodw = np.zeros((ny, nx), dtype=np.float64)
    acc_dw = np.zeros((ny, nx), dtype=np.float64)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for w_nd, w_dw in ex.map(_one_frame, range(n_frames)):
            acc_nodw += w_nd
            acc_dw += w_dw
    return acc_dw.astype(np.float32), acc_nodw.astype(np.float32)


def cmd_known_motion(args: argparse.Namespace) -> None:
    trackd = args.trackd
    out_json = args.scratch / "known_motion_v2_results.json"
    prev = json.loads((trackd / "known_motion_results.json").read_text())
    backend = get_cuda_backend(0)
    if backend is None:
        raise RuntimeError("CUDA backend not found")

    prev_km = {r["case"]: r for r in prev["known_motion_cases"]}
    prev_rm = {r["name"]: r for r in prev["realistic_cases"]}

    print("=== 1. Existing test-data/known_motion Fixtures ===", flush=True)
    km_cases = []
    for case_name in ("km_local_noisy", "km_local_realscale"):
        cfg_km = km_gen.CASES[case_name]
        movie_p = trackd / "fixtures_km" / case_name / f"{case_name}.mrcs"
        nx, ny, nf = cfg_km["nx"], cfg_km["ny"], cfg_km["n_frames"]
        apix = km_gen.PIXEL_SIZE
        xs = np.linspace(16, nx - 17, 33)
        ys = np.linspace(16, ny - 17, 33)
        xx, yy = np.meshgrid(xs, ys, indexing="xy")
        xf, yf = xx.ravel(), yy.ravel()
        frames_arr = np.arange(nf, dtype=np.float64)
        truth_fwd = km_gen.injected_motion(frames_arr, xf, yf, nx, ny, nf, cfg_km["local_scale"])
        truth_app = -truth_fwd

        movie = load_movie(
            movie_p, pixel_size=apix, voltage=km_gen.VOLTAGE,
            dose_per_frame=km_gen.DOSE_PER_FRAME, skip_defect=cfg_km["skip_defect"],
        )
        cfg = MotionCorrConfig(
            spatial_kind="bspline",
            temporal_kind="relaxation",
            bspline_grid=4 if nx <= 512 else 5,
            do_dose_weighting=False,
            use_velocity_blur=False,
            use_uncertainty_envelope=False,
            use_dose_envelope_in_align=False,
            remove_fixed_pattern=True,
            defect_mode="none" if cfg_km["skip_defect"] else "mask_inpaint",
            output_gauge="frame0",
            max_iters=80,
            max_iters_per_outer=32,
            tol_step_px=1e-4,
            tol_rel_obj=1e-7,
            use_cuda=True,
        )
        res = run_motion_correction(movie, cfg, cuda_backend=backend)
        ng_f0 = res.eval_field(xf, yf, gauge="frame0", convention="applied")
        f0 = field_error_stats(ng_f0, truth_app, apix)
        cent = field_error_stats(centroid_gauge(ng_f0), centroid_gauge(truth_app), apix)
        pr = prev_km[case_name]
        rec = {
            "case": case_name,
            "v1_f0_rms_A": pr["v1"]["frame0"]["rms_A"],
            "v1_centroid_rms_A": pr["v1"]["centroid"]["rms_A"],
            "ng317_f0_rms_A": pr["nextgen"]["frame0"]["rms_A"],
            "ng317_centroid_rms_A": pr["nextgen"]["centroid"]["rms_A"],
            "v2_f0": f0,
            "v2_centroid": cent,
            "stage2_iters": res.stage2.n_iters,
            "stage2_converged": res.stage2.converged,
            "stage2_stop_reason": res.stage2.stop_reason,
            "stage2_final_step_px": res.stage2.final_step_px,
            "defect_counts": {
                "all_zero": movie.dead_pixel_count,
                "hot_cold": movie.hot_pixel_count,
            },
            "compute_sec": res.timings_sec["total_compute"],
            "stage2_sec": res.timings_sec["stage2_solver"],
        }
        km_cases.append(rec)
        print(
            f"  {case_name:20s}: v1={rec['v1_f0_rms_A']:.4f}A ng317={rec['ng317_f0_rms_A']:.4f}A "
            f"v2={f0['rms_A']:.4f}A (c={cent['rms_A']:.4f}A) "
            f"iters={res.stage2.n_iters:2d} conv={res.stage2.converged}({res.stage2.stop_reason}) "
            f"t={rec['compute_sec']:.2f}s",
            flush=True,
        )

    print("\n=== 2. 24 Realistic 4Kx40 Fixtures ===", flush=True)
    truth_scene_4096 = np.load(trackd / "fixtures_realistic/expectations/truth_scene_4096.npy")
    census_spec = [
        ("dose05-s00", dict(condition="dose05", seed=0), rm_gen.displacement),
        ("dose05-s01", dict(condition="dose05", seed=1), rm_gen.displacement),
        ("dose05-s02", dict(condition="dose05", seed=2), rm_gen.displacement),
        ("dose1-s00", dict(condition="dose1", seed=0), rm_gen.displacement),
        ("dose1-s01", dict(condition="dose1", seed=1), rm_gen.displacement),
        ("dose1-s02", dict(condition="dose1", seed=2), rm_gen.displacement),
        ("dose2-s00", dict(condition="dose2", seed=0), rm_gen.displacement),
        ("dose2-s01", dict(condition="dose2", seed=1), rm_gen.displacement),
        ("dose4-s00", dict(condition="dose4", seed=0), rm_gen.displacement),
        ("dose4-s01", dict(condition="dose4", seed=1), rm_gen.displacement),
        ("pedestal0-s00", dict(condition="pedestal0", seed=0), rm_gen.displacement),
        ("pedestal32-s00", dict(condition="pedestal32", seed=0), rm_gen.displacement),
        ("contrast025-s00", dict(condition="contrast025", seed=0), rm_gen.displacement),
        ("contrast025-s01", dict(condition="contrast025", seed=1), rm_gen.displacement),
        ("contrast4-s00", dict(condition="contrast4", seed=0), rm_gen.displacement),
        ("outmodel-s00", dict(condition="outmodel", seed=0), rm_gen.displacement),
        ("outmodel-s01", dict(condition="outmodel", seed=1), rm_gen.displacement),
        ("outmodel-s02", dict(condition="outmodel", seed=2), rm_gen.displacement),
        ("exp_r3_doming-d1-s00", dict(condition="dose1", seed=10, motion="exp_r3_doming"), displacement_exp_r3_doming),
        ("exp_r3_doming-d1-s01", dict(condition="dose1", seed=11, motion="exp_r3_doming"), displacement_exp_r3_doming),
        ("exp_r3_doming-d1-s02", dict(condition="dose1", seed=12, motion="exp_r3_doming"), displacement_exp_r3_doming),
        ("exp_r3_doming-d05-s00", dict(condition="dose05", seed=13, motion="exp_r3_doming"), displacement_exp_r3_doming),
        ("zero_control-s00", dict(condition="dose1", seed=20, control="zero"), rm_gen.displacement),
        ("zero_control-s01", dict(condition="dose1", seed=21, control="zero"), rm_gen.displacement),
    ]
    lx_grid, ly_grid = np.meshgrid(np.linspace(32, 4096 - 33, 129), np.linspace(32, 4096 - 33, 129))
    lx_f, ly_f = lx_grid.ravel(), ly_grid.ravel()

    cfg_rm = MotionCorrConfig(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        do_dose_weighting=False,
        use_velocity_blur=False,
        use_uncertainty_envelope=False,
        use_dose_envelope_in_align=False,
        remove_fixed_pattern=True,
        defect_mode="mask_inpaint",
        output_gauge="frame0",
        max_iters=80,
        max_iters_per_outer=32,
        tol_step_px=1e-4,
        tol_rel_obj=1e-7,
        use_cuda=True,
    )

    real_cases = []
    wins = 0
    for name, r_kw, disp_fn in census_spec:
        extra = {k: v for k, v in r_kw.items() if k not in ("condition", "seed")}
        r = rm_gen.recipe(r_kw["condition"], r_kw["seed"], **extra)
        apix = r["pixel_size"]
        movie_p = trackd / "fixtures_realistic" / "movies" / name / "movie.mrcs"
        truth_app = -np.stack([disp_fn(r, f, lx_f, ly_f) for f in range(r["frames"])])

        movie = load_movie(movie_p, pixel_size=apix, voltage=300.0, dose_per_frame=r["dose"], skip_defect=True)
        res = run_motion_correction(movie, cfg_rm, cuda_backend=backend)
        ng_f0 = res.eval_field(lx_f, ly_f, gauge="frame0", convention="applied")
        f0 = field_error_stats(ng_f0, truth_app, apix)
        cent = field_error_stats(centroid_gauge(ng_f0), centroid_gauge(truth_app), apix)
        im = img_eval.evaluate_sum(r, res.stage3.micrograph_nodw, truth_scene_4096)

        pr = prev_rm[name]
        v1_rms = pr["v1"]["frame0"]["rms_A"]
        ng317_rms = pr["nextgen"]["frame0"]["rms_A"]
        if f0["rms_A"] < v1_rms:
            wins += 1
        rec = {
            "name": name,
            "condition": r_kw["condition"],
            "motion_type": r["control"] or r["motion"],
            "dose": r["dose"],
            "v1_f0_rms_A": v1_rms,
            "v1_centroid_rms_A": pr["v1"]["centroid"]["rms_A"],
            "ng317_f0_rms_A": ng317_rms,
            "ng317_centroid_rms_A": pr["nextgen"]["centroid"]["rms_A"],
            "v2_f0": f0,
            "v2_centroid": cent,
            "v2_transfer_inband": im["interior"]["transfer_inband"],
            "v2_frc_inband": im["interior"]["frc_inband"],
            "v2_T_hi": im["interior"]["bands"][-1]["transfer"] if im["interior"].get("bands") else None,
            "stage2_iters": res.stage2.n_iters,
            "stage2_converged": res.stage2.converged,
            "stage2_stop_reason": res.stage2.stop_reason,
            "stage2_final_step_px": res.stage2.final_step_px,
            "compute_sec": res.timings_sec["total_compute"],
            "stage2_sec": res.timings_sec["stage2_solver"],
        }
        real_cases.append(rec)
        print(
            f"  {name:24s}: v1={v1_rms:.4f} ng317={ng317_rms:.4f} v2={f0['rms_A']:.4f} "
            f"(c={cent['rms_A']:.4f} max={f0['max_A']:.4f}) T={rec['v2_transfer_inband']:.4f} "
            f"iters={res.stage2.n_iters:2d} conv={str(res.stage2.converged):5s}({res.stage2.stop_reason}) "
            f"t={rec['compute_sec']:.2f}s (s2={rec['stage2_sec']:.2f}s)",
            flush=True,
        )

    km_wins = sum(1 for r in km_cases if r["v2_f0"]["rms_A"] < r["v1_f0_rms_A"])
    print(f"\nTotal wins vs v1: {km_wins + wins}/26 (KM {km_wins}/2, RM {wins}/24)", flush=True)
    out_json.write_text(json.dumps({"km_cases": km_cases, "realistic_cases": real_cases}, indent=2) + "\n")
    print(f"Wrote {out_json}", flush=True)


def cmd_arms(args: argparse.Namespace) -> None:
    commit = args.commit
    eval_refine = args.eval_refine
    refine_common = _load_refine_common(eval_refine)
    arms_root = eval_refine / "arms"
    star_root = args.scratch / "relion_star"
    v1_star_root = eval_refine / "work" / "v1" / "MotionCorr" / "Movies"
    backend = get_cuda_backend(0)
    if backend is None:
        raise RuntimeError("CUDA backend not found")

    lib_path = REPO_ROOT / "research/nextgen_mc/cuda/libnextgen_mc_cuda.so"
    lib_sha = refine_common.sha256_file(lib_path)
    gpu_uuid = _gpu_uuid(0)
    host = socket.gethostname()

    optics, movie_paths = parse_movies_star(TUTORIAL_DIR / "movies.star")
    gain_path = TUTORIAL_DIR / "Movies" / "gain.mrc"
    apix = float(optics["pixel_size"])
    voltage = float(optics["voltage"])
    cs = float(optics.get("cs", 1.4))
    amp_c = float(optics.get("amplitude_contrast", 0.1))
    dose = 1.277

    selected = list(args.arms) if args.arms else list(ENG_ARM_NAMES)

    # 1. Build strictly LOO refined gains if eng_ng_defects_gain is requested.
    loo_map: Dict[str, Path] = {}
    loo_report: Dict[str, object] = {}
    if "eng_ng_defects_gain" in selected:
        loo_dir = args.scratch / "loo_gains"
        if (loo_dir / "loo_gain_report.json").exists():
            loo_report = json.loads((loo_dir / "loo_gain_report.json").read_text())
            loo_map = {k: Path(v["gain_file"]) for k, v in loo_report["folds"].items()}
            print(f"Reusing existing LOO gains in {loo_dir}", flush=True)
        else:
            print("=== Building strictly LOO refined gains (tools/refine_gain.py) ===", flush=True)
            loo_map, loo_report = build_loo_refined_gains(
                movie_paths=movie_paths,
                gain_path=gain_path,
                out_dir=loo_dir,
                sums_dir=loo_dir / "sums",
            )
            print(f"LOO 2-fold CV: {json.dumps(loo_report['cv_2fold'])}", flush=True)

    for arm in selected:
        (arms_root / arm).mkdir(parents=True, exist_ok=True)
    star_root.mkdir(parents=True, exist_ok=True)

    cfg_base = dict(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        use_dose_envelope_in_align=True,
        remove_fixed_pattern=True,
        do_dose_weighting=True,
        use_velocity_blur=False,
        use_uncertainty_envelope=False,
        output_gauge="frame0",
        max_iters=80,
        max_iters_per_outer=32,
        tol_step_px=1e-4,
        tol_rel_obj=1e-7,
        use_cuda=True,
    )

    arm_exit: Dict[str, Dict[str, int]] = {a: {} for a in selected}
    arm_wall: Dict[str, float] = {a: 0.0 for a in selected}
    arm_extra: Dict[str, Dict[str, object]] = {a: {"per_movie": {}} for a in selected}
    star_entries: Dict[str, List[Dict[str, object]]] = {"eng_ng_defects": [], "eng_ng_defects_gain": []}

    def _find_v1_star(stem: str) -> Path:
        p1 = v1_star_root / f"{stem}.star"
        if p1.is_file():
            return p1
        p2 = (
            args.trackd
            / "tutorial_24"
            / "v1"
            / stem
            / "mc_out"
            / "home"
            / "alex"
            / "MotionCorr-standalone"
            / "relion30_tutorial"
            / "Movies"
            / f"{stem}.star"
        )
        if p2.is_file():
            return p2
        raise FileNotFoundError(f"v1 motion STAR not found for {stem}: checked {p1} and {p2}")

    def _pair_done(arm_name: str, stem: str) -> bool:
        ad = arms_root / arm_name
        dw = ad / f"{stem}.mrc"
        nd = ad / f"{stem}_noDW.mrc"
        return dw.is_file() and nd.is_file() and dw.stat().st_size > 1024 and nd.stat().st_size > 1024

    if "eng_v1field_ngwarp" in selected:
        for mp in movie_paths:
            _find_v1_star(mp.stem)
        print(f"Verified all {len(movie_paths)} v1 STAR files exist", flush=True)

    for idx, mpath in enumerate(movie_paths):
        stem = mpath.stem
        need_bil = "eng_ngfield_bilinear" in selected and not _pair_done("eng_ngfield_bilinear", stem)
        need_cub = "eng_ngfield_cubic" in selected and not _pair_done("eng_ngfield_cubic", stem)
        need_v1w = "eng_v1field_ngwarp" in selected and not _pair_done("eng_v1field_ngwarp", stem)
        need_def = "eng_ng_defects" in selected and not _pair_done("eng_ng_defects", stem)
        need_dg = "eng_ng_defects_gain" in selected and not _pair_done("eng_ng_defects_gain", stem)

        # Ensure exit_codes populated for already-completed resumed movies.
        for aname, needed in (
            ("eng_ngfield_bilinear", need_bil),
            ("eng_ngfield_cubic", need_cub),
            ("eng_v1field_ngwarp", need_v1w),
            ("eng_ng_defects", need_def),
            ("eng_ng_defects_gain", need_dg),
        ):
            if aname in selected and not needed:
                arm_exit[aname][stem] = 0

        if not (need_bil or need_cub or need_v1w or need_def or need_dg):
            print(f"[{idx + 1:2d}/{len(movie_paths)}] {stem} (all done, skipping)", flush=True)
            continue

        print(f"[{idx + 1:2d}/{len(movie_paths)}] {stem}", flush=True)

        if need_bil or need_cub or need_v1w:
            movie_raw = load_movie(
                mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
                dose_per_frame=dose, skip_defect=True,
            )
            if need_bil or need_cub:
                t0 = time.perf_counter()
                cfg_a = MotionCorrConfig(**cfg_base, defect_mode="none", run_reconstruction=False)
                res_a = run_motion_correction(movie_raw, cfg_a, cuda_backend=backend)
                t_fit = time.perf_counter() - t0

                if need_bil:
                    t1 = time.perf_counter()
                    dw_b, nd_b = _spatial_warp_threaded(
                        movie_raw.frames, res_a.basis, res_a.stage2.theta,
                        pixel_size=apix, voltage=voltage, dose_per_frame=dose,
                        interp="bilinear", gauge="frame0",
                    )
                    write_mrc_2d(arms_root / "eng_ngfield_bilinear" / f"{stem}.mrc", dw_b, pixel_size=apix)
                    write_mrc_2d(arms_root / "eng_ngfield_bilinear" / f"{stem}_noDW.mrc", nd_b, pixel_size=apix)
                    arm_wall["eng_ngfield_bilinear"] += t_fit + (time.perf_counter() - t1)
                    arm_exit["eng_ngfield_bilinear"][stem] = 0
                    arm_extra["eng_ngfield_bilinear"]["per_movie"][stem] = {
                        "stage2_iters": res_a.stage2.n_iters,
                        "stage2_converged": res_a.stage2.converged,
                        "stage2_stop_reason": res_a.stage2.stop_reason,
                    }

                if need_cub:
                    t1 = time.perf_counter()
                    dw_c, nd_c = _spatial_warp_threaded(
                        movie_raw.frames, res_a.basis, res_a.stage2.theta,
                        pixel_size=apix, voltage=voltage, dose_per_frame=dose,
                        interp="cubic", gauge="frame0",
                    )
                    write_mrc_2d(arms_root / "eng_ngfield_cubic" / f"{stem}.mrc", dw_c, pixel_size=apix)
                    write_mrc_2d(arms_root / "eng_ngfield_cubic" / f"{stem}_noDW.mrc", nd_c, pixel_size=apix)
                    arm_wall["eng_ngfield_cubic"] += t_fit + (time.perf_counter() - t1)
                    arm_exit["eng_ngfield_cubic"][stem] = 0
                    arm_extra["eng_ngfield_cubic"]["per_movie"][stem] = {
                        "stage2_iters": res_a.stage2.n_iters,
                        "stage2_converged": res_a.stage2.converged,
                        "stage2_stop_reason": res_a.stage2.stop_reason,
                    }

            if need_v1w:
                t1 = time.perf_counter()
                v1_star_p = _find_v1_star(stem)
                v1_star = read_motion_star(v1_star_p)
                s3_v1 = reconstruct_v1_field_ng_warp(
                    frames=movie_raw.frames, star=v1_star,
                    pixel_size=apix, voltage=voltage, dose_per_frame=dose,
                    gauge="frame0", cuda_backend=backend,
                )
                write_mrc_2d(arms_root / "eng_v1field_ngwarp" / f"{stem}.mrc", s3_v1.micrograph_dw, pixel_size=apix)
                write_mrc_2d(arms_root / "eng_v1field_ngwarp" / f"{stem}_noDW.mrc", s3_v1.micrograph_nodw, pixel_size=apix)
                arm_wall["eng_v1field_ngwarp"] += time.perf_counter() - t1
                arm_exit["eng_v1field_ngwarp"][stem] = 0
                arm_extra["eng_v1field_ngwarp"]["per_movie"][stem] = {"v1_star": str(v1_star_p)}
            del movie_raw

        for arm_name, use_loo, do_it in (
            ("eng_ng_defects", False, need_def),
            ("eng_ng_defects_gain", True, need_dg),
        ):
            if not do_it:
                continue
            t1 = time.perf_counter()
            eff_gain = loo_map[stem] if use_loo else gain_path
            mv = load_movie(
                mpath, gain_path=eff_gain, pixel_size=apix, voltage=voltage,
                dose_per_frame=dose, skip_defect=False,
            )
            cfg = MotionCorrConfig(**cfg_base, defect_mode="mask_inpaint")
            res = run_motion_correction(mv, cfg, cuda_backend=backend)
            ad = arms_root / arm_name
            dw_p = ad / f"{stem}.mrc"
            nd_p = ad / f"{stem}_noDW.mrc"
            write_mrc_2d(dw_p, res.stage3.micrograph_dw, pixel_size=apix)
            write_mrc_2d(nd_p, res.stage3.micrograph_nodw, pixel_size=apix)

            sd = star_root / arm_name
            sd.mkdir(parents=True, exist_ok=True)
            st_p = sd / f"{stem}.star"
            fit = write_relion_motion_star(
                out_path=st_p, movie_path=mpath, basis=res.basis, theta=res.stage2.theta,
                pixel_size=apix, voltage=voltage, dose_per_frame=dose, gain_path=eff_gain,
                gauge="frame0",
            )
            tot_A, early_A, late_A = compute_accum_motion_angstrom(
                fit.global_shift_x, fit.global_shift_y, apix, dose
            )
            star_entries[arm_name].append({
                "micrograph_nodw": str(nd_p),
                "micrograph_dw": str(dw_p),
                "metadata_star": str(st_p),
                "accum_total_A": tot_A,
                "accum_early_A": early_A,
                "accum_late_A": late_A,
            })
            arm_wall[arm_name] += time.perf_counter() - t1
            arm_exit[arm_name][stem] = 0
            arm_extra[arm_name]["per_movie"][stem] = {
                "gain_used": str(eff_gain),
                "defect_counts": {
                    "gain_zero": mv.gain_zero_count,
                    "all_zero": mv.dead_pixel_count,
                    "hot_cold": mv.hot_pixel_count,
                },
                "stage2_iters": res.stage2.n_iters,
                "stage2_converged": res.stage2.converged,
                "stage2_stop_reason": res.stage2.stop_reason,
                "poly_fit_rms_px": fit.rms_residual_px,
                "poly_fit_rms_A": fit.rms_residual_A,
                "poly_fit_max_px": fit.max_residual_px,
            }
            del mv

    for arm_name in ("eng_ng_defects", "eng_ng_defects_gain"):
        if arm_name in selected and star_entries[arm_name]:
            write_corrected_micrographs_star(
                star_root / arm_name / "corrected_micrographs.star",
                star_entries[arm_name],
                pixel_size=apix, voltage=voltage, cs=cs, amplitude_contrast=amp_c,
            )

    descriptions = {
        "eng_ngfield_bilinear": (
            "nextgen_mc_f0_pure_field_bilinear_warp",
            "nextgen_mc f0_pure bspline=5 relaxation gauge=frame0 defect_mode=none + Fourier global shift + scipy order=1 bilinear local warp",
        ),
        "eng_ngfield_cubic": (
            "nextgen_mc_f0_pure_field_cubic_warp",
            "nextgen_mc f0_pure bspline=5 relaxation gauge=frame0 defect_mode=none + Fourier global shift + scipy order=3 cubic B-spline local warp",
        ),
        "eng_v1field_ngwarp": (
            "v1_star_field_nextgen_stage3_f0_pure_warp",
            "v1 (031ccc93) STAR ThirdOrderPolynomialModel field + nextgen_mc Stage 3 f0_pure Fourier-exact tiled warp gauge=frame0",
        ),
        "eng_ng_defects": (
            "nextgen_mc_v2_f0_pure_defects",
            "nextgen_mc v2 f0_pure bspline=5 relaxation gauge=frame0 defect_mode=mask_inpaint raw gain.mrc",
        ),
        "eng_ng_defects_gain": (
            "nextgen_mc_v2_f0_pure_defects_loo_gain",
            "nextgen_mc v2 f0_pure bspline=5 relaxation gauge=frame0 defect_mode=mask_inpaint LOO empirical-Bayes refined gain (tools/refine_gain.py)",
        ),
    }

    for arm in selected:
        eng_name, cmd_desc = descriptions[arm]
        meta = {
            "arm": arm,
            "engine": eng_name,
            "commit": commit,
            "binary_path": str(lib_path),
            "binary_sha256": lib_sha,
            "command": cmd_desc,
            "exit_codes": arm_exit[arm],
            "wall_s": round(arm_wall[arm], 3),
            "gpu_uuid": gpu_uuid,
            "host": host,
            "created_utc": _utc_now(),
            "details": arm_extra[arm],
        }
        if arm == "eng_ng_defects_gain":
            meta["loo_gain_cv_2fold"] = loo_report.get("cv_2fold")
        prov_p = refine_common.write_provenance(arms_root / arm, meta)
        refine_common.validate_arm_dir(arms_root / arm, verify_hashes=True)
        print(f"VALIDATED {arms_root / arm} ({prov_p.name}, wall={arm_wall[arm]:.1f}s)", flush=True)


def cmd_screen(args: argparse.Namespace) -> None:
    """Fixed-pose 6-param smooth origin-registered 3D + 24-fold LOMO screen vs v1."""
    arms_root = args.eval_refine / "arms"
    screen_root = args.scratch / "screen_fixed_pose"
    screen_root.mkdir(parents=True, exist_ok=True)
    v1_ref_dir = screen_root / "relion3d_v1"
    v1_ref_dir.mkdir(exist_ok=True)
    shutil.copyfile(
        args.trackd / "tutorial_24" / "relion3d_v1" / "micrographs.star",
        v1_ref_dir / "micrographs.star",
    )
    v1_mics_src = args.eval_refine / "arms" / "v1"
    v1_mics = screen_root / "mics_v1"
    if v1_mics.exists():
        shutil.rmtree(v1_mics)
    v1_mics.mkdir()
    for p in sorted(v1_mics_src.glob("*.mrc")):
        if p.name.endswith("_noDW.mrc"):
            continue
        (v1_mics / p.name).symlink_to(p)
    v1_lomo = json.loads((args.trackd / "tutorial_24" / "relion3d_v1" / "lomo_folds.json").read_text())
    v1_tut = json.loads((args.trackd / "tutorial_24_results.json").read_text())["relion5_3d"]["v1"]

    selected = list(args.arms) if args.arms else list(SCREEN_ARM_NAMES)
    out_json = args.scratch / "screen_fixed_pose_lomo.json"
    results: Dict[str, object] = {
        "note": "FIXED-POSE SCREEN (job029 poses refined on v1, smooth 6-param origin registration; not re-refinement)",
        "v1_all24": v1_tut["all24"],
        "v1_held22": v1_tut.get("held22"),
        "arms": {},
    }
    if out_json.exists() and args.merge:
        results = json.loads(out_json.read_text())

    for arm in selected:
        print(f"\n=== Screening arm: {arm} (fixed-pose origin-registered LOMO) ===", flush=True)
        arm_dw_dir = screen_root / f"mics_{arm}"
        if arm_dw_dir.exists():
            shutil.rmtree(arm_dw_dir)
        arm_dw_dir.mkdir()
        src_arm = arms_root / arm
        for p in sorted(src_arm.glob("*.mrc")):
            if p.name.endswith("_noDW.mrc"):
                continue
            (arm_dw_dir / p.name).symlink_to(p)

        res = eval_origin_registered_arm(
            base=screen_root,
            v1_mics=v1_mics,
            arm_tag=arm,
            ng_mics=arm_dw_dir,
            apix=0.885,
            origin_sign=-1.0,
            do_held22=True,
            do_lomo=True,
        )
        jk = compute_paired_lomo_jackknife(
            ng_all24=res["all24"],
            v1_all24=v1_tut["all24"],
            ng_lomo=res["lomo_folds"],
            v1_lomo=v1_lomo,
        )
        results["arms"][arm] = {
            "mean_local_offset_px": res["mean_local_offset_px"],
            "all24": res["all24"],
            "held22": res["held22"],
            "jackknife_vs_v1": jk,
        }
        f5 = jk["mean_fsc_5_3A"]
        f4 = jk["mean_fsc_4_2.8A"]
        f35 = jk["mean_fsc_3.5_2.5A"]
        fu = jk["mean_fsc_unmasked_4_2.8A"]
        print(
            f"  {arm:22s}: off={res['mean_local_offset_px']:.3f}px "
            f"res={res['all24']['final_resolution_A']:.3f}A "
            f"FSC(5-3)={f5['ng_all24']:.4f} ({f5['diff_ng_minus_v1']:+.4f}+/-{f5['lomo_jackknife_se']:.4f}, z={f5['z_score']:+.2f}) "
            f"FSC(4-2.8)={f4['ng_all24']:.4f} ({f4['diff_ng_minus_v1']:+.4f}+/-{f4['lomo_jackknife_se']:.4f}, z={f4['z_score']:+.2f}) "
            f"FSC(3.5-2.5)={f35['ng_all24']:.4f} ({f35['diff_ng_minus_v1']:+.4f}+/-{f35['lomo_jackknife_se']:.4f}, z={f35['z_score']:+.2f}) "
            f"unm(4-2.8)={fu['diff_ng_minus_v1']:+.4f} (z={fu['z_score']:+.2f})",
            flush=True,
        )
        out_json.write_text(json.dumps(results, indent=2) + "\n")

    print(f"\nWrote {out_json}", flush=True)


def cmd_check_relion(args: argparse.Namespace) -> None:
    """Validate eng_ng_defects RELION 5 compatibility: star_handler, ctffind, motion_refine."""
    star_dir = args.scratch / "relion_star" / args.arm
    arm_dir = args.eval_refine / "arms" / args.arm
    val_dir = args.scratch / "relion_validation"
    if val_dir.exists():
        shutil.rmtree(val_dir)
    val_dir.mkdir(parents=True)
    env = _container_env()
    report: Dict[str, object] = {"arm_dir": str(arm_dir), "star_dir": str(star_dir), "checks": {}}

    # 1. relion_star_handler reads corrected_micrographs.star
    r1 = subprocess.run(
        [
            str(RELION_BIN_DIR / "relion_star_handler"),
            "--i", str(star_dir / "corrected_micrographs.star"),
            "--o", str(val_dir / "roundtrip_micrographs.star"),
        ],
        cwd=val_dir, env=env, capture_output=True, text=True,
    )
    report["checks"]["relion_star_handler_corrected_micrographs"] = {
        "rc": r1.returncode,
        "stderr": r1.stderr[-500:],
    }

    # 2. relion_star_handler reads a per-movie motion STAR
    sample_star = sorted(p for p in star_dir.glob("*.star") if p.name != "corrected_micrographs.star")[0]
    r2 = subprocess.run(
        [
            str(RELION_BIN_DIR / "relion_star_handler"),
            "--i", str(sample_star),
            "--o", str(val_dir / "roundtrip_motion.star"),
        ],
        cwd=val_dir, env=env, capture_output=True, text=True,
    )
    report["checks"]["relion_star_handler_motion_star"] = {
        "sample": sample_star.name,
        "rc": r2.returncode,
        "stderr": r2.stderr[-500:],
    }

    # 3. ctffind on one micrograph MRC
    sample_mrc = arm_dir / f"{sample_star.stem}.mrc"
    ctf_out = val_dir / "sample_ctf.mrc"
    ctf_stdin = "\n".join([
        str(sample_mrc), str(ctf_out),
        "0.885", "200.0", "1.4", "0.1", "512", "30.0", "5.0",
        "5000.0", "50000.0", "500.0", "no", "no", "yes", "100.0", "no", "no",
    ]) + "\n"
    r3 = subprocess.run(
        [str(RELION_BIN_DIR / "ctffind")],
        input=ctf_stdin, cwd=val_dir, env=env, capture_output=True, text=True,
    )
    ctf_txt = (val_dir / "sample_ctf.txt").read_text() if (val_dir / "sample_ctf.txt").exists() else ""
    report["checks"]["ctffind_on_mrc"] = {
        "sample": sample_mrc.name,
        "rc": r3.returncode,
        "ctf_txt_tail": ctf_txt.splitlines()[-2:] if ctf_txt else [],
        "stderr": r3.stderr[-500:],
    }

    # 4. relion_motion_refine parsing check (reads our per-movie motion STAR)
    ref_data = Path("/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted/Refine3D/job029/run_data.star")
    ref_post = Path("/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted/PostProcess/job030/postprocess.star")
    if ref_data.exists() and ref_post.exists():
        # Copy minimal 1-movie project metadata referencing our motion STAR directly.
        lines = (star_dir / "corrected_micrographs.star").read_text().splitlines()
        abs_lines = []
        for ln in lines:
            if sample_star.stem in ln:
                parts = ln.split()
                abs_lines.append(" ".join(parts))
            elif not ln.strip().startswith("/"):
                abs_lines.append(ln)
        (val_dir / "corr_mics_one.star").write_text("\n".join(abs_lines) + "\n")

        p_lines = []
        in_p = False
        cols = []
        for ln in ref_data.read_text().splitlines():
            s = ln.strip()
            if s == "data_particles":
                in_p = True
                p_lines.append(ln)
                continue
            if not in_p:
                p_lines.append(ln)
                continue
            if s.startswith("_rln"):
                cols.append(s.split()[0])
                p_lines.append(ln)
                continue
            if not s or s.startswith("#") or s == "loop_":
                p_lines.append(ln)
                continue
            vals = s.split()
            if cols and len(vals) >= len(cols):
                im = cols.index("_rlnMicrographName")
                if Path(vals[im]).stem != sample_star.stem:
                    continue
                vals[im] = str(sample_mrc)
                p_lines.append(" ".join(vals))
            else:
                p_lines.append(ln)
        (val_dir / "one_movie_particles.star").write_text("\n".join(p_lines) + "\n")

        r4 = subprocess.run(
            [
                str(RELION_BIN_DIR / "relion_motion_refine"),
                "--i", str(val_dir / "one_movie_particles.star"),
                "--f", str(ref_post),
                "--corr_mic", str(val_dir / "corr_mics_one.star"),
                "--o", str(val_dir / "mr_out") + "/",
                "--s_vel", "0.5", "--s_div", "5000", "--s_acc", "2",
                "--first_frame", "1", "--last_frame", "2",
                "--j", "4",
                "--only_do_unfinished",
            ],
            cwd=str(ref_data.parents[2]),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        report["checks"]["relion_motion_refine_parse"] = {
            "rc": r4.returncode,
            "stdout_tail": r4.stdout[-1200:],
            "stderr_tail": r4.stderr[-1200:],
        }

    out_p = args.scratch / "relion_validation.json"
    out_p.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scratch", type=Path, default=Path("/mnt/clathrin/alex-research-20261219/engine"))
    ap.add_argument("--trackd", type=Path, default=Path("/mnt/clathrin/alex-research-20261218/trackD"))
    ap.add_argument("--eval-refine", type=Path, default=Path("/mnt/clathrin/alex-research-20261219/evalRefine"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("known-motion")
    pa = sub.add_parser("arms")
    pa.add_argument("--commit", required=True)
    pa.add_argument("--arms", nargs="*", choices=ENG_ARM_NAMES, default=None)
    ps = sub.add_parser("screen")
    ps.add_argument("--arms", nargs="*", choices=SCREEN_ARM_NAMES, default=None)
    ps.add_argument("--merge", action="store_true")
    pr = sub.add_parser("check-relion")
    pr.add_argument("--arm", default="eng_ng_defects")

    args = ap.parse_args()
    if args.cmd == "known-motion":
        cmd_known_motion(args)
    elif args.cmd == "arms":
        cmd_arms(args)
    elif args.cmd == "screen":
        cmd_screen(args)
    elif args.cmd == "check-relion":
        cmd_check_relion(args)


if __name__ == "__main__":
    main()
