#!/usr/bin/env python3
"""Head-to-head real-data benchmark on all 24 RELION 3.0 SPA tutorial movies.

Compares v0.1.0-rc2 CUDA vs nextgen_mc CUDA on GPU 3 across:
1. CTFFIND4 fit resolution (A) & cross-correlation score on all 24 movies (noDW & DW).
2. Radial Thon-ring excess oscillation power (10-3.5 A and 6-3.0 A).
3. Reference-free 2-way (even/odd) and 3-way (mod-3) independent thinned-subset
   FRC & SSNR = FRC / (1 - FRC) across resolution shells (10-6 A, 6-4 A, 4-3 A).
4. GPU compute & wall-clock runtime per movie.
"""

from __future__ import annotations

import argparse
import json
import os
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
from research.nextgen_mc.cuda.wrapper import get_cuda_backend
from research.nextgen_mc.io import MovieData, load_movie, parse_movies_star, write_mrc_2d
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction

TUTORIAL_DIR = Path("/home/alex/MotionCorr-standalone/relion30_tutorial")
CTFFIND_BIN = Path("/home/alex/relion-container-tests/bin/relion-container-bin-r2/ctffind")


def write_mrc_stack_f32(path: Path, stack: np.ndarray, apix: float) -> None:
    """Write a 3D float32 MRC stack (for thinned-subset v1 evaluation)."""
    import struct

    arr = np.ascontiguousarray(stack, dtype="<f4")
    nz, ny, nx = arr.shape
    dmin, dmax = float(arr.min()), float(arr.max())
    dmean = float(arr.mean(dtype=np.float64))
    rms = float(arr.std(dtype=np.float64))
    header = bytearray(1024)
    struct.pack_into("<4i", header, 0, nx, ny, nz, 2)
    struct.pack_into("<3i", header, 28, nx, ny, nz)
    struct.pack_into("<3f", header, 40, nx * apix, ny * apix, nz * apix)
    struct.pack_into("<3f", header, 52, 90.0, 90.0, 90.0)
    struct.pack_into("<3i", header, 64, 1, 2, 3)
    struct.pack_into("<3f", header, 76, dmin, dmax, dmean)
    struct.pack_into("<i", header, 108, 20140)
    header[208:212] = b"MAP "
    header[212:216] = bytes((0x44, 0x41, 0x00, 0x00))
    struct.pack_into("<f", header, 216, rms)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.write(header)
        arr.tofile(fh)


