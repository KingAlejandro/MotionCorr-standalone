"""Defect pixel detection (dead/zero-gain/hot/cold) and fast missing-data inpainting.

Handles:
1. Non-positive gain reference pixels (gain <= 0).
2. Exact-zero dead pixels across all frames (even when gain > 0, as in the
   RELION 3.0 K2 tutorial where 2,442 dead pixels have gain > 0), guarded by
   Poisson expectation so genuinely low-dose valid pixels are never flagged.
3. Static hot/cold/outlier pixels detected on the temporal mean image using a
   masked 3x3 neighbor mean that excludes already-flagged dead/zero pixels so
   dense dead clusters cannot hide their border or interior pixels.

Missing-data handling:
- For alignment (Stages 0-2): pixels in `defect_mask` are replaced by smooth
  discrete-Laplace (harmonic) inpainting from valid neighbors per frame (no
  zero-fill spike, no bright/dark cluster edge on ice gradients, no FFT ringing),
  and tiles with excessive defects are downweighted/excluded in Stage 2.
- For reconstruction (Stage 3): the same fast sparse inpainting fills defects
  from valid spatial neighbors before Fourier-exact warping.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np


@dataclass
class DefectStats:
    """Summary counts of detected defect pixels."""

    n_gain_zero: int = 0
    n_all_zero: int = 0
    n_hot_cold: int = 0
    n_total: int = 0
    skipped_max_fraction: bool = False


def detect_defect_mask(
    frames: np.ndarray,
    gain: Optional[np.ndarray] = None,
    sigma_thresh: float = 6.0,
    max_fraction: float = 0.02,
    poisson_guard_total_mean: float = 16.0,
) -> Tuple[np.ndarray, DefectStats]:
    """Detect static defect pixels (dead/zero-gain/hot/cold) across a movie stack.

    Args:
        frames: float32/float64 array of shape (N, H, W), already gain-corrected
            (since gain > 0 on valid pixels, exact-zero raw counts remain exact 0).
        gain: optional 2D float array of shape (H, W) after gain_rot/gain_flip.
        sigma_thresh: robust MAD threshold for local hot/cold outlier detection.
        max_fraction: safety cap preventing mis-triggering on quantized/binary inputs.
        poisson_guard_total_mean: minimum valid temporal sum mean required before
            flagging all-zero pixels as dead (prevents false positives on ultra-low-dose
            counting movies where valid pixels can receive 0 counts by Poisson chance).

    Returns:
        (defect_mask, stats) where defect_mask is bool (H, W), True = defect.
    """
    n_frames, ny, nx = frames.shape
    npix = ny * nx
    stats = DefectStats()

    mask = np.zeros((ny, nx), dtype=bool)
    if gain is not None:
        g2d = gain[0] if gain.ndim == 3 else gain
        if g2d.shape != (ny, nx):
            raise ValueError(f"gain shape {g2d.shape} != frame shape {(ny, nx)}")
        g_bad = ~np.isfinite(g2d) | (g2d <= 0.0)
        stats.n_gain_zero = int(g_bad.sum())
        mask |= g_bad

    # Non-finite frame pixels are always defects.
    nonfinite = ~np.all(np.isfinite(frames), axis=0)
    mask |= nonfinite

    # Mean image computed safely over finite values.
    if nonfinite.any():
        safe = np.where(np.isfinite(frames), frames, 0.0)
        mean_img = safe.mean(axis=0, dtype=np.float64)
    else:
        mean_img = frames.mean(axis=0, dtype=np.float64)

    # Exact-zero dead pixels across all frames (catches unmasked K2 dead clusters
    # where gain.mrc > 0). Guarded by Poisson expectation on non-negative data.
    valid_now = ~mask
    if n_frames >= 2 and valid_now.any():
        valid_total_mean = float(mean_img[valid_now].mean()) * float(n_frames)
        # Only apply all-zero test on non-negative counting/integrated data with
        # high enough total counts that exp(-total_mean) * npix << 1.
        if valid_total_mean >= poisson_guard_total_mean and float(frames[:, 0, 0].min()) >= -1e-6:
            all_zero = valid_now & np.all(frames == 0.0, axis=0)
            n_az = int(all_zero.sum())
            if n_az > 0:
                expected_poisson = float(npix) * float(np.exp(-min(valid_total_mean, 700.0)))
                if n_az > max(0.0, 3.0 * expected_poisson):
                    if (int(mask.sum()) + n_az) <= max_fraction * npix:
                        stats.n_all_zero = n_az
                        mask |= all_zero
                    else:
                        stats.skipped_max_fraction = True

    # Masked local 3x3 neighbor mean excluding already-flagged dead/zero pixels,
    # so dense dead clusters cannot hide their border pixels or bias MAD.
    valid = (~mask).astype(np.float64)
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
    has_nbr = (~mask) & (nbr_w > 0.0)
    if has_nbr.any():
        diff = np.zeros((ny, nx), dtype=np.float64)
        diff[has_nbr] = mean_img[has_nbr] - (nbr_sum[has_nbr] / nbr_w[has_nbr])
        d_valid = diff[has_nbr]
        med = float(np.median(d_valid))
        mad = float(np.median(np.abs(d_valid - med)))
        robust_sigma = 1.4826 * mad
        if robust_sigma <= 1e-12:
            robust_sigma = float(np.std(d_valid))
        if robust_sigma > 1e-12:
            hot_cold = has_nbr & (np.abs(diff - med) > (sigma_thresh * robust_sigma))
            n_hc = int(hot_cold.sum())
            if n_hc > 0:
                if (int(mask.sum()) + n_hc) <= max_fraction * npix:
                    stats.n_hot_cold = n_hc
                    mask |= hot_cold
                else:
                    stats.skipped_max_fraction = True

    stats.n_total = int(mask.sum())
    return mask, stats


def inpaint_defects(
    frames: np.ndarray,
    defect_mask: np.ndarray,
    jacobi_iters: int = 8,
    max_peel_iters: int = 256,
) -> np.ndarray:
    """Fast sparse discrete-Laplace inpainting of defect pixels per frame.

    Works identically for isolated pixels and large dense dead clusters:
    1. Peels defect pixels inward from valid 8-neighbors (BFS rings), filling
       each ring from the mean of already-valid/filled neighbors in the same frame.
    2. Runs `jacobi_iters` sparse 8-neighbor smoothing passes over only the
       defect pixels (holding valid pixels fixed) to remove ring seams and
       approximate harmonic interpolation across clusters.

    Only defect coordinates are touched per frame, so ~4,000 defects on a
    3710x3838x24 movie finish in tens of milliseconds.
    """
    n_frames, ny, nx = frames.shape
    if defect_mask is None or not np.any(defect_mask):
        return frames

    out = frames.copy()
    valid_global = ~defect_mask
    if not valid_global.any():
        return out

    ys_all, xs_all = np.nonzero(defect_mask)
    n_bad = int(ys_all.size)

    # Map defect coordinates to compact indices 0..n_bad-1.
    # Build peel rings on the 2D mask (done once across all frames).
    filled = valid_global.copy()
    remaining = defect_mask.copy()

    # 8-neighbor offsets (cardinal + diagonal)
    offsets = [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]

    # Build ordered update plan per peel ring: list of (ys, xs, nbr_y_list, nbr_x_list, nbr_w_list)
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
        # Store neighbor mask per offset for vectorized fill across all frames at once.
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

    # Execute peel fill across all frames simultaneously (N, n_layer).
    for ly, lx, nbr_ops, cnt_f in peel_steps:
        acc = np.zeros((n_frames, ly.size), dtype=np.float32)
        for idx_pos, nys, nxs in nbr_ops:
            acc[:, idx_pos] += out[:, nys, nxs]
        out[:, ly, lx] = acc / cnt_f[None, :]

    # Fallback for any unreachable pixel (beyond max_peel_iters).
    if remaining.any():
        uy, ux = np.nonzero(remaining)
        gmean = out[:, valid_global].mean(axis=1, dtype=np.float64).astype(np.float32)
        out[:, uy, ux] = gmean[:, None]

    # Sparse Jacobi harmonic relaxation ONLY on defect pixels inside clusters
    # (isolated 1-px defects already have exact 8-neighbor average after ring 0).
    if jacobi_iters > 0 and len(peel_steps) > 1:
        # Precompute 4-connected neighbor indices for all defect pixels.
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
    if defect_mask is None or not np.any(defect_mask):
        return np.ones(n_tiles, dtype=np.float64)
    area = float(tile_h * tile_w)
    weights = np.empty(n_tiles, dtype=np.float64)
    for w in range(n_tiles):
        y0 = int(y0s[w])
        x0 = int(x0s[w])
        bad_cnt = int(defect_mask[y0 : y0 + tile_h, x0 : x0 + tile_w].sum())
        frac = max(0.0, 1.0 - float(bad_cnt) / max(1.0, area))
        weights[w] = frac if frac >= min_valid_frac else 0.0
    return weights
