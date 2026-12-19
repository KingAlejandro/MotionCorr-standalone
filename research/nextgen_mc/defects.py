"""Defect pixel detection (dead/zero-gain/hot/cold) and fast missing-data inpainting.

Unified algorithm shared identically between CPU (`defects.py`) and resident GPU
(`cuda/resident_session.cuh` + `cuda/nextgen_mc_cuda.cu`):

1. `gain_bad` (`gain <= 0`, non-finite gain, or non-finite frame pixel):
   always marked and always repaired; never cancelled by overflow in other classes.
2. `all_zero` (exact zero across all frames on non-negative stacks with `n_frames >= 2`):
   uses LOCAL evidence so dim specimen regions are not masked from the global mean:
   - Seed A: `all_zero` pixel whose local 15x15 (r=7) temporal-sum mean over
     non-`gain_bad` pixels (including zeros) is >= `poisson_guard_total_mean` (16.0).
   - Seed B: `all_zero` pixel whose full interior 7x7 (r=3, 49 px) window is 100%
     `all_zero`, followed by 8-connected growth into adjacent `all_zero` pixels
     (recovers dense dead clusters even on lower-dose movies).
   Capped independently by `max_fraction` (overflow skips `all_zero` and is reported,
   without cancelling `gain_bad` or `hot_cold`).
3. `hot_cold`: masked local 3x3 neighbor deviation on the temporal mean image
   excluding `pre_bad = gain_bad | all_zero_kept`, compared against global median
   and MAD (`sigma_thresh * 1.4826 * mad`). Capped independently by `max_fraction`
   (overflow skips `hot_cold` and is reported, without cancelling `gain_bad` or `all_zero_kept`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
from scipy.ndimage import binary_dilation, uniform_filter


@dataclass
class DefectStats:
    """Summary counts and per-class overflow flags of detected defect pixels."""

    n_gain_zero: int = 0
    n_all_zero: int = 0
    n_hot_cold: int = 0
    n_total: int = 0
    overflow_all_zero: bool = False
    overflow_hot_cold: bool = False
    skipped_max_fraction: bool = False


def _select_all_zero_local(
    raw_az: np.ndarray,
    gain_bad: np.ndarray,
    sum_img: np.ndarray,
    poisson_guard_total_mean: float = 16.0,
) -> np.ndarray:
    """Select exact-zero dead pixels via local 15x15 mean (Seed A) and 7x7 zero core (Seed B).

    Matches the GPU kernels in `cuda/resident_session.cuh` identically.
    """
    ny, nx = raw_az.shape
    if not np.any(raw_az):
        return np.zeros((ny, nx), dtype=bool)

    # Seed A: local 15x15 (r=7) mean of total counts over non-gain_bad pixels (INCLUDING zeros).
    not_gb = (~gain_bad).astype(np.float64)
    val_sum = np.where(gain_bad, 0.0, sum_img)
    win_area = float(15 * 15)
    # Use constant-0 boundary padding matching GPU kernel bounds loop.
    local_num = uniform_filter(val_sum, size=15, mode="constant", cval=0.0) * win_area
    local_den = uniform_filter(not_gb, size=15, mode="constant", cval=0.0) * win_area
    local_mean = np.divide(local_num, local_den, out=np.zeros_like(local_num), where=local_den > 0.0)
    seed_a = raw_az & (local_mean >= float(poisson_guard_total_mean))

    # Seed B: full interior 7x7 (r=3, 49 px) window is 100% raw_az.
    az_f = raw_az.astype(np.float64)
    zero_cnt_7 = uniform_filter(az_f, size=7, mode="constant", cval=0.0) * 49.0
    seed_b = raw_az & (zero_cnt_7 >= 48.5)

    if not np.any(seed_b):
        return seed_a

    # 8-connected growth from Seed B into raw_az (captures jagged cluster borders).
    struct8 = np.ones((3, 3), dtype=bool)
    grown = seed_b.copy()
    for _ in range(128):
        nxt = binary_dilation(grown, structure=struct8) & raw_az
        if np.array_equal(nxt, grown):
            break
        grown = nxt
    return seed_a | grown


def detect_defect_mask(
    frames: np.ndarray,
    gain: Optional[np.ndarray] = None,
    sigma_thresh: float = 6.0,
    max_fraction: float = 0.01,
    poisson_guard_total_mean: float = 16.0,
) -> Tuple[np.ndarray, DefectStats]:
    """Detect static defect pixels (dead/zero-gain/hot/cold) across a movie stack."""
    n_frames, ny, nx = frames.shape
    npix = ny * nx
    max_bad = max(1, int(np.floor(float(max_fraction) * float(npix))))
    stats = DefectStats()

    gain_bad = np.zeros((ny, nx), dtype=bool)
    if gain is not None:
        g2d = gain[0] if gain.ndim == 3 else gain
        if g2d.shape != (ny, nx):
            raise ValueError(f"gain shape {g2d.shape} != frame shape {(ny, nx)}")
        gain_bad |= (~np.isfinite(g2d)) | (g2d <= 0.0)

    nonfinite = ~np.all(np.isfinite(frames), axis=0)
    gain_bad |= nonfinite
    stats.n_gain_zero = int(gain_bad.sum())

    # Check negativity across ALL pixels and frames (matches GPU kernel).
    if nonfinite.any():
        safe = np.where(np.isfinite(frames), frames, 0.0)
        has_neg = bool(np.any(safe < -1e-6))
        mean_img = safe.mean(axis=0, dtype=np.float64)
        mean_img[nonfinite] = 0.0
    else:
        has_neg = bool(np.any(frames < -1e-6))
        mean_img = frames.mean(axis=0, dtype=np.float64)

    # Class 2: all-zero dead pixels (local expectation + 7x7 cluster core).
    all_zero_kept = np.zeros((ny, nx), dtype=bool)
    if n_frames >= 2 and not has_neg:
        raw_az = (~gain_bad) & np.all(frames == 0.0, axis=0)
        if np.any(raw_az):
            sum_img = mean_img * float(n_frames)
            az_cand = _select_all_zero_local(
                raw_az, gain_bad, sum_img, poisson_guard_total_mean=poisson_guard_total_mean
            )
            n_az = int(az_cand.sum())
            if n_az > 0:
                if n_az <= max_bad:
                    all_zero_kept = az_cand
                    stats.n_all_zero = n_az
                else:
                    stats.overflow_all_zero = True
                    stats.skipped_max_fraction = True

    pre_bad = gain_bad | all_zero_kept

    # Class 3: masked local 3x3 neighbor deviation excluding pre_bad.
    # Median and MAD are computed over all pixels (pre_bad has diff=0.0) to match
    # the GPU radix-median kernel identically.
    diff = np.zeros((ny, nx), dtype=np.float64)
    if np.any(pre_bad):
        valid = (~pre_bad).astype(np.float64)
        val_img = mean_img * valid
        pv = np.pad(valid, 1, mode="constant", constant_values=0.0)
        pi = np.pad(val_img, 1, mode="constant", constant_values=0.0)
        nbr_w = (
            pv[:-2, :-2] + pv[:-2, 1:-1] + pv[:-2, 2:]
            + pv[1:-1, :-2] + pv[1:-1, 2:]
            + pv[2:, :-2] + pv[2:, 1:-1] + pv[2:, 2:]
        )
        nbr_sum = (
            pi[:-2, :-2] + pi[:-2, 1:-1] + pi[:-2, 2:]
            + pi[1:-1, :-2] + pi[1:-1, 2:]
            + pi[2:, :-2] + pi[2:, 1:-1] + pi[2:, 2:]
        )
        has_nbr = (~pre_bad) & (nbr_w > 0.0)
        diff[has_nbr] = mean_img[has_nbr] - (nbr_sum[has_nbr] / nbr_w[has_nbr])
    else:
        padded = np.pad(mean_img, 1, mode="edge")
        nbr_sum = (
            padded[:-2, :-2] + padded[:-2, 1:-1] + padded[:-2, 2:]
            + padded[1:-1, :-2] + padded[1:-1, 2:]
            + padded[2:, :-2] + padded[2:, 1:-1] + padded[2:, 2:]
        )
        diff = mean_img - nbr_sum * 0.125

    med = float(np.median(diff))
    mad = float(np.median(np.abs(diff - med)))
    robust_sigma = 1.4826 * mad
    if robust_sigma <= 1e-12:
        robust_sigma = float(np.std(diff))

    hot_cold_kept = np.zeros((ny, nx), dtype=bool)
    if robust_sigma > 1e-12:
        hc_cand = (~pre_bad) & (np.abs(diff - med) > (float(sigma_thresh) * robust_sigma))
        n_hc = int(hc_cand.sum())
        if n_hc > 0:
            if n_hc <= max_bad:
                hot_cold_kept = hc_cand
                stats.n_hot_cold = n_hc
            else:
                stats.overflow_hot_cold = True
                stats.skipped_max_fraction = True

    mask = pre_bad | hot_cold_kept
    stats.n_total = int(mask.sum())
    return mask, stats


def inpaint_defects(
    frames: np.ndarray,
    defect_mask: np.ndarray,
    jacobi_iters: int = 8,
    max_peel_iters: int = 128,
) -> np.ndarray:
    """Fast sparse discrete-Laplace inpainting of defect pixels per frame."""
    n_frames, ny, nx = frames.shape
    if defect_mask is None or not np.any(defect_mask):
        return frames

    out = frames.copy()
    valid_global = ~defect_mask
    if not valid_global.any():
        return out

    ys_all, xs_all = np.nonzero(defect_mask)
    n_bad = int(ys_all.size)
    filled = valid_global.copy()
    remaining = defect_mask.copy()
    offsets = [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]

    peel_steps = []
    for _ in range(max_peel_iters):
        if not remaining.any():
            break
        ry, rx = np.nonzero(remaining)
        cnt = np.zeros(ry.size, dtype=np.int32)
        for dy, dx in offsets:
            ny_i = ry + dy
            nx_i = rx + dx
            inb = (ny_i >= 0) & (ny_i < ny) & (nx_i >= 0) & (nx_i < nx)
            ok = np.zeros(ry.size, dtype=bool)
            ok[inb] = filled[ny_i[inb], nx_i[inb]]
            cnt += ok.astype(np.int32)

        layer_sel = cnt > 0
        if not layer_sel.any():
            break
        ly = ry[layer_sel]
        lx = rx[layer_sel]
        nbr_ops = []
        for dy, dx in offsets:
            ny_i = ly + dy
            nx_i = lx + dx
            inb = (ny_i >= 0) & (ny_i < ny) & (nx_i >= 0) & (nx_i < nx)
            ok = np.zeros(ly.size, dtype=bool)
            ok[inb] = filled[ny_i[inb], nx_i[inb]]
            if ok.any():
                idx_pos = np.nonzero(ok)[0]
                nbr_ops.append((idx_pos, ny_i[idx_pos], nx_i[idx_pos]))
        peel_steps.append((ly, lx, nbr_ops, cnt[layer_sel].astype(np.float32)))
        filled[ly, lx] = True
        remaining[ly, lx] = False

    for ly, lx, nbr_ops, cnt_f in peel_steps:
        acc = np.zeros((n_frames, ly.size), dtype=np.float32)
        for idx_pos, nys, nxs in nbr_ops:
            acc[:, idx_pos] += out[:, nys, nxs]
        out[:, ly, lx] = acc / cnt_f[None, :]

    if remaining.any():
        uy, ux = np.nonzero(remaining)
        gmean = out[:, valid_global].mean(axis=1, dtype=np.float64).astype(np.float32)
        out[:, uy, ux] = gmean[:, None]

    if jacobi_iters > 0 and len(peel_steps) > 1:
        j_ops = []
        j_cnt = np.zeros(n_bad, dtype=np.float32)
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i = ys_all + dy
            nx_i = xs_all + dx
            inb = (ny_i >= 0) & (ny_i < ny) & (nx_i >= 0) & (nx_i < nx)
            pos = np.nonzero(inb)[0]
            j_ops.append((pos, ny_i[pos], nx_i[pos]))
            j_cnt[pos] += 1.0
        j_cnt = np.maximum(j_cnt, 1.0)
        for _ in range(jacobi_iters):
            acc = np.zeros((n_frames, n_bad), dtype=np.float32)
            for pos, nys, nxs in j_ops:
                acc[:, pos] += out[:, nys, nxs]
            out[:, ys_all, xs_all] = acc / j_cnt[None, :]

    return np.ascontiguousarray(out, dtype=np.float32)


def compute_tile_valid_fraction_from_coords(
    ys: Optional[np.ndarray],
    xs: Optional[np.ndarray],
    y0s: np.ndarray,
    x0s: np.ndarray,
    tile_h: int,
    tile_w: int,
    min_valid_frac: float = 0.5,
) -> np.ndarray:
    """Fast sparse exact per-tile valid pixel fraction from defect coordinates (ys, xs)."""
    n_tiles = len(y0s)
    if ys is None or xs is None or ys.size == 0:
        return np.ones(n_tiles, dtype=np.float64)
    area = float(tile_h * tile_w)
    # Vectorized containment check: (W, n_bad) is tiny (~196 x 2514 bytes) for real movies;
    # fall back to per-tile loop if n_bad is huge.
    if n_tiles * int(ys.size) <= 4_000_000:
        y_ok = (ys[None, :] >= y0s[:, None]) & (ys[None, :] < (y0s + tile_h)[:, None])
        x_ok = (xs[None, :] >= x0s[:, None]) & (xs[None, :] < (x0s + tile_w)[:, None])
        bad_cnt = np.sum(y_ok & x_ok, axis=1, dtype=np.int64)
    else:
        bad_cnt = np.empty(n_tiles, dtype=np.int64)
        for w in range(n_tiles):
            y0 = int(y0s[w])
            x0 = int(x0s[w])
            bad_cnt[w] = int(
                np.sum((ys >= y0) & (ys < y0 + tile_h) & (xs >= x0) & (xs < x0 + tile_w))
            )
    frac = np.maximum(0.0, 1.0 - bad_cnt.astype(np.float64) / max(1.0, area))
    return np.where(frac >= min_valid_frac, frac, 0.0)


def compute_tile_valid_fraction(
    defect_mask: Optional[np.ndarray],
    y0s: np.ndarray,
    x0s: np.ndarray,
    tile_h: int,
    tile_w: int,
    min_valid_frac: float = 0.5,
) -> np.ndarray:
    """Compute per-tile valid pixel fraction weight in [0, 1].

    Tiles with valid fraction < min_valid_frac are assigned weight 0.0 so
    heavily corrupted regions cannot influence alignment or likelihood.
    """
    n_tiles = len(y0s)
    if defect_mask is None:
        return np.ones(n_tiles, dtype=np.float64)
    # Accept either sparse (ys, xs) tuple or dense boolean mask.
    if isinstance(defect_mask, tuple) and len(defect_mask) == 2:
        return compute_tile_valid_fraction_from_coords(
            defect_mask[0], defect_mask[1], y0s, x0s, tile_h, tile_w, min_valid_frac=min_valid_frac
        )
    if not np.any(defect_mask):
        return np.ones(n_tiles, dtype=np.float64)
    ys, xs = np.nonzero(defect_mask)
    return compute_tile_valid_fraction_from_coords(
        ys, xs, y0s, x0s, tile_h, tile_w, min_valid_frac=min_valid_frac
    )