def run_ctffind4(
    mrc_path: Path,
    out_dir: Path,
    apix: float = 0.885,
    voltage: float = 200.0,
    cs: float = 1.4,
    amp_contrast: float = 0.1,
) -> Dict[str, float]:
    """Run CTFFIND4 inside the RELION container on a single 2D MRC micrograph."""
    out_dir.mkdir(parents=True, exist_ok=True)
    diag_mrc = out_dir / f"{mrc_path.stem}_ctf.mrc"
    diag_txt = out_dir / f"{mrc_path.stem}_ctf.txt"

    stdin_lines = [
        str(mrc_path),
        str(diag_mrc),
        f"{apix}",
        f"{voltage}",
        f"{cs}",
        f"{amp_contrast}",
        "512",       # spectrum box size
        "30.0",      # min resolution A
        "3.0",       # max resolution A
        "5000.0",    # min defocus A
        "50000.0",   # max defocus A
        "500.0",     # defocus search step A
        "no",        # known astigmatism?
        "yes",       # slower, more exhaustive search?
        "yes",       # restraint on astigmatism?
        "200.0",     # expected astigmatism A
        "no",        # additional phase shift?
        "no",        # expert options?
    ]
    env = os.environ.copy()
    # Ensure /mnt/clathrin is bound inside apptainer!
    env["RELION_CONTAINER_RUN_ARGS"] = (
        "--cleanenv --bind /home/alex/relion-container-tests:/home/alex/relion-container-tests "
        "--bind /mnt/clathrin:/mnt/clathrin "
        "--env HOME=/home/alex/relion-container-tests/cache/home "
        "--env TMPDIR=/home/alex/relion-container-tests/tmp/alex/manual"
    )
    proc = subprocess.run(
        [str(CTFFIND_BIN)],
        input="\n".join(stdin_lines) + "\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    if proc.returncode != 0 or not diag_txt.exists():
        raise RuntimeError(
            f"CTFFIND4 failed on {mrc_path} (rc={proc.returncode}): {proc.stdout[-800:]}"
        )

    # Parse final data line from CTFFIND4 diagnostic txt:
    # Columns: #1 mic_num, #2 df1, #3 df2, #4 azim, #5 phase, #6 cc, #7 fit_res_A
    data_line = None
    for line in diag_txt.read_text().splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            data_line = s
    if data_line is None:
        raise RuntimeError(f"Empty CTFFIND4 output: {diag_txt}")
    parts = [float(x) for x in data_line.split()]
    return {
        "df1_A": parts[1],
        "df2_A": parts[2],
        "azimuth_deg": parts[3],
        "cc": parts[5],
        "fit_res_A": parts[6],
    }


def radial_thon_ring_power(img: np.ndarray, apix: float = 0.885) -> Dict[str, float]:
    """Measure Thon-ring oscillatory power in 1D radial power spectrum (512x512 tiled PSD)."""
    a = np.asarray(img, dtype=np.float64)
    ny, nx = a.shape
    # Crop 128px interior margin to avoid border effects
    m = 128
    a = a[m : ny - m, m : nx - m]
    hy, hx = a.shape
    tile = 512
    stride = 256
    win = np.outer(np.hanning(tile), np.hanning(tile))

    psd = np.zeros((tile, tile // 2 + 1), dtype=np.float64)
    cnt = 0
    for y0 in range(0, hy - tile + 1, stride):
        for x0 in range(0, hx - tile + 1, stride):
            p = a[y0 : y0 + tile, x0 : x0 + tile]
            p = (p - p.mean()) * win
            F = np.fft.rfft2(p)
            psd += F.real * F.real + F.imag * F.imag
            cnt += 1
    psd /= max(1, cnt)

    # Radial average in spatial frequency k (1/A)
    ky = np.fft.fftfreq(tile)[:, None] / apix
    kx = np.fft.rfftfreq(tile)[None, :] / apix
    k = np.hypot(kx, ky)
    k_max = 0.5 / apix
    n_bins = tile // 2
    b_idx = np.clip((k / k_max * n_bins).astype(np.int32), 0, n_bins - 1)
    w_mult = np.full(psd.shape, 2.0)
    w_mult[:, 0] = 1.0
    w_mult[:, -1] = 1.0
    num = np.bincount(b_idx.ravel(), weights=(psd * w_mult).ravel(), minlength=n_bins)
    den = np.bincount(b_idx.ravel(), weights=w_mult.ravel(), minlength=n_bins)
    rad_p = num / np.maximum(den, 1.0)
    k_bins = (np.arange(n_bins) + 0.5) * (k_max / n_bins)

    # Work on log(rad_p) normalized by smooth baseline (moving median/Gaussian) to extract Thon ring contrast
    from scipy.ndimage import gaussian_filter1d

    log_p = np.log(np.maximum(rad_p, 1e-18))
    baseline = gaussian_filter1d(log_p, sigma=9.0, mode="nearest")
    osc = log_p - baseline  # zero-mean Thon ring oscillations!

    # Also compute excess linear power relative to high-k noise floor (k in [0.42, 0.48]/apix)
    noise_mask = (k_bins >= 0.42 / apix) & (k_bins <= 0.48 / apix)
    noise_floor = float(np.median(rad_p[noise_mask])) if noise_mask.any() else 1.0
    snr_p = np.maximum(0.0, rad_p / max(noise_floor, 1e-18) - 1.0)

    def _band_metrics(res_lo_A: float, res_hi_A: float) -> Tuple[float, float]:
        km = (k_bins >= 1.0 / res_lo_A) & (k_bins <= 1.0 / res_hi_A)
        if not km.any():
            return 0.0, 0.0
        return float(np.sqrt(np.mean(osc[km] ** 2))), float(np.mean(snr_p[km]))

    osc_10_35, excess_10_35 = _band_metrics(10.0, 3.5)
    osc_6_30, excess_6_30 = _band_metrics(6.0, 3.0)
    return {
        "thon_osc_rms_10_3.5A": osc_10_35,
        "thon_osc_rms_6_3.0A": osc_6_30,
        "excess_snr_10_3.5A": excess_10_35,
        "excess_snr_6_3.0A": excess_6_30,
    }


def _rigid_register_pair(a: np.ndarray, b: np.ndarray, apix: float = 0.885) -> Tuple[float, float]:
    """Find subpixel rigid translation (dx, dy) aligning b to a using low-k (< 1/8 A) cross-corr."""
    ny, nx = a.shape
    # Center crop 2048x2048 for fast exact rigid shift
    c = min(2048, ny - 256, nx - 256)
    y0, x0 = (ny - c) // 2, (nx - c) // 2
    pa = a[y0 : y0 + c, x0 : x0 + c].astype(np.float64)
    pb = b[y0 : y0 + c, x0 : x0 + c].astype(np.float64)
    win = np.outer(np.hanning(c), np.hanning(c))
    Fa = np.fft.rfft2((pa - pa.mean()) * win)
    Fb = np.fft.rfft2((pb - pb.mean()) * win)
    ky = np.fft.fftfreq(c)[:, None]
    kx = np.fft.rfftfreq(c)[None, :]
    k = np.hypot(kx, ky)
    bp = (k >= 0.004) & (k <= apix / 8.0)
    cross = Fb * np.conj(Fa) * bp
    cc = np.fft.irfft2(cross, s=(c, c))
    # Restrict search to +-32 px
    yy = np.minimum(np.arange(c), c - np.arange(c))[:, None]
    xx = np.minimum(np.arange(c), c - np.arange(c))[None, :]
    cc = np.where((yy <= 32) & (xx <= 32), cc, -np.inf)
    idx = int(np.argmax(cc))
    py, px = divmod(idx, c)
    # 3x3 subpixel refinement
    ym, yp = (py - 1) % c, (py + 1) % c
    xm, xp = (px - 1) % c, (px + 1) % c
    pk = float(cc[py, px])
    dy = 0.5 * (cc[ym, px] - cc[yp, px]) / min(-1e-12, cc[ym, px] - 2 * pk + cc[yp, px])
    dx = 0.5 * (cc[py, xm] - cc[py, xp]) / min(-1e-12, cc[py, xm] - 2 * pk + cc[py, xp])
    sy = (py - c if py > c // 2 else py) + float(np.clip(dy, -0.5, 0.5))
    sx = (px - c if px > c // 2 else px) + float(np.clip(dx, -0.5, 0.5))
    return sx, sy


def pair_frc_ssnr(
    a: np.ndarray,
    b: np.ndarray,
    apix: float = 0.885,
    bands_A: Tuple[Tuple[float, float], ...] = ((15.0, 8.0), (8.0, 5.0), (5.0, 3.5), (3.5, 2.5)),
) -> Dict[str, float]:
    """Compute reference-free FRC and SSNR = FRC / (1 - FRC) between two independent half-micrographs."""
    dx, dy = _rigid_register_pair(a, b, apix=apix)
    m = 160
    pa = a[m:-m, m:-m].astype(np.float64)
    pb = b[m:-m, m:-m].astype(np.float64)
    ny, nx = pa.shape
    win = np.outer(np.hanning(ny), np.hanning(nx))
    Fa = np.fft.rfft2((pa - pa.mean()) * win)
    Fb = np.fft.rfft2((pb - pb.mean()) * win)
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    # Align Fb by +dx, +dy so Fb matches Fa
    Fb = Fb * np.exp(2j * np.pi * (kx * dx + ky * dy))

    k_inv_A = np.hypot(kx, ky) / apix
    w_mult = np.full(Fa.shape, 2.0)
    w_mult[:, 0] = 1.0
    if nx % 2 == 0:
        w_mult[:, -1] = 1.0

    out: Dict[str, float] = {"reg_shift_px": float(np.hypot(dx, dy))}
    for r_lo, r_hi in bands_A:
        mask = (k_inv_A >= 1.0 / r_lo) & (k_inv_A < 1.0 / r_hi)
        ab = float(np.sum(w_mult[mask] * (Fa[mask] * np.conj(Fb[mask])).real))
        aa = float(np.sum(w_mult[mask] * (Fa[mask].real ** 2 + Fa[mask].imag ** 2)))
        bb = float(np.sum(w_mult[mask] * (Fb[mask].real ** 2 + Fb[mask].imag ** 2)))
        frc = ab / max(1e-18, np.sqrt(aa * bb))
        ssnr = max(0.0, frc) / max(1e-6, 1.0 - max(0.0, frc))
        tag = f"{r_lo:g}_{r_hi:g}A"
        out[f"frc_{tag}"] = float(frc)
        out[f"ssnr_{tag}"] = float(ssnr)
    return out


def run_v1_single(
    v1_bin: Path,
    movie_path: Path,
    gain_path: Optional[Path],
    out_dir: Path,
    apix: float,
    voltage: float,
    dose_per_frame: float,
    n_frames: int,
    do_dw: bool = True,
    skip_defect: bool = False,
    pre_exposure: float = 0.0,
) -> Tuple[Path, Optional[Path], float]:
    """Run v0.1.0-rc2 CUDA on one movie via a temporary 1-row STAR file."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    star_path = out_dir / "one.star"
    star_path.write_text(
        "# version 30001\n\ndata_optics\n\nloop_\n"
        "_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n"
        "_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n"
        "_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\n"
        f"opticsGroup1 1 {apix} {voltage} 1.4 0.1\n\n"
        "# version 30001\n\ndata_movies\n\nloop_\n"
        "_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n"
        f"{movie_path.resolve()} 1\n"
    )
    run_out = out_dir / "mc_out"
    cmd = [
        str(v1_bin),
        "--i", str(star_path),
        "--o", str(run_out),
        "--use_own",
        "--gpu", "0",
        "--j", "8",
        "--patch_x", "5",
        "--patch_y", "5",
        "--bfactor", "150",
        "--seed", "1",
        "--skip_logfile",
        "--first_frame_sum", "1",
        "--last_frame_sum", str(n_frames),
    ]
    if gain_path is not None:
        cmd += ["--gainref", str(gain_path.resolve())]
    if do_dw:
        cmd += ["--dose_weighting", "--dose_per_frame", str(dose_per_frame), "--save_noDW"]
        if pre_exposure > 0.0:
            cmd += ["--preexposure", f"{pre_exposure:.6f}"]
    if skip_defect:
        cmd.append("--skip_defect")

    t0 = time.perf_counter()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    elapsed = time.perf_counter() - t0
    (out_dir / "v1.log").write_text(proc.stdout)
    if proc.returncode != 0:
        raise RuntimeError(f"v1 failed on {movie_path}: {proc.stdout[-800:]}")

    # RELION/MotionCorr naming with --dose_weighting --save_noDW:
    #   *_noDW.mrc = non-dose-weighted sum
    #   *.mrc (without _noDW/_PS) = dose-weighted sum
    all_mrcs = sorted(run_out.rglob("*.mrc"))
    if do_dw:
        nodw_mrcs = [p for p in all_mrcs if p.name.endswith("_noDW.mrc")]
        dw_mrcs = [
            p for p in all_mrcs
            if not p.name.endswith("_noDW.mrc") and not p.name.endswith("_PS.mrc")
        ]
    else:
        nodw_mrcs = [p for p in all_mrcs if not p.name.endswith("_PS.mrc")]
        dw_mrcs = []
    if not nodw_mrcs:
        raise RuntimeError(f"No v1 noDW MRC found in {run_out}: {all_mrcs}")
    return nodw_mrcs[0], (dw_mrcs[0] if dw_mrcs else None), elapsed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v1-binary", type=Path, required=True)
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--out-json", type=Path, required=True)
    ap.add_argument("--n-thinned", type=int, default=24, help="Number of movies for 2-way & 3-way thinned SSNR")
    ap.add_argument("--thinned-only", action="store_true", help="Run only the matched-gauge/matched-preexposure thinned SSNR subset")
    args = ap.parse_args()

    optics, movie_paths = parse_movies_star(TUTORIAL_DIR / "movies.star")
    gain_path = TUTORIAL_DIR / "Movies" / "gain.mrc"
    apix = float(optics["pixel_size"])
    voltage = float(optics["voltage"])
    cs = float(optics["cs"])
    amp_c = float(optics["amplitude_contrast"])
    dose_per_frame = 1.277

    cuda_backend = get_cuda_backend(device_id=0)
    print(f"Tutorial 24 benchmark | movies={len(movie_paths)} | CUDA={cuda_backend is not None}", flush=True)

    work = args.scratch / "tutorial_24"
    work.mkdir(parents=True, exist_ok=True)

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
    # Matched frame0 gauge for thinned-subset cross-frame SSNR (identical to v1's frame0 gauge)
    ng_thin_cfg = MotionCorrConfig(
        spatial_kind="bspline",
        temporal_kind="relaxation",
        bspline_grid=5,
        do_dose_weighting=True,
        use_velocity_blur=True,
        use_uncertainty_envelope=True,
        use_dose_envelope_in_align=True,
        remove_fixed_pattern=True,
        output_gauge="frame0",
        use_cuda=(cuda_backend is not None),
    )

    if args.thinned_only:
        thin_results = []
        for idx, mpath in enumerate(movie_paths[: args.n_thinned]):
            stem = mpath.stem
            print(f"\n[Thinned {idx + 1:02d}/{args.n_thinned}] {mpath.name}", flush=True)
            movie = load_movie(
                mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
                dose_per_frame=dose_per_frame, skip_defect=False,
            )
            tmp_thin = work / "thinned_fair_tmp" / stem
            tmp_thin.mkdir(parents=True, exist_ok=True)

            v1_halves_dw, ng_halves_dw = [], []
            v1_halves_nodw, ng_halves_nodw = [], []
            for h_idx in (0, 1):
                sub_frames = np.ascontiguousarray(movie.frames[h_idx::2], dtype=np.float32)
                sub_mrc = tmp_thin / f"half_{h_idx}.mrcs"
                write_mrc_stack_f32(sub_mrc, sub_frames, apix)
                pre_exp = h_idx * dose_per_frame

                v1_h_nodw, v1_h_dw, _ = run_v1_single(
                    args.v1_binary, sub_mrc, None, tmp_thin / f"v1_h{h_idx}",
                    apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 2.0,
                    n_frames=sub_frames.shape[0], do_dw=True, skip_defect=True,
                    pre_exposure=pre_exp,
                )
                v1_halves_nodw.append(read_mrc(v1_h_nodw)[0][0])
                v1_halves_dw.append(read_mrc(v1_h_dw)[0][0])

                sub_movie = MovieData(
                    frames=sub_frames, pixel_size=apix, voltage=voltage,
                    dose_per_frame=dose_per_frame * 2.0, pre_exposure=pre_exp,
                )
                ng_h = run_motion_correction(sub_movie, ng_thin_cfg, cuda_backend=cuda_backend)
                ng_halves_nodw.append(ng_h.stage3.micrograph_nodw)
                ng_halves_dw.append(ng_h.stage3.micrograph_dw)

            thin_2way = {
                "v1_nodw": pair_frc_ssnr(v1_halves_nodw[0], v1_halves_nodw[1], apix=apix),
                "ng_nodw": pair_frc_ssnr(ng_halves_nodw[0], ng_halves_nodw[1], apix=apix),
                "v1_dw": pair_frc_ssnr(v1_halves_dw[0], v1_halves_dw[1], apix=apix),
                "ng_dw": pair_frc_ssnr(ng_halves_dw[0], ng_halves_dw[1], apix=apix),
            }

            v1_thirds_dw, ng_thirds_dw = [], []
            for k_idx in (0, 1, 2):
                sub_frames = np.ascontiguousarray(movie.frames[k_idx::3], dtype=np.float32)
                sub_mrc = tmp_thin / f"third_{k_idx}.mrcs"
                write_mrc_stack_f32(sub_mrc, sub_frames, apix)
                pre_exp = k_idx * dose_per_frame

                _, v1_t_dw, _ = run_v1_single(
                    args.v1_binary, sub_mrc, None, tmp_thin / f"v1_t{k_idx}",
                    apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 3.0,
                    n_frames=sub_frames.shape[0], do_dw=True, skip_defect=True,
                    pre_exposure=pre_exp,
                )
                v1_thirds_dw.append(read_mrc(v1_t_dw)[0][0])

                sub_movie = MovieData(
                    frames=sub_frames, pixel_size=apix, voltage=voltage,
                    dose_per_frame=dose_per_frame * 3.0, pre_exposure=pre_exp,
                )
                ng_t = run_motion_correction(sub_movie, ng_thin_cfg, cuda_backend=cuda_backend)
                ng_thirds_dw.append(ng_t.stage3.micrograph_dw)

            def _avg_3way_fair(imgs: List[np.ndarray]) -> Dict[str, float]:
                pairs_m = [
                    pair_frc_ssnr(imgs[0], imgs[1], apix=apix),
                    pair_frc_ssnr(imgs[0], imgs[2], apix=apix),
                    pair_frc_ssnr(imgs[1], imgs[2], apix=apix),
                ]
                return {k: float(np.mean([p[k] for p in pairs_m])) for k in pairs_m[0]}

            thin_3way = {
                "v1_dw": _avg_3way_fair(v1_thirds_dw),
                "ng_dw": _avg_3way_fair(ng_thirds_dw),
            }
            shutil.rmtree(tmp_thin, ignore_errors=True)
            thin_results.append({
                "movie": mpath.name,
                "gauge": "frame0_matched",
                "preexposure_matched": True,
                "thinned_2way": thin_2way,
                "thinned_3way": thin_3way,
            })
            print(
                f"  2-way DW SSNR(8-5A / 5-3.5A): v1={thin_2way['v1_dw']['ssnr_8_5A']:.4f}/{thin_2way['v1_dw']['ssnr_5_3.5A']:.4f} "
                f"vs NG={thin_2way['ng_dw']['ssnr_8_5A']:.4f}/{thin_2way['ng_dw']['ssnr_5_3.5A']:.4f} | "
                f"3-way DW SSNR(8-5A / 5-3.5A): v1={thin_3way['v1_dw']['ssnr_8_5A']:.4f}/{thin_3way['v1_dw']['ssnr_5_3.5A']:.4f} "
                f"vs NG={thin_3way['ng_dw']['ssnr_8_5A']:.4f}/{thin_3way['ng_dw']['ssnr_5_3.5A']:.4f}",
                flush=True,
            )
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps({
            "n_movies": len(thin_results),
            "gauge": "frame0_matched",
            "preexposure_matched": True,
            "movies": thin_results,
        }, indent=2) + "\n")
        print(f"\nWrote fair matched-gauge thinned SSNR results to {args.out_json}", flush=True)
        return

    per_movie_results = []
    for idx, mpath in enumerate(movie_paths):
        stem = mpath.stem
        print(f"\n[{idx + 1:02d}/{len(movie_paths)}] {mpath.name}", flush=True)

        # 1. Run v1 CUDA on full 24-frame movie
        v1_nodw_path, v1_dw_path, v1_sec = run_v1_single(
            args.v1_binary, mpath, gain_path, work / "v1" / stem,
            apix=apix, voltage=voltage, dose_per_frame=dose_per_frame, n_frames=24, do_dw=True,
        )

        # 2. Run nextgen_mc CUDA on full 24-frame movie
        t_ng_start = time.perf_counter()
        movie = load_movie(
            mpath, gain_path=gain_path, pixel_size=apix, voltage=voltage,
            dose_per_frame=dose_per_frame, skip_defect=False,
        )
        t_io = time.perf_counter() - t_ng_start
        ng_res = run_motion_correction(movie, ng_cfg, cuda_backend=cuda_backend)
        ng_wall = time.perf_counter() - t_ng_start

        ng_dir = work / "nextgen" / stem
        ng_nodw_path = ng_dir / f"{stem}.mrc"
        ng_dw_path = ng_dir / f"{stem}_DW.mrc"
        write_mrc_2d(ng_nodw_path, ng_res.stage3.micrograph_nodw, pixel_size=apix)
        write_mrc_2d(ng_dw_path, ng_res.stage3.micrograph_dw, pixel_size=apix)
        write_mrc_2d(ng_dir / f"{stem}_coverage.mrc", ng_res.stage3.coverage_mask, pixel_size=apix)
        write_mrc_2d(ng_dir / f"{stem}_Bmot.mrc", ng_res.stage2.b_mot_grid, pixel_size=apix)

        # 3. CTFFIND4 on noDW (standard cryo-EM practice) and DW
        ctf_v1_nodw = run_ctffind4(v1_nodw_path, work / "ctffind" / "v1_nodw", apix, voltage, cs, amp_c)
        ctf_ng_nodw = run_ctffind4(ng_nodw_path, work / "ctffind" / "ng_nodw", apix, voltage, cs, amp_c)
        ctf_v1_dw = run_ctffind4(v1_dw_path, work / "ctffind" / "v1_dw", apix, voltage, cs, amp_c)
        ctf_ng_dw = run_ctffind4(ng_dw_path, work / "ctffind" / "ng_dw", apix, voltage, cs, amp_c)

        # 4. Radial Thon-ring signal power
        v1_nodw_img, _ = read_mrc(v1_nodw_path)
        v1_dw_img, _ = read_mrc(v1_dw_path)
        thon_v1_nodw = radial_thon_ring_power(v1_nodw_img[0], apix=apix)
        thon_ng_nodw = radial_thon_ring_power(ng_res.stage3.micrograph_nodw, apix=apix)
        thon_v1_dw = radial_thon_ring_power(v1_dw_img[0], apix=apix)
        thon_ng_dw = radial_thon_ring_power(ng_res.stage3.micrograph_dw, apix=apix)

        # 5. Reference-free 2-way (even/odd) and 3-way (mod-3) thinned-subset SSNR
        thin_2way = {}
        thin_3way = {}
        if idx < args.n_thinned:
            # Reuse already-loaded gain-corrected frames (exact same input to both v1 & nextgen!)
            tmp_thin = work / "thinned_tmp" / stem
            tmp_thin.mkdir(parents=True, exist_ok=True)

            # 2-way: even (0,2,4...) vs odd (1,3,5...)
            v1_halves_dw, ng_halves_dw = [], []
            v1_halves_nodw, ng_halves_nodw = [], []
            for h_idx in (0, 1):
                sub_frames = np.ascontiguousarray(movie.frames[h_idx::2], dtype=np.float32)
                sub_mrc = tmp_thin / f"half_{h_idx}.mrcs"
                write_mrc_stack_f32(sub_mrc, sub_frames, apix)

                # v1 on half-movie (no gainref since already gain-corrected & defect-cleaned; matched preexposure)
                v1_h_nodw, v1_h_dw, _ = run_v1_single(
                    args.v1_binary, sub_mrc, None, tmp_thin / f"v1_h{h_idx}",
                    apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 2.0,
                    n_frames=sub_frames.shape[0], do_dw=True, skip_defect=True,
                    pre_exposure=h_idx * dose_per_frame,
                )
                v1_halves_nodw.append(read_mrc(v1_h_nodw)[0][0])
                v1_halves_dw.append(read_mrc(v1_h_dw)[0][0])

                # nextgen on half-movie (matched frame0 gauge & preexposure)
                sub_movie = MovieData(
                    frames=sub_frames, pixel_size=apix, voltage=voltage,
                    dose_per_frame=dose_per_frame * 2.0, pre_exposure=h_idx * dose_per_frame,
                )
                ng_h = run_motion_correction(sub_movie, ng_thin_cfg, cuda_backend=cuda_backend)
                ng_halves_nodw.append(ng_h.stage3.micrograph_nodw)
                ng_halves_dw.append(ng_h.stage3.micrograph_dw)

            thin_2way = {
                "v1_nodw": pair_frc_ssnr(v1_halves_nodw[0], v1_halves_nodw[1], apix=apix),
                "ng_nodw": pair_frc_ssnr(ng_halves_nodw[0], ng_halves_nodw[1], apix=apix),
                "v1_dw": pair_frc_ssnr(v1_halves_dw[0], v1_halves_dw[1], apix=apix),
                "ng_dw": pair_frc_ssnr(ng_halves_dw[0], ng_halves_dw[1], apix=apix),
            }

            # 3-way: mod-3 subsets (8 frames each)
            v1_thirds_dw, ng_thirds_dw = [], []
            for k_idx in (0, 1, 2):
                sub_frames = np.ascontiguousarray(movie.frames[k_idx::3], dtype=np.float32)
                sub_mrc = tmp_thin / f"third_{k_idx}.mrcs"
                write_mrc_stack_f32(sub_mrc, sub_frames, apix)

                _, v1_t_dw, _ = run_v1_single(
                    args.v1_binary, sub_mrc, None, tmp_thin / f"v1_t{k_idx}",
                    apix=apix, voltage=voltage, dose_per_frame=dose_per_frame * 3.0,
                    n_frames=sub_frames.shape[0], do_dw=True, skip_defect=True,
                    pre_exposure=k_idx * dose_per_frame,
                )
                v1_thirds_dw.append(read_mrc(v1_t_dw)[0][0])

                sub_movie = MovieData(
                    frames=sub_frames, pixel_size=apix, voltage=voltage,
                    dose_per_frame=dose_per_frame * 3.0, pre_exposure=k_idx * dose_per_frame,
                )
                ng_t = run_motion_correction(sub_movie, ng_thin_cfg, cuda_backend=cuda_backend)
                ng_thirds_dw.append(ng_t.stage3.micrograph_dw)

            def _avg_3way(imgs: List[np.ndarray]) -> Dict[str, float]:
                pairs_m = [
                    pair_frc_ssnr(imgs[0], imgs[1], apix=apix),
                    pair_frc_ssnr(imgs[0], imgs[2], apix=apix),
                    pair_frc_ssnr(imgs[1], imgs[2], apix=apix),
                ]
                return {k: float(np.mean([p[k] for p in pairs_m])) for k in pairs_m[0]}

            thin_3way = {
                "v1_dw": _avg_3way(v1_thirds_dw),
                "ng_dw": _avg_3way(ng_thirds_dw),
            }

            # Clean up large temporary thinned stacks to save disk
            shutil.rmtree(tmp_thin, ignore_errors=True)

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
                "io_sec": t_io,
                "compute_sec": ng_res.timings_sec["total_compute"],
                "wall_sec": ng_wall,
                "timings": ng_res.timings_sec,
                "ctffind_nodw": ctf_ng_nodw,
                "ctffind_dw": ctf_ng_dw,
                "thon_nodw": thon_ng_nodw,
                "thon_dw": thon_ng_dw,
                "b_mot_mean_A2": ng_res.stage2.b_mot_mean,
                "b_mot_max_A2": ng_res.stage2.b_mot_max,
                "alpha_local": ng_res.stage2.alpha_local,
                "fixed_pattern_rms_rel": ng_res.stage1.fixed_pattern_rms_rel,
                "coverage_min": float(ng_res.stage3.coverage_mask.min()),
                "coverage_frac_full": float(np.mean(ng_res.stage3.coverage_mask >= 0.999)),
            },
            "thinned_2way": thin_2way,
            "thinned_3way": thin_3way,
        }
        per_movie_results.append(rec)
        print(
            f"  v1: {v1_sec:.2f}s | CTFFIND noDW={ctf_v1_nodw['fit_res_A']:.2f}A (CC={ctf_v1_nodw['cc']:.4f}) DW={ctf_v1_dw['fit_res_A']:.2f}A\n"
            f"  NG: compute={ng_res.timings_sec['total_compute']:.2f}s wall={ng_wall:.2f}s | CTFFIND noDW={ctf_ng_nodw['fit_res_A']:.2f}A (CC={ctf_ng_nodw['cc']:.4f}) DW={ctf_ng_dw['fit_res_A']:.2f}A | B_mot={ng_res.stage2.b_mot_mean:.3f}A^2",
            flush=True,
        )
        if thin_2way:
            print(
                f"  2-way DW SSNR(8-5A / 5-3.5A): v1={thin_2way['v1_dw']['ssnr_8_5A']:.4f}/{thin_2way['v1_dw']['ssnr_5_3.5A']:.4f} "
                f"vs NG={thin_2way['ng_dw']['ssnr_8_5A']:.4f}/{thin_2way['ng_dw']['ssnr_5_3.5A']:.4f} | "
                f"3-way DW SSNR(8-5A / 5-3.5A): v1={thin_3way['v1_dw']['ssnr_8_5A']:.4f}/{thin_3way['v1_dw']['ssnr_5_3.5A']:.4f} "
                f"vs NG={thin_3way['ng_dw']['ssnr_8_5A']:.4f}/{thin_3way['ng_dw']['ssnr_5_3.5A']:.4f}",
                flush=True,
            )

    # Aggregate summary
    out = {
        "n_movies": len(per_movie_results),
        "apix": apix,
        "voltage": voltage,
        "dose_per_frame": dose_per_frame,
        "movies": per_movie_results,
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(out, indent=2) + "\n")
    print(f"\nWrote 24-movie tutorial benchmark to {args.out_json}", flush=True)


if __name__ == "__main__":
    main()
