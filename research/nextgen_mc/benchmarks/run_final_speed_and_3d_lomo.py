#!/usr/bin/env python3
"""Reproducible A100 GPU-resident timing and RELION 5.0 3D LOMO jackknife benchmark.

Runs:
  1. Warmup + 5-repetition A100 GPU-resident timing on a real RELION 3.0 tutorial
     movie (3710x3838x24) and a realistic 4Kx40 movie (4096x4096x40).
  2. Generation of all 24 tutorial DW micrographs in frame0 gauge for both:
       - nextgen_f0_full: Stage 3 matched filter with dose + sinc(k.v) + Sigma_u
       - nextgen_f0_pure: Stage 3 Grant-Grigorieff dose-only Fourier-exact warp
     (optional --skip-generate to reuse existing micrographs).
  3. Unregistered fixed-pose RELION 5.0 3D evaluation (all24 + held22) for both
     frame0 arms, documenting the local micrograph coordinate offset penalty when
     scored directly against v1-refined job029 particle origins.
  4. Micrograph-only smooth 6-parameter quadratic origin registration
     (subpixel rlnOriginXAngst/rlnOriginYAngst transfer, zero micrograph pixel edits):
       - nextgen_f0_full (all24 + held22)
       - nextgen_f0_pure (all24 + held22 + full 24-fold LOMO jackknife vs v1)
       - opposite-sign (+1) negative control on nextgen_f0_pure (all24)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from motion_field import read_mrc  # noqa: E402
from research.nextgen_mc.benchmarks.bench_tutorial_24 import TUTORIAL_DIR  # noqa: E402
from research.nextgen_mc.benchmarks.finish_tutorial_and_relion3d import (  # noqa: E402
    REF_DATA_STAR,
    REF_MASK_MRC,
    RELION_BIN_DIR,
    _container_env,
    _find_v1_mrcs,
    _parse_postprocess_star,
    _summarize_postprocess,
    run_relion5_3d_eval,
)
from research.nextgen_mc.cuda.wrapper import get_cuda_backend  # noqa: E402
from research.nextgen_mc.io import load_movie, parse_movies_star, write_mrc_2d  # noqa: E402
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction  # noqa: E402
from research.nextgen_mc.stage3_reconstruct import run_stage3_reconstruct  # noqa: E402


def fit_smooth_micrograph_offset(
    v1_mics: Path,
    ng_mics: Path,
    patch_size: int = 640,
    grid_n: int = 5,
) -> Tuple[Dict[str, Tuple[np.ndarray, np.ndarray, int, int]], float]:
    """Fit a smooth 6-parameter 2D quadratic coordinate offset between v1 and nextgen micrographs.

    Uses only the 2D micrographs themselves (no particle labels or 3D map):
    a 5x5 grid of 640x640 bandpass (0.005-0.14 cyc/px) cross-correlations between
    v1 and nextgen micrographs, fit to [1, u, v, u^2, uv, v^2].
    """
    poly: Dict[str, Tuple[np.ndarray, np.ndarray, int, int]] = {}
    rms_list: List[float] = []
    win = np.outer(np.hanning(patch_size), np.hanning(patch_size))
    ky = np.fft.fftfreq(patch_size)[:, None]
    kx = np.fft.rfftfreq(patch_size)[None, :]
    k = np.hypot(kx, ky)
    bp = (k >= 0.005) & (k <= 0.14)

    for v1_p in sorted(v1_mics.glob("*.mrc")):
        stem = v1_p.stem
        a = read_mrc(v1_p)[0][0].astype(np.float64)
        b = read_mrc(ng_mics / v1_p.name)[0][0].astype(np.float64)
        ny, nx = a.shape
        pts_u, pts_v, dxs, dys = [], [], [], []
        for y0 in np.linspace(128, ny - patch_size - 128, grid_n, dtype=int):
            for x0 in np.linspace(128, nx - patch_size - 128, grid_n, dtype=int):
                pa = a[y0 : y0 + patch_size, x0 : x0 + patch_size]
                pb = b[y0 : y0 + patch_size, x0 : x0 + patch_size]
                Fa = np.fft.rfft2((pa - pa.mean()) * win)
                Fb = np.fft.rfft2((pb - pb.mean()) * win)
                cc = np.fft.irfft2(Fb * np.conj(Fa) * bp, s=(patch_size, patch_size))
                idx = int(np.argmax(cc))
                py, px = divmod(idx, patch_size)
                ym, yp = (py - 1) % patch_size, (py + 1) % patch_size
                xm, xp = (px - 1) % patch_size, (px + 1) % patch_size
                pk = float(cc[py, px])
                dy = 0.5 * (cc[ym, px] - cc[yp, px]) / min(-1e-12, cc[ym, px] - 2 * pk + cc[yp, px])
                dx = 0.5 * (cc[py, xm] - cc[py, xp]) / min(-1e-12, cc[py, xm] - 2 * pk + cc[py, xp])
                sy = (py - patch_size if py > patch_size // 2 else py) + float(np.clip(dy, -0.5, 0.5))
                sx = (px - patch_size if px > patch_size // 2 else px) + float(np.clip(dx, -0.5, 0.5))
                pts_u.append((x0 + patch_size / 2.0) / nx - 0.5)
                pts_v.append((y0 + patch_size / 2.0) / ny - 0.5)
                dxs.append(sx)
                dys.append(sy)
        u = np.asarray(pts_u, dtype=np.float64)
        v = np.asarray(pts_v, dtype=np.float64)
        A = np.column_stack([np.ones_like(u), u, v, u * u, u * v, v * v])
        cx, _, _, _ = np.linalg.lstsq(A, np.asarray(dxs, dtype=np.float64), rcond=None)
        cy, _, _, _ = np.linalg.lstsq(A, np.asarray(dys, dtype=np.float64), rcond=None)
        poly[stem] = (cx, cy, nx, ny)
        rms_list.append(float(np.sqrt(np.mean(np.asarray(dxs) ** 2 + np.asarray(dys) ** 2))))
    return poly, float(np.mean(rms_list))


def eval_origin_registered_arm(
    base: Path,
    v1_mics: Path,
    arm_tag: str,
    ng_mics: Path,
    apix: float = 0.885,
    origin_sign: float = -1.0,
    do_held22: bool = True,
    do_lomo: bool = False,
) -> Dict[str, object]:
    """Evaluate RELION 5.0 3D PostProcess after transferring only subpixel particle origins.

    Micrograph pixel arrays are untouched (symlinked directly). `origin_sign = -1.0`
    applies the micrograph-to-micrograph frame offset; `origin_sign = +1.0` is the
    opposite-sign negative control.
    """
    env = _container_env()
    star_text = re.sub(r"MotionCorr/job\d+/Movies/", "Movies/", REF_DATA_STAR.read_text())

    suffix = "origreg" if origin_sign < 0 else "wrongsign"
    sub = base / f"relion3d_{arm_tag}_{suffix}"
    if sub.exists():
        shutil.rmtree(sub)
    sub.mkdir(parents=True)
    (sub / "Movies").symlink_to(ng_mics)
    shutil.copyfile(base / "relion3d_v1" / "micrographs.star", sub / "micrographs.star")
    poly, mean_off_px = fit_smooth_micrograph_offset(v1_mics, ng_mics)

    out_lines: List[str] = []
    in_p = False
    cols: List[str] = []
    for line in star_text.splitlines():
        s = line.strip()
        if s == "data_particles":
            in_p = True
            out_lines.append(line)
            continue
        if not in_p:
            out_lines.append(line)
            continue
        if s.startswith("_rln"):
            cols.append(s.split()[0])
            out_lines.append(line)
            continue
        if not s or s.startswith("#") or s == "loop_":
            out_lines.append(line)
            continue
        vals = s.split()
        if cols and len(vals) >= len(cols):
            ix = cols.index("_rlnCoordinateX")
            iy = cols.index("_rlnCoordinateY")
            iox = cols.index("_rlnOriginXAngst")
            ioy = cols.index("_rlnOriginYAngst")
            im = cols.index("_rlnMicrographName")
            cx, cy, nx, ny = poly[Path(vals[im]).stem]
            u = float(vals[ix]) / nx - 0.5
            v = float(vals[iy]) / ny - 0.5
            feat = np.array([1.0, u, v, u * u, u * v, v * v], dtype=np.float64)
            dx, dy = float(feat @ cx), float(feat @ cy)
            vals[iox] = f"{float(vals[iox]) + origin_sign * dx * apix:.6f}"
            vals[ioy] = f"{float(vals[ioy]) + origin_sign * dy * apix:.6f}"
            out_lines.append(" ".join(vals))
        else:
            out_lines.append(line)
    (sub / "input_particles.star").write_text("\n".join(out_lines) + "\n")
    (sub / "Extract").mkdir()

    subprocess.run(
        [
            str(RELION_BIN_DIR / "relion_preprocess"),
            "--i", "micrographs.star",
            "--reextract_data_star", "input_particles.star",
            "--part_dir", "Extract",
            "--part_star", "extracted.star",
            "--extract",
            "--extract_size", "360",
            "--scale", "256",
            "--norm",
            "--bg_radius", "96",
            "--white_dust", "-1",
            "--black_dust", "-1",
            "--invert_contrast",
        ],
        cwd=sub,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )

    ext_lines = (sub / "extracted.star").read_text().splitlines()

    def _filter_star(excl: set[str], out_p: Path) -> int:
        ol: List[str] = []
        ip = False
        pc: List[str] = []
        kept = 0
        for line in ext_lines:
            s = line.strip()
            if s == "data_particles":
                ip = True
                ol.append(line)
                continue
            if not ip:
                ol.append(line)
                continue
            if s.startswith("_rln"):
                pc.append(s.split()[0])
                ol.append(line)
                continue
            if not s or s.startswith("#") or s == "loop_":
                ol.append(line)
                continue
            vs = s.split()
            if pc and len(vs) >= len(pc):
                if Path(vs[pc.index("_rlnMicrographName")]).stem in excl:
                    continue
                kept += 1
            ol.append(line)
        out_p.write_text("\n".join(ol) + "\n")
        return kept

    def _rec_pp(star_name: str, tag: str, threads: int) -> Dict[str, object]:
        for half in (1, 2):
            subprocess.run(
                [
                    str(RELION_BIN_DIR / "relion_reconstruct"),
                    "--i", star_name,
                    "--o", f"{tag}_half{half}.mrc",
                    "--subset", str(half),
                    "--ctf",
                    "--sym", "D2",
                    "--j", str(threads),
                ],
                cwd=sub,
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
        pp_d = sub / f"{tag}_pp"
        pp_d.mkdir(exist_ok=True)
        subprocess.run(
            [
                str(RELION_BIN_DIR / "relion_postprocess"),
                "--i", f"{tag}_half1.mrc",
                "--i2", f"{tag}_half2.mrc",
                "--o", f"{tag}_pp/postprocess",
                "--mask", str(REF_MASK_MRC),
                "--angpix", "1.244835",
                "--auto_bfac",
            ],
            cwd=sub,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        res, bfac, shells = _parse_postprocess_star(pp_d / "postprocess.star")
        if tag.startswith("lomo_"):
            for fn in (f"{tag}_half1.mrc", f"{tag}_half2.mrc"):
                (sub / fn).unlink(missing_ok=True)
            shutil.rmtree(pp_d, ignore_errors=True)
        return _summarize_postprocess(res, bfac, shells, keep_shells=(not tag.startswith("lomo_")))

    all24 = _rec_pp("extracted.star", "all24", 20)
    held22: Optional[Dict[str, object]] = None
    if do_held22:
        _filter_star({"20170629_00021_frameImage", "20170629_00022_frameImage"}, sub / "held22.star")
        held22 = _rec_pp("held22.star", "held22", 20)

    lomo_folds: List[Dict[str, object]] = []
    if do_lomo:
        stems = sorted(poly.keys())

        def _one(stem: str) -> Dict[str, object]:
            sn = f"lomo_{stem}.star"
            nk = _filter_star({stem}, sub / sn)
            f = _rec_pp(sn, f"lomo_{stem}", 6)
            f["omitted_movie"] = stem
            f["n_particles"] = nk
            (sub / sn).unlink(missing_ok=True)
            return f

        with ThreadPoolExecutor(max_workers=4) as ex:
            lomo_folds = list(ex.map(_one, stems))

    return {
        "origin_sign": origin_sign,
        "mean_local_offset_px": mean_off_px,
        "all24": all24,
        "held22": held22,
        "lomo_folds": lomo_folds,
    }


def compute_paired_lomo_jackknife(
    ng_all24: Dict[str, object],
    v1_all24: Dict[str, object],
    ng_lomo: List[Dict[str, object]],
    v1_lomo: List[Dict[str, object]],
) -> Dict[str, Dict[str, float]]:
    """Compute exact 24-fold paired leave-one-movie-out jackknife SE and z-scores."""
    assert len(ng_lomo) == len(v1_lomo) and len(ng_lomo) > 1
    # Verify exact movie ordering parity across folds
    ng_by_m = {str(f["omitted_movie"]): f for f in ng_lomo}
    v1_by_m = {str(f["omitted_movie"]): f for f in v1_lomo}
    stems = sorted(v1_by_m.keys())
    assert set(ng_by_m.keys()) == set(stems)
    n_f = len(stems)

    jackknife: Dict[str, Dict[str, float]] = {}
    metrics = (
        "final_resolution_A",
        "guinier_bfactor_A2",
        "mean_fsc_5_3A",
        "mean_fsc_4_2.8A",
        "mean_fsc_3.5_2.5A",
        "mean_fsc_unmasked_4_2.8A",
    )
    for key in metrics:
        diffs = np.array(
            [float(ng_by_m[m][key]) - float(v1_by_m[m][key]) for m in stems],
            dtype=np.float64,
        )
        full_diff = float(ng_all24[key]) - float(v1_all24[key])
        mean_j = float(np.mean(diffs))
        se_j = float(np.sqrt(((n_f - 1.0) / n_f) * np.sum((diffs - mean_j) ** 2)))
        z_j = full_diff / max(se_j, 1e-12)
        jackknife[key] = {
            "v1_all24": float(v1_all24[key]),
            "ng_all24": float(ng_all24[key]),
            "diff_ng_minus_v1": full_diff,
            "lomo_jackknife_se": se_j,
            "z_score": float(z_j),
        }
    return jackknife


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--scratch",
        type=Path,
        default=Path("/mnt/clathrin/alex-research-20261218/trackD"),
    )
    ap.add_argument("--out-json", type=Path, default=None)
    ap.add_argument("--skip-generate", action="store_true", help="Reuse existing frame0 micrographs")
    ap.add_argument("--skip-unregistered", action="store_true", help="Skip unregistered frame0 3D eval")
    args = ap.parse_args()

    scratch = args.scratch
    base = scratch / "tutorial_24"
    out_json = args.out_json or (scratch / "final_a100_speed_and_3d_lomo.json")
    backend = get_cuda_backend(0)

    optics, movie_paths = parse_movies_star(TUTORIAL_DIR / "movies.star")
    gain_path = TUTORIAL_DIR / "Movies" / "gain.mrc"
    apix = float(optics["pixel_size"])
    voltage = float(optics["voltage"])
    dose = 1.277

    # 1. A100 GPU-resident 5-rep timing benchmark
    print("=== 1. A100 GPU-Resident Timing Benchmark (1 warmup + 5 timed reps) ===", flush=True)
    m_tut = load_movie(
        TUTORIAL_DIR / "Movies" / "20170629_00023_frameImage.tiff",
        gain_path=gain_path,
        pixel_size=apix,
        voltage=voltage,
        dose_per_frame=dose,
        skip_defect=False,
    )
    cfg_tut = MotionCorrConfig(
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
    )
    _ = run_motion_correction(m_tut, cfg_tut, cuda_backend=backend)
    tut_reps = []
    for i in range(5):
        r = run_motion_correction(m_tut, cfg_tut, cuda_backend=backend)
        tut_reps.append(r.timings_sec)
        print(f"  [Tutorial rep {i + 1}] total={r.timings_sec['total_compute']:.3f}s", flush=True)
    del m_tut

    m_4k = load_movie(
        scratch / "fixtures_realistic/movies/dose1-s00/movie.mrcs",
        pixel_size=0.885,
        voltage=300.0,
        dose_per_frame=1.0,
        skip_defect=True,
    )
    cfg_4k = MotionCorrConfig(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        do_dose_weighting=False,
        use_velocity_blur=False,
        use_uncertainty_envelope=False,
        output_gauge="frame0",
        use_cuda=True,
    )
    _ = run_motion_correction(m_4k, cfg_4k, cuda_backend=backend)
    fk_reps = []
    for i in range(5):
        r = run_motion_correction(m_4k, cfg_4k, cuda_backend=backend)
        fk_reps.append(r.timings_sec)
        print(f"  [4Kx40    rep {i + 1}] total={r.timings_sec['total_compute']:.3f}s", flush=True)
    del m_4k

    # 2. Generate frame0 micrographs for nextgen_f0_full and nextgen_f0_pure if needed
    f0_full_dir = base / "nextgen_frame0_full"
    f0_pure_dir = base / "nextgen_frame0_pure"
    v1_dw_map: Dict[str, Path] = {}
    ng_f0_full_map: Dict[str, Path] = {}
    ng_f0_pure_map: Dict[str, Path] = {}
    f0_full_dir.mkdir(parents=True, exist_ok=True)
    f0_pure_dir.mkdir(parents=True, exist_ok=True)

    for mpath in movie_paths:
        stem = mpath.stem
        _, v1_dw = _find_v1_mrcs(base / "v1" / stem)
        v1_dw_map[stem] = v1_dw
        p_full = f0_full_dir / f"{stem}_DW.mrc"
        p_pure = f0_pure_dir / f"{stem}_DW.mrc"
        if not args.skip_generate or not p_full.exists() or not p_pure.exists():
            movie = load_movie(
                mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
                dose_per_frame=dose, skip_defect=False,
            )
            res = run_motion_correction(movie, cfg_tut, cuda_backend=backend)
            write_mrc_2d(p_full, res.stage3.micrograph_dw, pixel_size=apix)
            s3_pure = run_stage3_reconstruct(
                frames=movie.frames,
                basis=res.basis,
                theta=res.stage2.theta,
                Sigma_theta=None,
                pixel_size=apix,
                voltage=voltage,
                dose_per_frame=dose,
                do_dose_weighting=True,
                use_velocity_blur=False,
                use_uncertainty_envelope=False,
                gauge="frame0",
                fft_size=cfg_tut.recon_fft_size,
                pad=cfg_tut.recon_pad,
                cuda_backend=backend,
            )
            write_mrc_2d(p_pure, s3_pure.micrograph_dw, pixel_size=apix)
        ng_f0_full_map[stem] = p_full
        ng_f0_pure_map[stem] = p_pure

    # 3. Unregistered frame0 3D eval (rigid-only; documents fixed-pose local offset)
    unreg_full = None
    unreg_pure = None
    if not args.skip_unregistered:
        print("\n=== 2. Unregistered frame0 RELION 5.0 3D (fixed job029 origins) ===", flush=True)
        unreg_full = run_relion5_3d_eval(base, "nextgen_f0_full", ng_f0_full_map, v1_dw_map, apix=apix, run_lomo=False)
        unreg_pure = run_relion5_3d_eval(base, "nextgen_f0_pure", ng_f0_pure_map, v1_dw_map, apix=apix, run_lomo=False)

    # 4. Smooth 6-parameter micrograph-only origin-registered 3D + negative control + LOMO
    print("\n=== 3. Origin-Registered RELION 5.0 3D + Negative Control + 24-Fold LOMO ===", flush=True)
    v1_mics = base / "relion3d_v1" / "Movies"
    res_full = eval_origin_registered_arm(
        base, v1_mics, "nextgen_f0_full", base / "relion3d_nextgen_f0_full/Movies",
        apix=apix, origin_sign=-1.0, do_held22=True, do_lomo=False,
    )
    res_pure = eval_origin_registered_arm(
        base, v1_mics, "nextgen_f0_pure", base / "relion3d_nextgen_f0_pure/Movies",
        apix=apix, origin_sign=-1.0, do_held22=True, do_lomo=True,
    )
    res_wrong_sign = eval_origin_registered_arm(
        base, v1_mics, "nextgen_f0_pure", base / "relion3d_nextgen_f0_pure/Movies",
        apix=apix, origin_sign=+1.0, do_held22=False, do_lomo=False,
    )

    v1_lomo = json.loads((base / "relion3d_v1" / "lomo_folds.json").read_text())
    v1_tut = json.loads((scratch / "tutorial_24_results.json").read_text())["relion5_3d"]["v1"]
    jackknife = compute_paired_lomo_jackknife(
        ng_all24=res_pure["all24"],
        v1_all24=v1_tut["all24"],
        ng_lomo=res_pure["lomo_folds"],
        v1_lomo=v1_lomo,
    )
    for k, v in jackknife.items():
        print(
            f"  LOMO {k:25s}: v1={v['v1_all24']:8.4f} NG={v['ng_all24']:8.4f} "
            f"diff={v['diff_ng_minus_v1']:+8.4f} +/- {v['lomo_jackknife_se']:.4f} (z={v['z_score']:+.2f})",
            flush=True,
        )

    out = {
        "a100_gpu2_tutorial_reps": tut_reps,
        "a100_gpu2_4kx40_reps": fk_reps,
        "relion3d_nextgen_f0_full_unregistered": unreg_full,
        "relion3d_nextgen_f0_pure_unregistered": unreg_pure,
        "relion3d_nextgen_f0_full_origreg": res_full,
        "relion3d_nextgen_f0_pure_origreg": res_pure,
        "relion3d_nextgen_f0_pure_wrongsign_control": res_wrong_sign,
        "relion3d_v1_lomo_folds": v1_lomo,
        "relion3d_lomo_jackknife_origreg_vs_v1": jackknife,
    }
    out_json.write_text(json.dumps(out, indent=2) + "\n")
    print(f"Wrote {out_json}", flush=True)


if __name__ == "__main__":
    main()
