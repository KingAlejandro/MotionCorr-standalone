#!/usr/bin/env python3
"""Empirical-Bayes / Wiener residual gain refinement for detector fixed patterns.

Every movie recorded on a single detector shares the multiplicative residual
error of the supplied gain reference, while the specimen is uncorrelated across
movies. Using only a training set of movies, this tool:

  1. Masks dead pixels (zero raw counts across all training movies) and severe
     persistent defect outliers (|mean_r| > z_defect * sigma_noise_MAD) by
     setting gain = 0 in the output MRC so MotionCorr's existing defect_premask
     replaces them from valid neighbors instead of amplifying or smearing them.
  2. Estimates the normalized gain-corrected residual
         r_m = S_m / LowPass(S_m) - 1
     on clean valid pixels, using a masked Gaussian low-pass envelope.
  3. Applies split-half empirical-Bayes Wiener shrinkage in 2D Fourier space:
       - separate scalar Wiener weights for the kx = 0 column-stripe axis and
         the ky = 0 row-stripe axis (when --no-axis-wiener is not set);
       - radial shell Wiener weights for off-axis frequencies.
     Each spectral group is gated by its analytical null standard error under
     H0 (no shared fixed pattern) with threshold --z-gate, so on an exact-gain
     dataset the filter collapses to identically zero and returns the input
     gain unchanged.

Subcommands
  sums   Compute per-movie float64 raw count sums in gain storage coordinates.
  build  Build refined gain(s): --mode all (one gain) or --mode loo (one gain
         per movie, strictly excluding that movie from mask and filter estimation).
  check  Evaluate refined gain(s) out-of-sample against the original gain using
         split-half remaining fixed-pattern covariance and total pixel variance.

Coordinates: MotionCorr applies an MRC gain in RELION image coordinates, where
TIFF rows are stored bottom-up. ``sums`` therefore flips TIFF rows and keeps
MRC rows, verifying the orientation by minimizing gain-corrected variance. Only
--gain_rot 0 --gain_flip 0 is supported; output gains preserve the input header.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

import numpy as np

HOT_SIGMA = 6.0  # MotionCorr's hot-pixel threshold on the unaligned sum


# ----------------------------------------------------------------- MRC I/O --

def read_mrc(path: str | Path) -> tuple[np.ndarray, bytes]:
    """Return (data (nz, ny, nx) float32, header bytes including extended header)."""
    raw = Path(path).read_bytes()
    nx, ny, nz, mode = struct.unpack_from("<4i", raw, 0)
    nsymbt = struct.unpack_from("<i", raw, 92)[0]
    dtype = {0: np.int8, 1: np.int16, 2: np.float32, 6: np.uint16}[mode]
    off = 1024 + nsymbt
    data = np.frombuffer(raw, dtype=dtype, count=nx * ny * nz, offset=off)
    return data.reshape(nz, ny, nx).astype(np.float32), raw[:off]


def write_gain_like(path: str | Path, header: bytes, gain: np.ndarray) -> None:
    """Write a float32 2D gain preserving header geometry; update stats."""
    h = bytearray(header)
    nx, ny, nz, mode = struct.unpack_from("<4i", h, 0)
    if mode != 2 or nz != 1 or gain.shape != (ny, nx):
        raise ValueError("gain header must be mode 2, nz 1 and match the gain shape")
    g = np.ascontiguousarray(gain, dtype="<f4")
    struct.pack_into("<3f", h, 76, float(g.min()), float(g.max()), float(g.mean(dtype=np.float64)))
    struct.pack_into("<f", h, 216, float(g.std(dtype=np.float64)))
    out = Path(path)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(bytes(h))
        fh.write(g.tobytes())
    tmp.replace(out)


# ------------------------------------------------------------ movie sums --

ORIENT = {
    "as_is": lambda a: a,
    "flip_y": lambda a: a[::-1],
    "flip_x": lambda a: a[:, ::-1],
    "rot180": lambda a: a[::-1, ::-1],
}


def movie_sum(path: str | Path) -> tuple[np.ndarray, str, int]:
    """Raw count sum over frames in file row order, float64."""
    p = str(path)
    if p.endswith((".tif", ".tiff")):
        import tifffile
        with tifffile.TiffFile(p) as t:
            acc = None
            for page in t.pages:
                f = page.asarray().astype(np.float64)
                acc = f if acc is None else acc + f
        return acc, "flip_y", len(t.pages)
    if p.endswith((".mrc", ".mrcs")):
        d, _ = read_mrc(p)
        return d.astype(np.float64).sum(0), "as_is", d.shape[0]
    raise ValueError(f"unsupported movie format (TIFF/MRC only): {p}")


def orientation_check(raw_sum: np.ndarray, gain: np.ndarray) -> dict[str, float]:
    """Variance of the gain-corrected sum per orientation; the true one is smallest."""
    return {k: float((f(raw_sum) * gain).var()) for k, f in ORIENT.items()
            if f(raw_sum).shape == gain.shape}


# --------------------------------------------------------- estimation core --

def gaussian_lowpass(img: np.ndarray, sigma: float) -> np.ndarray:
    """Periodic Gaussian low-pass via FFT (sigma in pixels)."""
    ny, nx = img.shape
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    h = np.exp(-2.0 * (np.pi * sigma) ** 2 * (kx * kx + ky * ky))
    return np.fft.irfft2(np.fft.rfft2(img) * h, s=img.shape)


def hot_mask(corrected_sum: np.ndarray, valid: np.ndarray) -> np.ndarray:
    v = corrected_sum[valid]
    return corrected_sum > v.mean() + HOT_SIGMA * v.std()


def normalised_residual(corrected_sum: np.ndarray, valid: np.ndarray, sigma: float) -> np.ndarray:
    """r = S / LowPass(S) - 1 on valid pixels (masked normalized convolution), 0 elsewhere."""
    w = valid.astype(np.float64)
    lp = gaussian_lowpass(corrected_sum * w, sigma) / np.maximum(gaussian_lowpass(w, sigma), 1e-6)
    r = np.zeros_like(corrected_sum, dtype=np.float64)
    ok = valid & (lp > 0)
    r[ok] = corrected_sum[ok] / lp[ok] - 1.0
    return r


def radial_index(shape: tuple[int, int], nbins: int) -> np.ndarray:
    ny, nx = shape
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    k = np.sqrt(kx * kx + ky * ky) / np.sqrt(0.5)
    return np.minimum((k * nbins).astype(np.int64), nbins - 1)


def halfplane_weight(shape: tuple[int, int]) -> np.ndarray:
    nx = shape[1]
    nfx = nx // 2 + 1
    w = np.full(nfx, 2.0)
    w[0] = 1.0
    if nx % 2 == 0:
        w[-1] = 1.0
    return np.broadcast_to(w[None, :], (shape[0], nfx))


def _group_wiener(cross_sum: float, noise_sum: float, w_sum: float,
                  half_scale: float, z_gate: float) -> tuple[float, float, float]:
    """Return (weight, z_score, se_null) for a spectral group under H0.

    By Parseval symmetry over an orthogonal real subspace spanning ``w_sum``
    full-DFT bins, Var_H0(sum w_m c_m) = half_scale * w_sum * n_mean^2.
    Using ``w_sum`` (instead of 0.5 * sum w_m^2) handles conjugate-paired bins
    on kx = 0 and kx = nx/2 as well as purely real DC/Nyquist bins exactly.
    """
    if w_sum <= 0.0 or noise_sum <= 0.0:
        return 0.0, 0.0, 0.0
    n_mean = noise_sum / w_sum
    se_null = np.sqrt(half_scale * w_sum) * n_mean
    z = cross_sum / se_null if se_null > 0.0 else 0.0
    if cross_sum <= 0.0 or z < z_gate:
        return 0.0, float(z), float(se_null)
    return float(cross_sum / (cross_sum + noise_sum)), float(z), float(se_null)


def wiener_filter_2d(
    res_a: np.ndarray,
    res_b: np.ndarray,
    n_halves: tuple[int, int],
    nbins: int = 64,
    axis_wiener: bool = True,
    z_gate: float = 4.0,
) -> tuple[np.ndarray, dict]:
    """Compute 2D empirical-Bayes Wiener filter with optional row/col axis terms.

    res_a, res_b are means of disjoint training movie halves of sizes na, nb.
    Under H0 (no shared fixed pattern), each group's cross-power sum is tested
    against its analytical null SE; groups below ``z_gate`` receive weight 0.
    """
    na, nb = n_halves
    nt = float(na + nb)
    nf_scale = (na * nb) / (nt * nt)
    half_scale = (nt * nt) / float(na * nb)  # = 1 / nf_scale

    A = np.fft.rfft2(res_a)
    B = np.fft.rfft2(res_b)
    idx = radial_index(res_a.shape, nbins)
    w = halfplane_weight(res_a.shape)
    c_map = (A * np.conj(B)).real
    n_map = (np.abs(A - B) ** 2) * nf_scale

    dc = np.zeros(A.shape, dtype=bool)
    dc[0, 0] = True
    axis_kx0 = np.zeros(A.shape, dtype=bool)
    axis_kx0[1:, 0] = True
    axis_ky0 = np.zeros(A.shape, dtype=bool)
    axis_ky0[0, 1:] = True
    axis_mask = (axis_kx0 | axis_ky0) if axis_wiener else np.zeros(A.shape, dtype=bool)

    rad_mask = (~dc) & (~axis_mask)
    r_idx = idx[rad_mask]
    r_w = w[rad_mask]
    cross_r = np.bincount(r_idx, r_w * c_map[rad_mask], nbins)
    noise_r = np.bincount(r_idx, r_w * n_map[rad_mask], nbins)
    w_r = np.bincount(r_idx, r_w, nbins)

    filt_r = np.zeros(nbins, dtype=np.float64)
    z_r = np.zeros(nbins, dtype=np.float64)
    for b in range(nbins):
        filt_r[b], z_r[b], _ = _group_wiener(
            float(cross_r[b]), float(noise_r[b]), float(w_r[b]),
            half_scale, z_gate,
        )

    filt2d = filt_r[idx]
    filt2d[0, 0] = 0.0

    axis_info = {}
    if axis_wiener:
        for m_ax, key in ((axis_kx0, "col_kx0"), (axis_ky0, "row_ky0")):
            cs = float((w[m_ax] * c_map[m_ax]).sum())
            ns = float((w[m_ax] * n_map[m_ax]).sum())
            ws = float(w[m_ax].sum())
            wt, z, _ = _group_wiener(cs, ns, ws, half_scale, z_gate)
            filt2d[m_ax] = wt
            axis_info[key] = {
                "weight": wt,
                "z_score": z,
                "signal_sum": cs,
                "noise_full_sum": ns,
            }

    tot_sig = max(float((w[~dc] * c_map[~dc]).sum()), 0.0)
    tot_noise = float((w[~dc] * n_map[~dc]).sum())
    # Power-weighted mean Wiener weight over positive signal energy
    sig_pos = np.maximum(c_map, 0.0) * w
    sig_pos[0, 0] = 0.0
    sig_pos_sum = float(sig_pos.sum())
    mean_w = float((sig_pos * filt2d).sum() / sig_pos_sum) if sig_pos_sum > 0 else 0.0
    any_nonzero = bool(np.any(filt2d > 0.0))

    info = {
        "n_bins": nbins,
        "z_gate": z_gate,
        "axis_wiener": axis_wiener,
        "any_active_weight": any_nonzero,
        "signal_total_power": tot_sig,
        "noise_full_total_power": tot_noise,
        "mean_wiener_weight": mean_w,
        "axes": axis_info,
        "shells": {
            "signal": (cross_r / np.maximum(w_r, 1.0)).tolist(),
            "noise_full": (noise_r / np.maximum(w_r, 1.0)).tolist(),
            "z_score": z_r.tolist(),
            "filter": filt_r.tolist(),
        },
    }
    return filt2d, info


def mad_noise_std(res_a: np.ndarray, res_b: np.ndarray, valid: np.ndarray,
                  n_halves: tuple[int, int]) -> float:
    """Robust MAD estimate of noise std of the full training mean on valid pixels."""
    na, nb = n_halves
    nt = float(na + nb)
    scale = np.sqrt((na * nb) / (nt * nt))
    diff = (res_a[valid] - res_b[valid]) * scale
    med = float(np.median(diff))
    return float(1.4826 * np.median(np.abs(diff - med)))


def refine_gain_from_training(
    raw_sums: list[np.ndarray],
    gain: np.ndarray,
    train_idx: list[int],
    sigma: float = 32.0,
    nbins: int = 64,
    shrink: bool = True,
    axis_wiener: bool = True,
    defect_mask: bool = True,
    z_gate: float = 4.0,
    z_defect: float = 6.5,
) -> tuple[np.ndarray, dict]:
    """Estimate refined gain from ``train_idx`` movies only (zero leakage)."""
    train_idx = list(train_idx)
    if len(train_idx) < 2:
        raise ValueError("need at least two training movies")

    base_valid = gain > 0
    v_hot = base_valid.copy()
    corrected_train = []
    for i in train_idx:
        c = raw_sums[i] * gain
        corrected_train.append(c)
        v_hot &= ~hot_mask(c, base_valid)

    # Initial residuals on v_hot (used for MAD noise floor and outlier detection).
    res_init = [normalised_residual(c, v_hot, sigma) for c in corrected_train]
    ha_pos = list(range(0, len(train_idx), 2))
    hb_pos = list(range(1, len(train_idx), 2))
    na, nb = len(ha_pos), len(hb_pos)
    a0 = np.mean([res_init[p] for p in ha_pos], axis=0)
    b0 = np.mean([res_init[p] for p in hb_pos], axis=0)
    mean0 = np.mean(res_init, axis=0)
    sigma_n = mad_noise_std(a0, b0, v_hot, (na, nb))

    # Detect dead pixels (0 counts in every training movie) and extreme persistent outliers.
    n_dead_zero = 0
    n_defect_outlier = 0
    bad = ~base_valid
    if defect_mask:
        raw_mean = np.mean([raw_sums[i] for i in train_idx], axis=0)
        dead_zero = base_valid & (raw_mean == 0.0)
        outlier = base_valid & (~dead_zero) & (np.abs(mean0) > z_defect * max(sigma_n, 1e-12))
        n_dead_zero = int(dead_zero.sum())
        n_defect_outlier = int(outlier.sum())
        bad = bad | dead_zero | outlier

    clean_valid = (~bad) & v_hot
    # Recompute mean/halves zeroed on bad pixels (only recompute low-pass if defects found).
    if defect_mask and (n_dead_zero + n_defect_outlier > 0):
        res_clean = [normalised_residual(c, clean_valid, sigma) for c in corrected_train]
        a = np.mean([res_clean[p] for p in ha_pos], axis=0)
        b = np.mean([res_clean[p] for p in hb_pos], axis=0)
        mean_r = np.mean(res_clean, axis=0)
    else:
        a, b, mean_r = a0, b0, mean0

    # Unbiased split-half real-space covariance on all v_hot and on clean_valid.
    def _cov_pair(x, y, m):
        xv = x[m] - x[m].mean()
        yv = y[m] - y[m].mean()
        return float(np.mean(xv * yv))

    cov_all_init = _cov_pair(a0, b0, v_hot)
    cov_clean = _cov_pair(a, b, clean_valid)
    sig_rms_all = float(np.sqrt(max(cov_all_init, 0.0)))
    sig_rms_clean = float(np.sqrt(max(cov_clean, 0.0)))

    wiener_info: dict = {}
    if shrink:
        filt2d, wiener_info = wiener_filter_2d(
            a, b, (na, nb), nbins=nbins, axis_wiener=axis_wiener, z_gate=z_gate
        )
        if wiener_info["any_active_weight"]:
            eps = np.fft.irfft2(np.fft.rfft2(mean_r) * filt2d, s=mean_r.shape)
        else:
            eps = None
    else:
        eps = mean_r
        wiener_info = {"any_active_weight": True, "mean_wiener_weight": 1.0}

    # Preserve exact bit-for-bit identity when no defects are masked and no filter weight fires.
    if eps is None and (not defect_mask or (n_dead_zero + n_defect_outlier == 0)):
        out = gain.astype(np.float32).copy()
        res_rms = 0.0
        est_fp_removed = 0.0
    else:
        out = gain.astype(np.float64).copy()
        if eps is not None:
            g_res = 1.0 + eps
            ok = clean_valid & (g_res > 0.1)
            out[ok] = gain[ok] / g_res[ok]
            res_rms = float(eps[clean_valid].std())
        else:
            res_rms = 0.0
        if defect_mask:
            out[bad] = 0.0
        out = out.astype(np.float32)

        # Estimate fraction of fixed-pattern power removed (defects + Wiener on clean).
        if cov_all_init > 0:
            defect_frac = max(0.0, 1.0 - cov_clean / cov_all_init) if defect_mask else 0.0
            mw = wiener_info.get("mean_wiener_weight", 0.0) if shrink else 0.0
            est_fp_removed = defect_frac + (1.0 - defect_frac) * mw
        else:
            est_fp_removed = 0.0

    info = {
        "n_train": len(train_idx),
        "n_hot_input": int((base_valid & ~v_hot).sum()),
        "n_defect_zero": n_dead_zero,
        "n_defect_outlier": n_defect_outlier,
        "z_defect": z_defect,
        "sigma_noise_mad_mean": sigma_n,
        "signal_rms_all": sig_rms_all,
        "signal_rms_clean": sig_rms_clean,
        "residual_rms_applied": res_rms,
        "estimated_fp_power_removed_frac": float(est_fp_removed),
        "exact_identity": bool(eps is None and n_dead_zero == 0 and n_defect_outlier == 0),
        "wiener": wiener_info,
    }
    return out, info


# ------------------------------------------------------------ evaluation --

def evaluate_gains(
    raw_sums: list[np.ndarray],
    orig_gain: np.ndarray,
    refined_gains: list[np.ndarray],
    sigma: float = 32.0,
) -> dict:
    """Out-of-sample evaluation across movies using split-half covariance."""
    base_valid = orig_gain > 0
    # Common mask of pixels that remain nonzero in all refined gains (for clean comparison)
    eval_clean = base_valid.copy()
    for g in refined_gains:
        eval_clean &= (g > 0)

    def _stats(gains):
        res_list = []
        for s, g in zip(raw_sums, gains):
            g64 = g.astype(np.float64)
            v = g64 > 0
            res_list.append(normalised_residual(s * g64, v, sigma))
        tot_var_clean = float(np.mean([np.var(r[eval_clean]) for r in res_list]))
        a = np.mean(res_list[0::2], axis=0)
        b = np.mean(res_list[1::2], axis=0)
        fp_all = float(np.mean((a[base_valid] - a[base_valid].mean()) * (b[base_valid] - b[base_valid].mean())))
        fp_cln = float(np.mean((a[eval_clean] - a[eval_clean].mean()) * (b[eval_clean] - b[eval_clean].mean())))
        ca, cb = a.mean(0), b.mean(0)
        ra, rb = a.mean(1), b.mean(1)
        fp_col = float(np.mean((ca - ca.mean()) * (cb - cb.mean())))
        fp_row = float(np.mean((ra - ra.mean()) * (rb - rb.mean())))
        return {
            "total_var_clean": tot_var_clean,
            "fp_rms_all": float(np.sqrt(max(fp_all, 0.0))),
            "fp_rms_clean": float(np.sqrt(max(fp_cln, 0.0))),
            "fp_var_all": fp_all,
            "fp_var_clean": fp_cln,
            "col_stripe_var": fp_col,
            "row_stripe_var": fp_row,
        }

    s0 = _stats([orig_gain] * len(raw_sums))
    s1 = _stats(refined_gains)
    def _ratio(num, den):
        return float(num / den) if den > 0 else 1.0
    return {
        "n_movies": len(raw_sums),
        "n_zeroed_px_union": int((base_valid & ~eval_clean).sum()),
        "baseline": s0,
        "refined": s1,
        "fp_power_ratio_all": _ratio(s1["fp_var_all"], s0["fp_var_all"]),
        "fp_power_ratio_clean": _ratio(s1["fp_var_clean"], s0["fp_var_clean"]),
        "col_stripe_ratio": _ratio(s1["col_stripe_var"], s0["col_stripe_var"]),
        "row_stripe_ratio": _ratio(s1["row_stripe_var"], s0["row_stripe_var"]),
        "total_var_delta": s1["total_var_clean"] - s0["total_var_clean"],
    }


# -------------------------------------------------------------------- CLI --

def _one_sum(args):
    mv, gain_path, out = args
    gain = read_mrc(gain_path)[0][0]
    s, orient, nf = movie_sum(mv)
    var = orientation_check(s, gain)
    best = min(var, key=var.get)
    if best != orient:
        raise RuntimeError(f"{mv}: format orientation {orient} but gain-corrected variance "
                           f"is smallest for {best}: {var}")
    g = ORIENT[orient](s).astype(np.float32)
    name = Path(mv).name.rsplit(".", 1)[0]
    np.save(Path(out) / f"{name}.npy", g)
    print(f"{name}: {nf} frames, mean {g.mean():.3f} counts/px, orientation {orient}", flush=True)
    return {"movie": str(mv), "name": name, "frames": nf, "orientation": orient,
            "mean_counts_per_px": float(g.mean()), "orientation_variance": var}


def cmd_sums(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(mv, a.gain, str(out)) for mv in a.movies]
    if a.jobs > 1:
        from multiprocessing import Pool
        with Pool(a.jobs) as pool:
            manifest = pool.map(_one_sum, jobs)
    else:
        manifest = [_one_sum(j) for j in jobs]
    with open(out / "sums.json", "w") as fh:
        json.dump(manifest, fh, indent=1)


def cmd_build(a):
    gain3, header = read_mrc(a.gain)
    gain = gain3[0]
    with open(Path(a.sums) / "sums.json") as fh:
        man = json.load(fh)
    names = sorted(m["name"] for m in man)
    raw = [np.load(Path(a.sums) / f"{n}.npy").astype(np.float64) for n in names]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    shrink = not a.no_shrink
    axis_wiener = not a.no_axis_wiener
    defect_mask = not a.no_defect_mask

    report = {
        "sigma_px": a.sigma,
        "nbins": a.nbins,
        "shrink": shrink,
        "axis_wiener": axis_wiener,
        "defect_mask": defect_mask,
        "z_gate": a.z_gate,
        "z_defect": a.z_defect,
        "mode": a.mode,
        "n_movies": len(names),
        "gains": {},
    }
    targets = [(None, list(range(len(names))))] if a.mode == "all" else \
        [(i, [j for j in range(len(names)) if j != i]) for i in range(len(names))]
    built_gains = []
    for held, train in targets:
        g_ref, info = refine_gain_from_training(
            raw, gain, train,
            sigma=a.sigma,
            nbins=a.nbins,
            shrink=shrink,
            axis_wiener=axis_wiener,
            defect_mask=defect_mask,
            z_gate=a.z_gate,
            z_defect=a.z_defect,
        )
        fn = out / ("gain_refined.mrc" if held is None else f"gain_loo_{names[held]}.mrc")
        write_gain_like(fn, header, g_ref)
        built_gains.append(g_ref)
        report["gains"][fn.name] = {"held_out": None if held is None else names[held], **info}
        mw = info["wiener"].get("mean_wiener_weight", 0.0)
        print(
            f"{fn.name}: train={info['n_train']} sig_rms={info['signal_rms_all']:.5f} "
            f"noise_mad={info['sigma_noise_mad_mean']:.5f} W_mean={mw:.3f} "
            f"dead={info['n_defect_zero']} outlier={info['n_defect_outlier']} "
            f"est_fp_removed={100*info['estimated_fp_power_removed_frac']:.1f}% "
            f"identity={info['exact_identity']}",
            flush=True,
        )
    if a.mode == "loo":
        # Unbiased 2-fold disjoint CV (odd->even, even->odd) avoids the negative
        # covariance bias that arises when comparing overlapping LOO residuals.
        ev_folds = []
        folds = [(list(range(0, len(names), 2)), list(range(1, len(names), 2))),
                 (list(range(1, len(names), 2)), list(range(0, len(names), 2)))]
        for tr, te in folds:
            g_fold, _ = refine_gain_from_training(
                raw, gain, tr,
                sigma=a.sigma,
                nbins=a.nbins,
                shrink=shrink,
                axis_wiener=axis_wiener,
                defect_mask=defect_mask,
                z_gate=a.z_gate,
                z_defect=a.z_defect,
            )
            ev_folds.append(evaluate_gains([raw[i] for i in te], gain, [g_fold] * len(te), sigma=a.sigma))
        ev = {
            "method": "disjoint_2fold_cv",
            "n_train_per_fold": len(names) // 2,
            "fp_rms_all_baseline": float(np.mean([e["baseline"]["fp_rms_all"] for e in ev_folds])),
            "fp_rms_all_refined": float(np.mean([e["refined"]["fp_rms_all"] for e in ev_folds])),
            "fp_power_ratio_all": float(np.mean([e["fp_power_ratio_all"] for e in ev_folds])),
            "fp_power_ratio_clean": float(np.mean([e["fp_power_ratio_clean"] for e in ev_folds])),
            "col_stripe_ratio": float(np.mean([e["col_stripe_ratio"] for e in ev_folds])),
            "row_stripe_ratio": float(np.mean([e["row_stripe_ratio"] for e in ev_folds])),
            "total_var_delta": float(np.mean([e["total_var_delta"] for e in ev_folds])),
        }
        report["cv_2fold"] = ev
        print(
            f"2-fold disjoint CV ({ev['n_train_per_fold']} train / {len(names) - ev['n_train_per_fold']} test): "
            f"fp_rms_all {ev['fp_rms_all_baseline']:.5f} -> {ev['fp_rms_all_refined']:.5f} "
            f"({100*ev['fp_power_ratio_all']:.1f}% pow), "
            f"fp_clean {100*ev['fp_power_ratio_clean']:.1f}%, "
            f"col {100*ev['col_stripe_ratio']:.1f}%, row {100*ev['row_stripe_ratio']:.1f}%, "
            f"dVar={ev['total_var_delta']:+.6f}",
            flush=True,
        )
    with open(out / "refine_gain.json", "w") as fh:
        json.dump(report, fh, indent=1)


def cmd_check(a):
    gain = read_mrc(a.gain)[0][0]
    with open(Path(a.sums) / "sums.json") as fh:
        man = json.load(fh)
    names = sorted(m["name"] for m in man)
    raw = [np.load(Path(a.sums) / f"{n}.npy").astype(np.float64) for n in names]
    if a.loo_dir:
        gains = [read_mrc(Path(a.loo_dir) / f"gain_loo_{n}.mrc")[0][0] for n in names]
    else:
        g = read_mrc(a.refined)[0][0]
        gains = [g] * len(names)
    ev = evaluate_gains(raw, gain, gains, sigma=a.sigma)
    print(json.dumps(ev, indent=1))
    if a.out:
        with open(a.out, "w") as fh:
            json.dump(ev, fh, indent=1)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sums", help="compute per-movie raw count sums")
    s.add_argument("--gain", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--jobs", type=int, default=1)
    s.add_argument("movies", nargs="+")

    b = sub.add_parser("build", help="estimate refined gain MRC(s)")
    b.add_argument("--gain", required=True)
    b.add_argument("--sums", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--mode", choices=("all", "loo"), default="all")
    b.add_argument("--sigma", type=float, default=32.0, help="envelope low-pass sigma, px")
    b.add_argument("--nbins", type=int, default=64, help="radial Fourier bins")
    b.add_argument("--z-gate", type=float, default=4.0, help="null-SE significance gate per group")
    b.add_argument("--z-defect", type=float, default=6.5, help="MAD outlier threshold in noise std")
    b.add_argument("--no-defect-mask", action="store_true", help="disable dead/outlier gain=0 masking")
    b.add_argument("--no-axis-wiener", action="store_true", help="disable separate kx=0/ky=0 stripe filters")
    b.add_argument("--no-shrink", action="store_true", help="plain mean, no Wiener shrinkage")

    c = sub.add_parser("check", help="evaluate refined gain(s) against input gain")
    c.add_argument("--gain", required=True)
    c.add_argument("--sums", required=True)
    grp = c.add_mutually_exclusive_group(required=True)
    grp.add_argument("--loo-dir")
    grp.add_argument("--refined")
    c.add_argument("--sigma", type=float, default=32.0)
    c.add_argument("--out")

    a = p.parse_args(argv)
    {"sums": cmd_sums, "build": cmd_build, "check": cmd_check}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
