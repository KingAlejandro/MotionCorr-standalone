#!/usr/bin/env python3
"""Complete all 24 real RELION tutorial movies (resuming movies 01-16 on disk),
run CTFFIND4 + radial Thon-ring power + reference-free 2-way/3-way cross-frame
thinned SSNR (f != g), and run fixed-pose RELION 5.0 3D particle extraction,
half-map reconstruction, and PostProcess FSC/B-factor comparison on all 24 movies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from motion_field import read_mrc
from research.nextgen_mc.benchmarks.bench_tutorial_24 import (
    TUTORIAL_DIR,
    _rigid_register_pair,
    pair_frc_ssnr,
    radial_thon_ring_power,
    run_ctffind4,
    run_v1_single,
    write_mrc_stack_f32,
)
from research.nextgen_mc.cuda.wrapper import get_cuda_backend
from research.nextgen_mc.io import MovieData, load_movie, parse_movies_star, write_mrc_2d
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction

RELION_BIN_DIR = Path("/home/alex/relion-container-tests/bin/relion-container-bin-r2")
REF_DATA_STAR = Path(
    "/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted/Refine3D/job029/run_data.star"
)
REF_MASK_MRC = Path(
    "/home/alex/relion-container-tests/data/betagal_modelbuild_precomputed/mask.mrc"
)


def _container_env() -> Dict[str, str]:
    env = os.environ.copy()
    env["RELION_CONTAINER_RUN_ARGS"] = (
        "--cleanenv --bind /home/alex/relion-container-tests:/home/alex/relion-container-tests "
        "--bind /mnt/clathrin:/mnt/clathrin "
        "--env HOME=/home/alex/relion-container-tests/cache/home "
        "--env TMPDIR=/home/alex/relion-container-tests/tmp/alex/manual"
    )
    return env


def _parse_ctffind_txt(diag_txt: Path) -> Optional[Dict[str, float]]:
    if not diag_txt.exists():
        return None
    data_line = None
    for line in diag_txt.read_text().splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            data_line = s
    if data_line is None:
        return None
    parts = [float(x) for x in data_line.split()]
    return {
        "df1_A": parts[1],
        "df2_A": parts[2],
        "azimuth_deg": parts[3],
        "cc": parts[5],
        "fit_res_A": parts[6],
    }


def _fourier_rigid_shift(img: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Apply an exact MTF-preserving rigid 2D Fourier shift (+dx, +dy)."""
    ny, nx = img.shape
    a = img.astype(np.float64)
    mean_v = float(a.mean())
    F = np.fft.rfft2(a - mean_v)
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    mx = np.exp(2j * np.pi * kx * dx)
    if nx % 2 == 0:
        mx[:, -1] = np.cos(np.pi * dx)
    my = np.exp(2j * np.pi * ky * dy)
    if ny % 2 == 0:
        my[ny // 2, :] = np.cos(np.pi * dy)
    shifted = np.fft.irfft2(F * (my * mx), s=(ny, nx)) + mean_v
    return shifted.astype(np.float32)


def _find_v1_mrcs(v1_dir: Path) -> Tuple[Optional[Path], Optional[Path]]:
    run_out = v1_dir / "mc_out"
    if not run_out.exists():
        return None, None
    all_mrcs = sorted(run_out.rglob("*.mrc"))
    nodw = [p for p in all_mrcs if p.name.endswith("_noDW.mrc")]
    dw = [
        p
        for p in all_mrcs
        if not p.name.endswith("_noDW.mrc") and not p.name.endswith("_PS.mrc")
    ]
    return (nodw[0] if nodw else None), (dw[0] if dw else None)


def _parse_postprocess_star(pp_star: Path) -> Tuple[float, float, List[Dict[str, float]]]:
    """Parse final resolution, B-factor, and shell FSC curve from RELION postprocess.star."""
    final_res = float("nan")
    bfac = float("nan")
    fsc_shells: List[Dict[str, float]] = []
    if not pp_star.exists():
        return final_res, bfac, fsc_shells
    in_fsc = False
    cols: List[str] = []
    for line in pp_star.read_text().splitlines():
        s = line.strip()
        if s.startswith("_rlnFinalResolution"):
            final_res = float(s.split()[1])
        elif s.startswith("_rlnBfactorUsedForSharpening"):
            bfac = float(s.split()[1])
        if s == "data_fsc":
            in_fsc = True
            continue
        if in_fsc and s.startswith("data_"):
            break
        if in_fsc and s.startswith("_rln"):
            cols.append(s.split()[0])
        elif in_fsc and cols and s and not s.startswith("#") and s != "loop_":
            vals = s.split()
            if len(vals) >= len(cols):
                row = dict(zip(cols, vals))
                if "_rlnAngstromResolution" in row and "_rlnFourierShellCorrelationCorrected" in row:
                    fsc_shells.append(
                        {
                            "res_A": float(row["_rlnAngstromResolution"]),
                            "fsc_corrected": float(row["_rlnFourierShellCorrelationCorrected"]),
                            "fsc_unmasked": float(row.get("_rlnFourierShellCorrelationUnmaskedMaps", "0")),
                        }
                    )
    return final_res, bfac, fsc_shells


def _summarize_postprocess(
    final_res: float, bfac: float, fsc_shells: List[Dict[str, float]], keep_shells: bool = True
) -> Dict[str, object]:
    def _mean_fsc(lo: float, hi: float, key: str = "fsc_corrected") -> float:
        vals = [x[key] for x in fsc_shells if hi <= x["res_A"] <= lo]
        return float(np.mean(vals)) if vals else float("nan")

    return {
        "final_resolution_A": final_res,
        "guinier_bfactor_A2": bfac,
        "mean_fsc_5_3A": _mean_fsc(5.0, 3.0),
        "mean_fsc_4_2.8A": _mean_fsc(4.0, 2.8),
        "mean_fsc_3.5_2.5A": _mean_fsc(3.5, 2.5),
        "mean_fsc_unmasked_4_2.8A": _mean_fsc(4.0, 2.8, "fsc_unmasked"),
        "fsc_shells": fsc_shells if keep_shells else [],
    }


def run_relion5_3d_eval(
    work_dir: Path,
    arm_name: str,
    dw_mrc_by_stem: Dict[str, Path],
    v1_dw_mrc_by_stem: Dict[str, Path],
    apix: float = 0.885,
    run_lomo: bool = True,
) -> Dict[str, object]:
    """Extract fixed-pose beta-gal particles on all 24 DW micrographs, reconstruct
    two independent half-maps (D2 symmetry), and run relion_postprocess with mask.mrc.

    Reuses already-extracted particles and all24/held22 PostProcess outputs when present.
    Runs 24-fold LOMO jackknife with 4-way worker parallelism (6 threads each = 24 CPUs).
    """
    from concurrent.futures import ThreadPoolExecutor

    arm_dir = work_dir / f"relion3d_{arm_name}"
    mic_dir = arm_dir / "Movies"
    mic_dir.mkdir(parents=True, exist_ok=True)

    # Read job029/run_data.star optics pixel size and image size
    star_text = REF_DATA_STAR.read_text()
    img_size = 256
    img_apix = 1.244835
    in_optics = False
    opt_cols: List[str] = []
    for line in star_text.splitlines():
        s = line.strip()
        if s.startswith("data_optics"):
            in_optics = True
            continue
        if in_optics and s.startswith("data_"):
            break
        if in_optics and s.startswith("_rln"):
            opt_cols.append(s.split()[0])
        elif in_optics and opt_cols and s and not s.startswith("#") and s != "loop_":
            vals = s.split()
            if len(vals) >= len(opt_cols):
                row = dict(zip(opt_cols, vals))
                if "_rlnImageSize" in row:
                    img_size = int(float(row["_rlnImageSize"]))
                if "_rlnImagePixelSize" in row:
                    img_apix = float(row["_rlnImagePixelSize"])
                break

    extract_size = int(round(img_size * (img_apix / apix)))
    if extract_size % 2 == 1:
        extract_size += 1

    env = _container_env()
    ext_star = arm_dir / "extracted.star"
    reg_shifts: Dict[str, List[float]] = {}
    reg_residuals: Dict[str, float] = {}

    if not ext_star.exists():
        for stem, src_path in sorted(dw_mrc_by_stem.items()):
            dst = mic_dir / f"{stem}.mrc"
            if arm_name == "v1":
                shutil.copyfile(src_path, dst)
                reg_shifts[stem] = [0.0, 0.0]
                reg_residuals[stem] = 0.0
            else:
                ref_img = read_mrc(v1_dw_mrc_by_stem[stem])[0][0]
                cand_img = read_mrc(src_path)[0][0]
                dx, dy = _rigid_register_pair(ref_img, cand_img, apix=apix)
                aligned = _fourier_rigid_shift(cand_img, dx, dy)
                rx, ry = _rigid_register_pair(ref_img, aligned, apix=apix)
                reg_residuals[stem] = float(np.hypot(rx, ry))
                if reg_residuals[stem] > 0.1:
                    raise RuntimeError(f"Rigid registration residual too large on {stem}: {reg_residuals[stem]:.4f} px")
                write_mrc_2d(dst, aligned, pixel_size=apix)
                reg_shifts[stem] = [float(dx), float(dy)]

        rewritten = re.sub(r"MotionCorr/job\d+/Movies/", "Movies/", star_text)
        in_star = arm_dir / "input_particles.star"
        in_star.write_text(rewritten)

        mic_star = arm_dir / "micrographs.star"
        mic_lines = [
            "# version 30001\n\ndata_optics\n\nloop_",
            "_rlnOpticsGroupName #1",
            "_rlnOpticsGroup #2",
            "_rlnMicrographOriginalPixelSize #3",
            "_rlnMicrographPixelSize #4",
            "_rlnVoltage #5",
            "_rlnSphericalAberration #6",
            "_rlnAmplitudeContrast #7",
            f"opticsGroup1 1 {apix:.6f} {apix:.6f} 200.000000 1.400000 0.100000\n",
            "# version 30001\n\ndata_micrographs\n\nloop_",
            "_rlnMicrographName #1",
            "_rlnOpticsGroup #2",
        ]
        for stem in sorted(dw_mrc_by_stem.keys()):
            mic_lines.append(f"Movies/{stem}.mrc 1")
        mic_star.write_text("\n".join(mic_lines) + "\n")

        (arm_dir / "Extract").mkdir(parents=True, exist_ok=True)
        cmd_ext = [
            str(RELION_BIN_DIR / "relion_preprocess"),
            "--i", str(mic_star),
            "--reextract_data_star", str(in_star),
            "--part_dir", "Extract",
            "--part_star", "extracted.star",
            "--extract",
            "--extract_size", str(extract_size),
            "--scale", str(img_size),
            "--norm",
            "--bg_radius", str(int(round(0.375 * img_size))),
            "--white_dust", "-1",
            "--black_dust", "-1",
            "--invert_contrast",
        ]
        p_ext = subprocess.run(
            cmd_ext, cwd=arm_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        (arm_dir / "extract.log").write_text(p_ext.stdout)
        if p_ext.returncode != 0:
            raise RuntimeError(f"relion_preprocess failed for {arm_name}: {p_ext.stdout[-1200:]}")
        (arm_dir / "reg_meta.json").write_text(
            json.dumps({"reg_shifts": reg_shifts, "reg_residuals": reg_residuals}, indent=2) + "\n"
        )
    elif (arm_dir / "reg_meta.json").exists():
        rm = json.loads((arm_dir / "reg_meta.json").read_text())
        reg_shifts = rm.get("reg_shifts", {})
        reg_residuals = rm.get("reg_residuals", {})

    def _reconstruct_and_postprocess(star_file: Path, tag: str, threads: int = 20) -> Dict[str, object]:
        pp_dir = arm_dir / f"{tag}_pp"
        pp_star = pp_dir / "postprocess.star"
        if pp_star.exists() and not tag.startswith("lomo_"):
            final_res, bfac, fsc_shells = _parse_postprocess_star(pp_star)
            return _summarize_postprocess(final_res, bfac, fsc_shells, keep_shells=True)

        for half in (1, 2):
            cmd_rec = [
                str(RELION_BIN_DIR / "relion_reconstruct"),
                "--i", str(star_file.name),
                "--o", f"{tag}_half{half}_unfil.mrc",
                "--subset", str(half),
                "--ctf",
                "--sym", "D2",
                "--j", str(threads),
            ]
            p_rec = subprocess.run(
                cmd_rec, cwd=arm_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            if p_rec.returncode != 0:
                raise RuntimeError(f"relion_reconstruct {tag} half{half} failed: {p_rec.stdout[-1000:]}")

        pp_dir.mkdir(parents=True, exist_ok=True)
        cmd_pp = [
            str(RELION_BIN_DIR / "relion_postprocess"),
            "--i", f"{tag}_half1_unfil.mrc",
            "--i2", f"{tag}_half2_unfil.mrc",
            "--o", f"{tag}_pp/postprocess",
            "--mask", str(REF_MASK_MRC),
            "--angpix", f"{img_apix:.6f}",
            "--auto_bfac",
        ]
        p_pp = subprocess.run(
            cmd_pp, cwd=arm_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        if p_pp.returncode != 0:
            raise RuntimeError(f"relion_postprocess {tag} failed: {p_pp.stdout[-1000:]}")

        final_res, bfac, fsc_shells = _parse_postprocess_star(pp_star)
        if tag.startswith("lomo_"):
            for fn in (f"{tag}_half1_unfil.mrc", f"{tag}_half2_unfil.mrc"):
                (arm_dir / fn).unlink(missing_ok=True)
            shutil.rmtree(pp_dir, ignore_errors=True)

        return _summarize_postprocess(
            final_res, bfac, fsc_shells, keep_shells=(not tag.startswith("lomo_"))
        )

    all24_res = _reconstruct_and_postprocess(ext_star, "all24", threads=20)

    ext_lines = ext_star.read_text().splitlines()
    def _write_filtered_star(exclude_stems: set[str], out_star: Path) -> int:
        out_l = []
        in_p = False
        p_cols: List[str] = []
        kept = 0
        for line in ext_lines:
            s = line.strip()
            if s == "data_particles":
                in_p = True
                out_l.append(line)
                continue
            if not in_p:
                out_l.append(line)
                continue
            if s.startswith("_rln"):
                p_cols.append(s.split()[0])
                out_l.append(line)
                continue
            if not s or s.startswith("#") or s == "loop_":
                out_l.append(line)
                continue
            vals = s.split()
            if p_cols and len(vals) >= len(p_cols):
                m_idx = p_cols.index("_rlnMicrographName")
                m_stem = Path(vals[m_idx]).stem
                if m_stem in exclude_stems:
                    continue
                kept += 1
            out_l.append(line)
        out_star.write_text("\n".join(out_l) + "\n")
        return kept

    held22_star = arm_dir / "held22.star"
    n_held22 = _write_filtered_star({"20170629_00021_frameImage", "20170629_00022_frameImage"}, held22_star)
    held22_res = _reconstruct_and_postprocess(held22_star, "held22", threads=20)
    held22_res["n_particles"] = n_held22
    print(
        f"RELION 5.0 3D [{arm_name:7s}] all24: res={all24_res['final_resolution_A']:.3f} A | "
        f"B={all24_res['guinier_bfactor_A2']:.2f} A^2 | FSC(5-3A)={all24_res['mean_fsc_5_3A']:.4f} | "
        f"FSC(4-2.8A)={all24_res['mean_fsc_4_2.8A']:.4f} | held22: res={held22_res['final_resolution_A']:.3f} A "
        f"FSC(4-2.8A)={held22_res['mean_fsc_4_2.8A']:.4f}",
        flush=True,
    )

    lomo_folds = []
    if run_lomo:
        lomo_ckpt = arm_dir / "lomo_folds.json"
        if lomo_ckpt.exists():
            lomo_folds = json.loads(lomo_ckpt.read_text())
        else:
            stems = sorted(dw_mrc_by_stem.keys())
            def _run_one_lomo(stem: str) -> Dict[str, object]:
                l_star = arm_dir / f"lomo_{stem}.star"
                n_k = _write_filtered_star({stem}, l_star)
                fold = _reconstruct_and_postprocess(l_star, f"lomo_{stem}", threads=6)
                fold["omitted_movie"] = stem
                fold["n_particles"] = n_k
                l_star.unlink(missing_ok=True)
                return fold

            with ThreadPoolExecutor(max_workers=4) as ex:
                lomo_folds = list(ex.map(_run_one_lomo, stems))
            lomo_ckpt.write_text(json.dumps(lomo_folds, indent=2) + "\n")

    return {
        "arm": arm_name,
        "box_size": img_size,
        "extract_size": extract_size,
        "angpix": img_apix,
        "max_reg_residual_px": float(max(reg_residuals.values())) if reg_residuals else 0.0,
        "all24": all24_res,
        "held22": held22_res,
        "lomo_folds": lomo_folds,
        "reg_shifts_px": reg_shifts,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v1-binary", type=Path, required=True)
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--out-json", type=Path, required=True)
    ap.add_argument("--n-thinned", type=int, default=8, help="Number of movies for fresh 2-way & 3-way SSNR JSON")
    args = ap.parse_args()

    optics, movie_paths = parse_movies_star(TUTORIAL_DIR / "movies.star")
    gain_path = TUTORIAL_DIR / "Movies" / "gain.mrc"
    apix = float(optics["pixel_size"])
    voltage = float(optics["voltage"])
    cs = float(optics["cs"])
    amp_c = float(optics["amplitude_contrast"])
    dose_per_frame = 1.277

    cuda_backend = get_cuda_backend(device_id=0)
    work = args.scratch / "tutorial_24"
    work.mkdir(parents=True, exist_ok=True)
    ckpt_dir = work / "per_movie_json"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    ng_cfg = MotionCorrConfig(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        do_dose_weighting=True,
        use_velocity_blur=True,
        use_uncertainty_envelope=True,
        use_dose_envelope_in_align=True,
        remove_fixed_pattern=True,
        output_gauge="centroid",
        use_cuda=(cuda_backend is not None),
    )

    per_movie = []
    v1_dw_map: Dict[str, Path] = {}
    ng_dw_map: Dict[str, Path] = {}

    for idx, mpath in enumerate(movie_paths):
        stem = mpath.stem
        v1_dir = work / "v1" / stem
        ng_dir = work / "nextgen" / stem
        ng_nodw_path = ng_dir / f"{stem}.mrc"
        ng_dw_path = ng_dir / f"{stem}_DW.mrc"
        ng_bmot_path = ng_dir / f"{stem}_Bmot.mrc"
        ng_cov_path = ng_dir / f"{stem}_coverage.mrc"

        # 1. Reuse or run v1 full 24-frame movie
        v1_nodw_path, v1_dw_path = _find_v1_mrcs(v1_dir)
        v1_sec = None
        if v1_nodw_path is None or v1_dw_path is None:
            v1_nodw_path, v1_dw_path, v1_sec = run_v1_single(
                args.v1_binary, mpath, gain_path, v1_dir,
                apix=apix, voltage=voltage, dose_per_frame=dose_per_frame, n_frames=24, do_dw=True,
            )

        # 2. Reuse or run nextgen_mc full 24-frame movie
        ng_compute_sec = None
        ng_io_sec = None
        ng_wall_sec = None
        ng_timings = None
        movie_cache = None
        if not (ng_nodw_path.exists() and ng_dw_path.exists() and ng_bmot_path.exists() and ng_cov_path.exists()):
            t0 = time.perf_counter()
            movie_cache = load_movie(
                mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
                dose_per_frame=dose_per_frame, skip_defect=False,
            )
            ng_io_sec = time.perf_counter() - t0
            res = run_motion_correction(movie_cache, ng_cfg, cuda_backend=cuda_backend)
            ng_compute_sec = res.timings_sec["total_compute"]
            ng_timings = res.timings_sec
            ng_wall_sec = time.perf_counter() - t0
            write_mrc_2d(ng_nodw_path, res.stage3.micrograph_nodw, pixel_size=apix)
            write_mrc_2d(ng_dw_path, res.stage3.micrograph_dw, pixel_size=apix)
            write_mrc_2d(ng_cov_path, res.stage3.coverage_mask, pixel_size=apix)
            write_mrc_2d(ng_bmot_path, res.stage2.b_mot_grid, pixel_size=apix)

        v1_dw_map[stem] = v1_dw_path
        ng_dw_map[stem] = ng_dw_path

        # 3. Reuse or run CTFFIND4 on noDW and DW
        def _get_ctf(mrc: Path, tag: str) -> Dict[str, float]:
            d = work / "ctffind" / tag
            parsed = _parse_ctffind_txt(d / f"{mrc.stem}_ctf.txt")
            if parsed is not None:
                return parsed
            return run_ctffind4(mrc, d, apix, voltage, cs, amp_c)

        ctf_v1_nodw = _get_ctf(v1_nodw_path, "v1_nodw")
        ctf_ng_nodw = _get_ctf(ng_nodw_path, "ng_nodw")
        ctf_v1_dw = _get_ctf(v1_dw_path, "v1_dw")
        ctf_ng_dw = _get_ctf(ng_dw_path, "ng_dw")

        # 4. Radial Thon-ring power & B_mot / coverage stats
        v1_nodw_img = read_mrc(v1_nodw_path)[0][0]
        v1_dw_img = read_mrc(v1_dw_path)[0][0]
        ng_nodw_img = read_mrc(ng_nodw_path)[0][0]
        ng_dw_img = read_mrc(ng_dw_path)[0][0]
        bmot_img = read_mrc(ng_bmot_path)[0][0]
        cov_img = read_mrc(ng_cov_path)[0][0]

        thon_v1_nodw = radial_thon_ring_power(v1_nodw_img, apix=apix)
        thon_ng_nodw = radial_thon_ring_power(ng_nodw_img, apix=apix)
        thon_v1_dw = radial_thon_ring_power(v1_dw_img, apix=apix)
        thon_ng_dw = radial_thon_ring_power(ng_dw_img, apix=apix)

        # 5. Reference-free 2-way & 3-way cross-frame thinned SSNR (strictly f != g)
        thin_2way: Dict[str, object] = {}
        thin_3way: Dict[str, object] = {}
        thin_ckpt = ckpt_dir / f"{stem}_thinned.json"
        if idx < args.n_thinned:
            if thin_ckpt.exists():
                loaded = json.loads(thin_ckpt.read_text())
                thin_2way = loaded["thinned_2way"]
                thin_3way = loaded["thinned_3way"]
            else:
                if movie_cache is None:
                    movie_cache = load_movie(
                        mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
                        dose_per_frame=dose_per_frame, skip_defect=False,
                    )
                tmp_thin = work / "thinned_tmp" / stem
                tmp_thin.mkdir(parents=True, exist_ok=True)
                v1_h_dw, ng_h_dw, v1_h_nodw, ng_h_nodw = [], [], [], []
                for h_idx in (0, 1):
                    sub_f = np.ascontiguousarray(movie_cache.frames[h_idx::2], dtype=np.float32)
                    sub_mrc = tmp_thin / f"half_{h_idx}.mrcs"
                    write_mrc_stack_f32(sub_mrc, sub_f, apix)
                    v_n, v_d, _ = run_v1_single(
                        args.v1_binary, sub_mrc, None, tmp_thin / f"v1_h{h_idx}",
                        apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 2.0,
                        n_frames=sub_f.shape[0], do_dw=True, skip_defect=True,
                    )
                    v1_h_nodw.append(read_mrc(v_n)[0][0])
                    v1_h_dw.append(read_mrc(v_d)[0][0])
                    sm = MovieData(
                        frames=sub_f, pixel_size=apix, voltage=voltage,
                        dose_per_frame=dose_per_frame * 2.0, pre_exposure=h_idx * dose_per_frame,
                    )
                    ng_h = run_motion_correction(sm, ng_cfg, cuda_backend=cuda_backend)
                    ng_h_nodw.append(ng_h.stage3.micrograph_nodw)
                    ng_h_dw.append(ng_h.stage3.micrograph_dw)

                thin_2way = {
                    "v1_nodw": pair_frc_ssnr(v1_h_nodw[0], v1_h_nodw[1], apix=apix),
                    "ng_nodw": pair_frc_ssnr(ng_h_nodw[0], ng_h_nodw[1], apix=apix),
                    "v1_dw": pair_frc_ssnr(v1_h_dw[0], v1_h_dw[1], apix=apix),
                    "ng_dw": pair_frc_ssnr(ng_h_dw[0], ng_h_dw[1], apix=apix),
                }

                v1_t_dw, ng_t_dw = [], []
                for k_idx in (0, 1, 2):
                    sub_f = np.ascontiguousarray(movie_cache.frames[k_idx::3], dtype=np.float32)
                    sub_mrc = tmp_thin / f"third_{k_idx}.mrcs"
                    write_mrc_stack_f32(sub_mrc, sub_f, apix)
                    _, v_d, _ = run_v1_single(
                        args.v1_binary, sub_mrc, None, tmp_thin / f"v1_t{k_idx}",
                        apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 3.0,
                        n_frames=sub_f.shape[0], do_dw=True, skip_defect=True,
                    )
                    v1_t_dw.append(read_mrc(v_d)[0][0])
                    sm = MovieData(
                        frames=sub_f, pixel_size=apix, voltage=voltage,
                        dose_per_frame=dose_per_frame * 3.0, pre_exposure=k_idx * dose_per_frame,
                    )
                    ng_t = run_motion_correction(sm, ng_cfg, cuda_backend=cuda_backend)
                    ng_t_dw.append(ng_t.stage3.micrograph_dw)

                def _avg3(imgs):
                    ps = [
                        pair_frc_ssnr(imgs[0], imgs[1], apix=apix),
                        pair_frc_ssnr(imgs[0], imgs[2], apix=apix),
                        pair_frc_ssnr(imgs[1], imgs[2], apix=apix),
                    ]
                    return {k: float(np.mean([p[k] for p in ps])) for k in ps[0]}

                thin_3way = {"v1_dw": _avg3(v1_t_dw), "ng_dw": _avg3(ng_t_dw)}
                shutil.rmtree(tmp_thin, ignore_errors=True)
                thin_ckpt.write_text(
                    json.dumps({"thinned_2way": thin_2way, "thinned_3way": thin_3way}, indent=2) + "\n"
                )

        rec = {
            "movie": mpath.name,
            "v1": {
                "wall_sec": v1_sec,
                "ctffind_nodw": ctf_v1_nodw,
                "ctffind_dw": ctf_v1_dw,
                "thon_nodw": thon_v1_nodw,
                "thon_dw": thon_v1_dw,
            },
            "nextgen": {
                "io_sec": ng_io_sec,
                "compute_sec": ng_compute_sec,
                "wall_sec": ng_wall_sec,
                "timings": ng_timings,
                "ctffind_nodw": ctf_ng_nodw,
                "ctffind_dw": ctf_ng_dw,
                "thon_nodw": thon_ng_nodw,
                "thon_dw": thon_ng_dw,
                "b_mot_mean_A2": float(bmot_img.mean()),
                "b_mot_max_A2": float(bmot_img.max()),
                "coverage_min": float(cov_img.min()),
                "coverage_frac_full": float(np.mean(cov_img >= 0.999)),
            },
            "thinned_2way": thin_2way,
            "thinned_3way": thin_3way,
        }
        per_movie.append(rec)
        print(
            f"[{idx+1:02d}/24] {mpath.name} | CTFFIND noDW v1={ctf_v1_nodw['fit_res_A']:.2f}A NG={ctf_ng_nodw['fit_res_A']:.2f}A | "
            f"DW v1={ctf_v1_dw['fit_res_A']:.2f}A NG={ctf_ng_dw['fit_res_A']:.2f}A | "
            f"Thon(6-3A) v1={thon_v1_dw['thon_osc_rms_6_3.0A']:.4f} NG={thon_ng_dw['thon_osc_rms_6_3.0A']:.4f} | "
            f"compute={ng_compute_sec if ng_compute_sec else 0.0:.2f}s",
            flush=True,
        )

    # 6. Gold-standard RELION 5.0 3D particle reconstruction + PostProcess FSC across all 24 movies!
    print("\n=== Running RELION 5.0 3D Fixed-Pose Reconstruction & PostProcess FSC (all24, held22, 24-fold LOMO) ===", flush=True)
    relion3d_v1 = run_relion5_3d_eval(work, "v1", v1_dw_map, v1_dw_map, apix=apix)
    print(
        f"RELION 5.0 3D [v1]      all24: res={relion3d_v1['all24']['final_resolution_A']:.3f} A | "
        f"B={relion3d_v1['all24']['guinier_bfactor_A2']:.2f} A^2 | "
        f"FSC(5-3A)={relion3d_v1['all24']['mean_fsc_5_3A']:.4f} | FSC(4-2.8A)={relion3d_v1['all24']['mean_fsc_4_2.8A']:.4f} | "
        f"held22: res={relion3d_v1['held22']['final_resolution_A']:.3f} A FSC(4-2.8A)={relion3d_v1['held22']['mean_fsc_4_2.8A']:.4f}",
        flush=True,
    )
    relion3d_ng = run_relion5_3d_eval(work, "nextgen", ng_dw_map, v1_dw_map, apix=apix)
    print(
        f"RELION 5.0 3D [nextgen] all24: res={relion3d_ng['all24']['final_resolution_A']:.3f} A | "
        f"B={relion3d_ng['all24']['guinier_bfactor_A2']:.2f} A^2 | "
        f"FSC(5-3A)={relion3d_ng['all24']['mean_fsc_5_3A']:.4f} | FSC(4-2.8A)={relion3d_ng['all24']['mean_fsc_4_2.8A']:.4f} | "
        f"held22: res={relion3d_ng['held22']['final_resolution_A']:.3f} A FSC(4-2.8A)={relion3d_ng['held22']['mean_fsc_4_2.8A']:.4f} "
        f"(max reg resid={relion3d_ng['max_reg_residual_px']:.4f} px)",
        flush=True,
    )

    # Compute leave-one-movie-out (LOMO) jackknife SE for paired differences (NG - v1)
    n_f = len(relion3d_v1["lomo_folds"])
    jackknife = {}
    for key in ("final_resolution_A", "guinier_bfactor_A2", "mean_fsc_5_3A", "mean_fsc_4_2.8A", "mean_fsc_3.5_2.5A", "mean_fsc_unmasked_4_2.8A"):
        diffs = np.array(
            [ng_f[key] - v1_f[key] for ng_f, v1_f in zip(relion3d_ng["lomo_folds"], relion3d_v1["lomo_folds"])],
            dtype=np.float64,
        )
        full_diff = float(relion3d_ng["all24"][key] - relion3d_v1["all24"][key])
        mean_j = float(np.mean(diffs))
        se_j = float(np.sqrt(((n_f - 1.0) / n_f) * np.sum((diffs - mean_j) ** 2)))
        z_j = full_diff / max(se_j, 1e-12)
        jackknife[key] = {
            "v1_all24": float(relion3d_v1["all24"][key]),
            "ng_all24": float(relion3d_ng["all24"][key]),
            "diff_ng_minus_v1": full_diff,
            "lomo_jackknife_se": se_j,
            "z_score": float(z_j),
        }
        print(
            f"  LOMO {key:25s}: v1={relion3d_v1['all24'][key]:8.4f} NG={relion3d_ng['all24'][key]:8.4f} "
            f"diff={full_diff:+8.4f} +/- {se_j:.4f} (z={z_j:+.2f})",
            flush=True,
        )

    out = {
        "n_movies": len(per_movie),
        "apix": apix,
        "voltage": voltage,
        "dose_per_frame": dose_per_frame,
        "movies": per_movie,
        "relion5_3d": {
            "v1": relion3d_v1,
            "nextgen": relion3d_ng,
            "lomo_jackknife": jackknife,
        },
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(out, indent=2) + "\n")
    print(f"\nWrote complete 24-movie + RELION 5.0 3D benchmark to {args.out_json}", flush=True)


if __name__ == "__main__":
    main()
