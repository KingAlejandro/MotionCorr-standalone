"""Stage 0: Coarse-to-fine robust global motion capture.

Combines:
1. Mean-subtracted, Tukey-apodized frames on a 4x/2x downsampled pyramid.
2. Banded + anchor pairwise bandpass phase correlation (no 50-px search limit!).
3. IRLS Huber global trajectory solve in dose-weighted centroid gauge.
4. Direct continuous Fourier-domain leave-one-out Fisher-Scoring refinement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np


class Stage0CaptureError(RuntimeError):
    """No consistent capture graph; callers must record this movie's failure."""

    def __init__(self, diagnostics):
        super().__init__('Stage 0 capture failed: inconsistent pairwise shifts after temporal pooling')
        self.diagnostics = diagnostics


@dataclass
class Stage0Result:
    """Output of Stage 0 global alignment."""

    shifts: np.ndarray  # (N, 2) float64 forward material displacement in px (centroid gauge)
    coarse_shifts: np.ndarray  # (N, 2) float64 from pairwise IRLS before fine refinement
    pyramid_factor: int
    n_pairs: int
    n_fine_iters: int
    temporal_group_size: int = 1
    pairwise_residual_px: float = 0.0


def next_smooth_235_even(n: int) -> int:
    """Smallest even 2^a * 3^b * 5^c >= n (matches ngmc_next_smooth_235_even)."""
    if n <= 2:
        return 2
    best = -1
    p2 = 2
    while p2 < n * 2:
        p3 = p2
        while p3 < n * 2:
            p5 = p3
            while p5 < n:
                p5 *= 5
            if best < 0 or p5 < best:
                best = p5
            p3 *= 3
        p2 *= 2
    return best


def tukey_1d(n: int, alpha: float = 0.1) -> np.ndarray:
    """1D Tukey window of length n with taper fraction alpha in [0, 1]."""
    if alpha <= 0.0 or n <= 1:
        return np.ones(n, dtype=np.float32)
    if alpha >= 1.0:
        return np.hanning(n).astype(np.float32)
    x = np.linspace(0.0, 1.0, n, dtype=np.float64)
    w = np.ones(n, dtype=np.float64)
    left = x < (0.5 * alpha)
    right = x > (1.0 - 0.5 * alpha)
    w[left] = 0.5 * (1.0 + np.cos(2.0 * np.pi / alpha * (x[left] - 0.5 * alpha)))
    w[right] = 0.5 * (
        1.0 + np.cos(2.0 * np.pi / alpha * (x[right] - 1.0 + 0.5 * alpha))
    )
    return w.astype(np.float32)


def tukey_2d(ny: int, nx: int, alpha: float = 0.1) -> np.ndarray:
    """Separable 2D Tukey apodization window."""
    return np.outer(tukey_1d(ny, alpha), tukey_1d(nx, alpha))


def _downsample_frames(frames: np.ndarray, factor: int) -> np.ndarray:
    """Fast box-filter integer downsampling of (N, H, W) frames (separable 2x steps)."""
    if factor <= 1:
        return frames
    out = frames
    f = factor
    while f >= 2 and f % 2 == 0:
        ny2 = (out.shape[1] // 2) * 2
        nx2 = (out.shape[2] // 2) * 2
        sub = out[:, :ny2, :nx2]
        out = 0.25 * (
            sub[:, 0::2, 0::2]
            + sub[:, 0::2, 1::2]
            + sub[:, 1::2, 0::2]
            + sub[:, 1::2, 1::2]
        )
        f //= 2
    if f > 1:
        n, ny, nx = out.shape
        ny_d, nx_d = ny // f, nx // f
        out = out[:, : ny_d * f, : nx_d * f].reshape(n, ny_d, f, nx_d, f).mean(axis=(2, 4), dtype=np.float32)
    return np.ascontiguousarray(out, dtype=np.float32)


def _subpixel_peak_2d(cc: np.ndarray) -> Tuple[float, float, float]:
    """Find integer peak + 3x3 parabolic subpixel refinement and peak-to-sidelobe PSR."""
    ny, nx = cc.shape
    idx = int(np.argmax(cc))
    py, px = divmod(idx, nx)
    peak_val = float(cc[py, px])

    # Wrap-safe neighbors for subpixel quadratic fit
    ym = (py - 1) % ny
    yp = (py + 1) % ny
    xm = (px - 1) % nx
    xp = (px + 1) % nx

    denom_y = float(cc[ym, px] - 2.0 * peak_val + cc[yp, px])
    denom_x = float(cc[py, xm] - 2.0 * peak_val + cc[py, xp])
    dy = 0.5 * float(cc[ym, px] - cc[yp, px]) / denom_y if denom_y < -1e-12 else 0.0
    dx = 0.5 * float(cc[py, xm] - cc[py, xp]) / denom_x if denom_x < -1e-12 else 0.0
    dy = float(np.clip(dy, -0.5, 0.5))
    dx = float(np.clip(dx, -0.5, 0.5))

    # Signed shift in [-n/2, n/2)
    sy = (py - ny if py > ny // 2 else py) + dy
    sx = (px - nx if px > nx // 2 else px) + dx

    # Peak-to-sidelobe ratio (robust confidence)
    mean_cc = float(np.mean(cc))
    std_cc = float(np.std(cc)) + 1e-12
    psr = (peak_val - mean_cc) / std_cc
    return float(sx), float(sy), float(max(0.0, psr))


def _solve_pairwise_irls_huber(
    n_frames: int,
    pairs: List[Tuple[int, int]],
    deltas: np.ndarray,
    base_weights: np.ndarray,
    gauge_weights: np.ndarray,
    huber_delta: float = 1.0,
    n_iters: int = 12,
) -> np.ndarray:
    """Solve u[j] - u[i] ~= deltas[e] via IRLS Huber with centroid gauge sum(w*u)=0."""
    m = len(pairs)
    if m == 0:
        return np.zeros((n_frames, 2), dtype=np.float64)

    # Incidence matrix A of shape (m, n_frames)
    A = np.zeros((m, n_frames), dtype=np.float64)
    for e, (i, j) in enumerate(pairs):
        A[e, i] = -1.0
        A[e, j] = 1.0

    # Gauge constraint row: sqrt(gamma) * w^T u = 0
    w_g = np.asarray(gauge_weights, dtype=np.float64)
    w_g = w_g / w_g.sum()
    gauge_row = np.outer(w_g, w_g)

    w_edge = np.asarray(base_weights, dtype=np.float64).copy()
    w_edge = w_edge / max(1e-12, float(np.mean(w_edge)))

    u = np.zeros((n_frames, 2), dtype=np.float64)
    for _ in range(n_iters):
        AW = A.T * w_edge[None, :]
        L = AW @ A
        # Add gauge pinning (exact nullspace elimination)
        scale = max(1.0, float(np.trace(L)) / max(1, n_frames))
        L_reg = L + scale * gauge_row + 1e-9 * np.eye(n_frames)
        rhs = AW @ deltas  # (n_frames, 2)
        u = np.linalg.solve(L_reg, rhs)
        # Re-enforce exact centroid gauge
        u -= np.sum(w_g[:, None] * u, axis=0, keepdims=True)

        # Residual per edge (2D Euclidean norm)
        res = (A @ u) - deltas
        r_norm = np.hypot(res[:, 0], res[:, 1])
        # Huber IRLS weight
        huber_w = np.where(
            r_norm <= huber_delta,
            1.0,
            huber_delta / np.maximum(r_norm, 1e-12),
        )
        w_edge = (base_weights / max(1e-12, float(np.mean(base_weights)))) * huber_w
    return u


def _build_stage0_pairs(n_frames: int, band: int = 6) -> List[Tuple[int, int]]:
    """Build banded + long-range anchor edge set for Stage 0 pairwise correlation."""
    pair_set = set()
    eff_band = min(band, n_frames - 1)
    for i in range(n_frames):
        for step in range(1, eff_band + 1):
            if i + step < n_frames:
                pair_set.add((i, i + step))
    anchor_step = max(eff_band + 1, n_frames // 5)
    for i in range(0, n_frames, max(1, n_frames // 8)):
        for j in range(i + anchor_step, n_frames, anchor_step):
            pair_set.add((i, j))
    if n_frames > 2:
        pair_set.add((0, n_frames - 1))
    return sorted(pair_set)


def _pairwise_residual(u: np.ndarray, pairs, deltas: np.ndarray) -> float:
    """Worst node's median incident-edge inconsistency, in full image pixels.

    A global median can hide a frame connected mostly by noise peaks. Unlike
    displacement magnitude, graph consistency does not penalise real large drift.
    """
    incident = [[] for _ in u]
    for (i, j), delta in zip(pairs, deltas):
        residual = float(np.linalg.norm(u[j] - u[i] - delta))
        incident[i].append(residual)
        incident[j].append(residual)
    return max((float(np.median(r)) for r in incident if r), default=0.0)


def _capture_temporal_groups_resident(
    cuda_session,
    n_frames: int,
    ds: int,
    pixel_size: float,
    gauge_weights: np.ndarray,
    initial_residual: float,
):
    """GPU-resident temporal pooling recovery: mirrors `_capture_temporal_groups`
    on device using `cuda_session.stage0_pairwise_pooled` without touching `d_s0_ds`.
    """
    attempts = [dict(group_size=1, pairwise_residual_px=initial_residual)]
    group_size = 2
    while int(np.ceil(n_frames / group_size)) >= 4:
        starts = np.arange(0, n_frames, group_size)
        stops = np.minimum(starts + group_size, n_frames)
        n_groups = len(starts)
        group_weights = np.array([gauge_weights[a:b].sum() for a, b in zip(starts, stops)])
        pairs = _build_stage0_pairs(n_groups, band=min(6, n_groups - 1))
        dx, dy, psr = cuda_session.stage0_pairwise_pooled(
            group_size=group_size,
            pixel_size=pixel_size,
            pairs=pairs,
            r_search=0,
        )
        deltas = np.stack([dx * float(ds), dy * float(ds)], axis=-1)
        weights = np.maximum(0.05, psr)
        grouped = _solve_pairwise_irls_huber(
            n_frames=n_groups,
            pairs=pairs,
            deltas=deltas,
            base_weights=weights,
            gauge_weights=group_weights,
            huber_delta=max(0.75, 0.5 * ds),
        )
        residual = _pairwise_residual(grouped, pairs, deltas)
        attempts.append(dict(group_size=group_size, pairwise_residual_px=residual))
        if residual <= 2.0 * ds:
            centers = (starts + stops - 1) * 0.5
            u = np.column_stack(
                [np.interp(np.arange(n_frames), centers, grouped[:, k]) for k in range(2)]
            )
            u -= np.sum(gauge_weights[:, None] * u, axis=0, keepdims=True)
            return u, len(pairs), group_size, residual
        group_size *= 2
    raise Stage0CaptureError(dict(pyramid_factor=ds, residual_limit_px=2.0 * ds, attempts=attempts))


def _capture_temporal_groups(ds_frames, ds, pixel_size, gauge_weights, initial_residual, smooth_pad: bool = False):
    """Recover weak-frame capture by pooling adjacent frames, then interpolate.

    Pool only after the original graph fails its consistency check. Retain at
    least four independently observed groups; if none is consistent, fail rather
    than publish a trajectory fitted to unrelated noise maxima. Fine refinement
    still uses every original frame, and no displacement search limit is added.
    """
    n_frames = len(ds_frames)
    attempts = [dict(group_size=1, pairwise_residual_px=initial_residual)]
    group_size = 2
    while int(np.ceil(n_frames / group_size)) >= 4:
        starts = np.arange(0, n_frames, group_size)
        stops = np.minimum(starts + group_size, n_frames)
        pooled = np.stack([ds_frames[a:b].mean(axis=0) for a, b in zip(starts, stops)])
        group_weights = np.array([gauge_weights[a:b].sum() for a, b in zip(starts, stops)])
        diagnostics = {}
        grouped, n_pairs = _pairwise_pyramid_level(
            pooled, ds, pixel_size, group_weights, ds_frames=pooled,
            diagnostics=diagnostics, smooth_pad=smooth_pad,
        )
        residual = diagnostics['pairwise_residual_px']
        attempts.append(dict(group_size=group_size, pairwise_residual_px=residual))
        if residual <= 2.0 * ds:
            centers = (starts + stops - 1) * .5
            u = np.column_stack([np.interp(np.arange(n_frames), centers, grouped[:, k]) for k in range(2)])
            u -= np.sum(gauge_weights[:, None] * u, axis=0, keepdims=True)
            return u, n_pairs, group_size, residual
        group_size *= 2
    raise Stage0CaptureError(dict(pyramid_factor=ds, residual_limit_px=2.0*ds, attempts=attempts))


def _pairwise_pyramid_level(
    frames: np.ndarray,
    ds: int,
    pixel_size: float,
    gauge_weights: np.ndarray,
    band: int = 6,
    init_shifts: Optional[np.ndarray] = None,
    max_search_px: Optional[float] = None,
    cuda_backend=None,
    ds_frames: Optional[np.ndarray] = None,
    diagnostics: Optional[dict] = None,
    smooth_pad: bool = False,
) -> Tuple[np.ndarray, int]:
    """Run banded + anchor pairwise bandpass phase correlation at downsample factor ds."""
    n_frames = frames.shape[0]
    if ds_frames is None:
        ds_frames = _downsample_frames(frames, ds)
    _, ny, nx = ds_frames.shape
    ny_fft = next_smooth_235_even(ny) if smooth_pad else ny
    nx_fft = next_smooth_235_even(nx) if smooth_pad else nx

    # Mean-subtract and Tukey-apodize (vectorized), with optional 2,3,5-smooth zero-pad
    win = tukey_2d(ny, nx, alpha=0.1)
    means = ds_frames.mean(axis=(1, 2), keepdims=True, dtype=np.float64).astype(np.float32)
    if ny_fft == ny and nx_fft == nx:
        win_frames = np.ascontiguousarray((ds_frames - means) * win[None, :, :], dtype=np.float32)
    else:
        win_frames = np.zeros((n_frames, ny_fft, nx_fft), dtype=np.float32)
        win_frames[:, :ny, :nx] = (ds_frames - means) * win[None, :, :]

    # Smooth bandpass filter on FFT grid (frequencies in cyc/full-px)
    ky = np.fft.fftfreq(ny_fft)[:, None] / float(ds)
    kx = np.fft.rfftfreq(nx_fft)[None, :] / float(ds)
    k2 = kx * kx + ky * ky

    k_hp = max(pixel_size / 500.0, 2.0 / float(min(ny_fft, nx_fft) * ds))
    k_lp = min(0.14, 0.35 / float(ds))
    bp = (1.0 - np.exp(-k2 / (2.0 * k_hp * k_hp))) * np.exp(
        -k2 / (2.0 * k_lp * k_lp)
    )
    bp[0, 0] = 0.0
    bp = bp.astype(np.float32)

    pairs = _build_stage0_pairs(n_frames, band=band)

    deltas = np.zeros((len(pairs), 2), dtype=np.float64)
    weights = np.zeros(len(pairs), dtype=np.float64)

    if cuda_backend is not None and (nx_fft % 2 == 0):
        # Fast estimate of whitening scale from first frame's passband amplitude
        f0 = np.fft.rfft2(win_frames[0])
        pass_mask = bp > 0.25 * float(bp.max())
        amp_med = float(np.median(np.abs(f0[pass_mask]))) if pass_mask.any() else 1.0
        eps_white = float((0.35 * amp_med) ** 2 + 1e-12)
        pair_i = np.array([p[0] for p in pairs], dtype=np.int32)
        pair_j = np.array([p[1] for p in pairs], dtype=np.int32)
        r_search = max(4, int(np.ceil(max_search_px / float(ds)))) if max_search_px is not None else 0
        dx, dy, psr = cuda_backend.stage0_pairwise(
            win_frames=win_frames,
            bp=bp,
            pair_i=pair_i,
            pair_j=pair_j,
            ds=float(ds),
            eps_white=eps_white,
            init_shifts=init_shifts,
            r_search=r_search,
        )
        deltas[:, 0] = dx * float(ds)
        deltas[:, 1] = dy * float(ds)
        weights = np.maximum(0.05, psr)
    else:
        F = np.fft.rfft2(win_frames, axes=(-2, -1)).astype(np.complex64, copy=False)
        if init_shifts is not None:
            for t in range(n_frames):
                phase = 2.0 * np.pi * (kx * init_shifts[t, 0] + ky * init_shifts[t, 1])
                F[t] *= np.exp(1j * phase).astype(np.complex64)

        pass_mask = bp > 0.25 * float(bp.max())
        amp_med = float(np.median(np.abs(F[:, pass_mask]))) if pass_mask.any() else 1.0
        eps_white = np.float32((0.35 * amp_med) ** 2 + 1e-12)

        search_mask = None
        if max_search_px is not None:
            r_ds = max(4, int(np.ceil(max_search_px / float(ds))))
            yy = np.minimum(np.arange(ny_fft), ny_fft - np.arange(ny_fft))[:, None]
            xx = np.minimum(np.arange(nx_fft), nx_fft - np.arange(nx_fft))[None, :]
            search_mask = (yy * yy + xx * xx) <= (r_ds * r_ds)

        for e, (i, j) in enumerate(pairs):
            cross = F[j] * np.conj(F[i])
            denom = np.abs(cross) + eps_white
            cc = np.fft.irfft2((cross * bp) / denom, s=(ny_fft, nx_fft))
            if search_mask is not None:
                cc_masked = np.where(search_mask, cc, -np.inf)
                dx, dy, psr = _subpixel_peak_2d(cc_masked)
            else:
                dx, dy, psr = _subpixel_peak_2d(cc)
            deltas[e, 0] = dx * float(ds)
            deltas[e, 1] = dy * float(ds)
            weights[e] = max(0.05, psr)

    u_res = _solve_pairwise_irls_huber(
        n_frames=n_frames,
        pairs=pairs,
        deltas=deltas,
        base_weights=weights,
        gauge_weights=gauge_weights,
        huber_delta=max(0.75, 0.5 * ds),
    )
    if diagnostics is not None:
        diagnostics['pairwise_residual_px'] = _pairwise_residual(u_res, pairs, deltas)
    if init_shifts is not None:
        u_total = init_shifts + u_res
        u_total -= np.sum(gauge_weights[:, None] * u_total, axis=0, keepdims=True)
        return u_total, len(pairs)
    return u_res, len(pairs)


def _refine_global_fourier(
    frames: np.ndarray,
    init_shifts: np.ndarray,
    pixel_size: float,
    gauge_weights: np.ndarray,
    k_max: float = 0.16,
    n_iters: int = 8,
    ds_work: Optional[np.ndarray] = None,
    ds_factor: Optional[int] = None,
    smooth_pad: bool = False,
) -> Tuple[np.ndarray, int]:
    """Direct continuous Fourier-domain leave-one-out refinement of global trajectory."""
    n_frames, ny, nx = frames.shape
    if ds_work is not None and ds_factor is not None:
        ds = int(ds_factor)
        work = ds_work
        # Further 2x box-downsample to <= 512 for <0.1s pre-Stage-2 global Fourier refine
        # (Stage 2 immediately refines global + local jointly at full resolution on GPU).
        if min(work.shape[1], work.shape[2]) > 640:
            work = _downsample_frames(work, 2)
            ds *= 2
        if ds >= 4:
            k_max = min(k_max, 0.45 / float(ds))
    else:
        ds = 4 if min(ny, nx) >= 1536 else (2 if min(ny, nx) >= 512 else 1)
        work = _downsample_frames(frames, ds)
        if min(work.shape[1], work.shape[2]) > 640:
            work = _downsample_frames(work, 2)
            ds *= 2
        if ds >= 4:
            k_max = min(k_max, 0.45 / float(ds))
    _, wy, wx = work.shape
    wy_fft = next_smooth_235_even(wy) if smooth_pad else wy
    wx_fft = next_smooth_235_even(wx) if smooth_pad else wx

    win = tukey_2d(wy, wx, alpha=0.1)
    ky_full = np.fft.fftfreq(wy_fft) / float(ds)
    kx_full = np.fft.rfftfreq(wx_fft) / float(ds)
    kx_idx = np.nonzero(kx_full <= k_max)[0]
    ky_idx = np.nonzero(np.abs(ky_full) <= k_max)[0]

    means = work.mean(axis=(1, 2), keepdims=True, dtype=np.float64).astype(np.float32)
    if wy_fft == wy and wx_fft == wx:
        padded = (work - means) * win[None, :, :]
    else:
        padded = np.zeros((n_frames, wy_fft, wx_fft), dtype=np.float32)
        padded[:, :wy, :wx] = (work - means) * win[None, :, :]
    F_all = np.fft.rfft2(padded, axes=(-2, -1))
    F_crop = np.ascontiguousarray(F_all[:, ky_idx, :][:, :, kx_idx], dtype=np.complex64)

    kx = kx_full[kx_idx][None, :].astype(np.float32)
    ky = ky_full[ky_idx][:, None].astype(np.float32)
    k2 = (kx * kx + ky * ky).astype(np.float64)

    u = init_shifts.astype(np.float64).copy()
    u -= np.sum(gauge_weights[:, None] * u, axis=0, keepdims=True)

    # Vectorized shift spectra (complex64) for empirical S_cross & N
    ph0 = (2.0 * np.pi) * (u[:, 0, None, None].astype(np.float32) * kx[None] + u[:, 1, None, None].astype(np.float32) * ky[None])
    G = F_crop * (np.cos(ph0) + 1j * np.sin(ph0)).astype(np.complex64)
    Z = np.sum(G, axis=0, dtype=np.complex128)
    P_sum = np.sum(G.real * G.real + G.imag * G.imag, axis=0, dtype=np.float64)
    S_cross = (Z.real * Z.real + Z.imag * Z.imag - P_sum) / max(1.0, float(n_frames * (n_frames - 1)))
    N_pow = np.maximum(
        (n_frames * P_sum - (Z.real * Z.real + Z.imag * Z.imag)) / max(1.0, float(n_frames * (n_frames - 1))),
        1e-12,
    )

    k_mag = np.sqrt(k2)
    dk = 1.0 / float(min(ny, nx))
    n_bins = max(8, int(np.ceil(k_max / (2.0 * dk))))
    bin_idx = np.clip((k_mag / k_max * n_bins).astype(np.int32), 0, n_bins - 1)
    cnt = np.bincount(bin_idx.ravel(), minlength=n_bins).astype(np.float64)
    S_rad = np.bincount(bin_idx.ravel(), weights=S_cross.ravel(), minlength=n_bins) / np.maximum(cnt, 1.0)
    N_rad = np.bincount(bin_idx.ravel(), weights=N_pow.ravel(), minlength=n_bins) / np.maximum(cnt, 1.0)
    se = N_rad / np.sqrt(np.maximum(cnt, 1.0) * max(1.0, n_frames * (n_frames - 1) / 2.0))
    S_rad = np.maximum(0.0, S_rad - 1.5 * se)
    N_rad = np.maximum(N_rad, 1e-12)

    S_2d = S_rad[bin_idx]
    N_2d = N_rad[bin_idx]
    W_lik = S_2d / (N_2d * (N_2d + n_frames * S_2d))

    k_hp = max(pixel_size / 500.0, 2.0 / float(min(ny, nx)))
    hp = 1.0 - np.exp(-k2 / (2.0 * k_hp * k_hp))
    W_lik *= hp
    c_mult = np.ones_like(W_lik)
    c_mult[:, 0] = 0.5
    W_eff = (W_lik * c_mult).astype(np.float64)
    W_kx = (-4.0 * np.pi * W_eff * kx).astype(np.float32)
    W_ky = (-4.0 * np.pi * W_eff * ky).astype(np.float32)
    W_eff32 = W_eff.astype(np.float32)

    G_info = np.zeros((2, 2), dtype=np.float64)
    WS = W_eff * S_2d
    G_info[0, 0] = 8.0 * np.pi**2 * float(np.sum(WS * kx * kx))
    G_info[0, 1] = 8.0 * np.pi**2 * float(np.sum(WS * kx * ky))
    G_info[1, 0] = G_info[0, 1]
    G_info[1, 1] = 8.0 * np.pi**2 * float(np.sum(WS * ky * ky))

    if float(np.trace(G_info)) <= 1e-12:
        return u, 0

    H_block = max(1.0, float(n_frames - 1)) * G_info + 1e-6 * np.eye(2)
    H_inv = np.linalg.inv(H_block)

    def eval_obj_grad(u_cur: np.ndarray) -> Tuple[float, np.ndarray]:
        ph = (2.0 * np.pi) * (
            u_cur[:, 0, None, None].astype(np.float32) * kx[None]
            + u_cur[:, 1, None, None].astype(np.float32) * ky[None]
        )
        G_cur = F_crop * (np.cos(ph) + 1j * np.sin(ph)).astype(np.complex64)
        Z_cur = np.sum(G_cur, axis=0, dtype=np.complex128)
        g2 = np.sum(G_cur.real * G_cur.real + G_cur.imag * G_cur.imag, axis=0, dtype=np.float64)
        obj = float(np.sum(W_eff * (Z_cur.real * Z_cur.real + Z_cur.imag * Z_cur.imag - g2)))
        zr = np.float32(Z_cur.real)
        zi = np.float32(Z_cur.imag)
        # Im(G * conj(Z)) = G.imag * Z.real - G.real * Z.imag
        im = G_cur.imag * zr[None] - G_cur.real * zi[None]
        gx = np.sum(im * W_kx[None], axis=(1, 2), dtype=np.float64)
        gy = np.sum(im * W_ky[None], axis=(1, 2), dtype=np.float64)
        return obj, np.stack([gx, gy], axis=-1)

    obj, grad = eval_obj_grad(u)
    actual_iters = 0
    for it in range(n_iters):
        actual_iters = it + 1
        step = grad @ H_inv.T
        # Project step to centroid gauge
        step -= np.sum(gauge_weights[:, None] * step, axis=0, keepdims=True)
        max_step = float(np.max(np.hypot(step[:, 0], step[:, 1])))
        if max_step < 1e-4:
            break
        if max_step > 3.0:
            step *= 3.0 / max_step

        # Backtracking line search
        alpha = 1.0
        accepted = False
        for _ in range(6):
            u_try = u + alpha * step
            u_try -= np.sum(gauge_weights[:, None] * u_try, axis=0, keepdims=True)
            obj_try, grad_try = eval_obj_grad(u_try)
            if obj_try >= obj - 1e-9:
                u, obj, grad = u_try, obj_try, grad_try
                accepted = True
                break
            alpha *= 0.5
        if not accepted:
            break

    return u, actual_iters


def _refine_global_fourier_resident(
    cuda_session,
    init_shifts: np.ndarray,
    ny: int,
    nx: int,
    ds_in: int,
    ny_d: int,
    nx_d: int,
    pixel_size: float,
    gauge_weights: np.ndarray,
    k_max: float = 0.16,
    n_iters: int = 8,
    smooth_pad: bool = False,
) -> Tuple[np.ndarray, int]:
    """GPU-resident continuous Fourier leave-one-out refinement matching _refine_global_fourier."""
    n_frames = cuda_session.n_frames
    ds = int(ds_in)
    do_extra_ds2 = min(ny_d, nx_d) > 640
    if do_extra_ds2:
        wy, wx = ny_d // 2, nx_d // 2
        ds *= 2
    else:
        wy, wx = ny_d, nx_d
    if ds >= 4:
        k_max = min(k_max, 0.45 / float(ds))

    wy_fft = next_smooth_235_even(wy) if smooth_pad else wy
    wx_fft = next_smooth_235_even(wx) if smooth_pad else wx
    ky_full = np.fft.fftfreq(wy_fft) / float(ds)
    kx_full = np.fft.rfftfreq(wx_fft) / float(ds)
    kx_idx = np.ascontiguousarray(np.nonzero(kx_full <= k_max)[0], dtype=np.int32)
    ky_idx = np.ascontiguousarray(np.nonzero(np.abs(ky_full) <= k_max)[0], dtype=np.int32)
    nky, nkx = len(ky_idx), len(kx_idx)

    kx = kx_full[kx_idx][None, :].astype(np.float32)
    ky = ky_full[ky_idx][:, None].astype(np.float32)
    kx2d = np.ascontiguousarray(np.broadcast_to(kx, (nky, nkx)).ravel(), dtype=np.float32)
    ky2d = np.ascontiguousarray(np.broadcast_to(ky, (nky, nkx)).ravel(), dtype=np.float32)
    k2 = (kx * kx + ky * ky).astype(np.float64)

    u = init_shifts.astype(np.float64).copy()
    u -= np.sum(gauge_weights[:, None] * u, axis=0, keepdims=True)

    S_cross, N_pow = cuda_session.stage0_fine_prepare(
        do_extra_ds2=do_extra_ds2,
        ky_idx=ky_idx,
        kx_idx=kx_idx,
        kx_flat=kx2d,
        ky_flat=ky2d,
        u_init=u,
    )
    S_cross = S_cross.reshape(nky, nkx)
    N_pow = N_pow.reshape(nky, nkx)

    k_mag = np.sqrt(k2)
    dk = 1.0 / float(min(ny, nx))
    n_bins = max(8, int(np.ceil(k_max / (2.0 * dk))))
    bin_idx = np.clip((k_mag / k_max * n_bins).astype(np.int32), 0, n_bins - 1)
    cnt = np.bincount(bin_idx.ravel(), minlength=n_bins).astype(np.float64)
    S_rad = np.bincount(bin_idx.ravel(), weights=S_cross.ravel(), minlength=n_bins) / np.maximum(cnt, 1.0)
    N_rad = np.bincount(bin_idx.ravel(), weights=N_pow.ravel(), minlength=n_bins) / np.maximum(cnt, 1.0)
    se = N_rad / np.sqrt(np.maximum(cnt, 1.0) * max(1.0, n_frames * (n_frames - 1) / 2.0))
    S_rad = np.maximum(0.0, S_rad - 1.5 * se)
    N_rad = np.maximum(N_rad, 1e-12)

    S_2d = S_rad[bin_idx]
    N_2d = N_rad[bin_idx]
    W_lik = S_2d / (N_2d * (N_2d + n_frames * S_2d))

    k_hp = max(pixel_size / 500.0, 2.0 / float(min(ny, nx)))
    hp = 1.0 - np.exp(-k2 / (2.0 * k_hp * k_hp))
    W_lik *= hp
    c_mult = np.ones_like(W_lik)
    c_mult[:, 0] = 0.5
    W_eff = (W_lik * c_mult).astype(np.float64)
    W_kx = (-4.0 * np.pi * W_eff * kx).astype(np.float32)
    W_ky = (-4.0 * np.pi * W_eff * ky).astype(np.float32)

    G_info = np.zeros((2, 2), dtype=np.float64)
    WS = W_eff * S_2d
    G_info[0, 0] = 8.0 * np.pi**2 * float(np.sum(WS * kx * kx))
    G_info[0, 1] = 8.0 * np.pi**2 * float(np.sum(WS * kx * ky))
    G_info[1, 0] = G_info[0, 1]
    G_info[1, 1] = 8.0 * np.pi**2 * float(np.sum(WS * ky * ky))

    if float(np.trace(G_info)) <= 1e-12:
        return u, 0

    H_block = max(1.0, float(n_frames - 1)) * G_info + 1e-6 * np.eye(2)
    H_inv = np.linalg.inv(H_block)

    cuda_session.stage0_fine_set_weights(W_eff, W_kx, W_ky)
    obj, grad = cuda_session.stage0_fine_eval(u)

    actual_iters = 0
    for it in range(n_iters):
        actual_iters = it + 1
        step = grad @ H_inv.T
        step -= np.sum(gauge_weights[:, None] * step, axis=0, keepdims=True)
        max_step = float(np.max(np.hypot(step[:, 0], step[:, 1])))
        if max_step < 1e-4:
            break
        if max_step > 3.0:
            step *= 3.0 / max_step

        alpha = 1.0
        accepted = False
        for _ in range(6):
            u_try = u + alpha * step
            u_try -= np.sum(gauge_weights[:, None] * u_try, axis=0, keepdims=True)
            obj_try, grad_try = cuda_session.stage0_fine_eval(u_try)
            if obj_try >= obj - 1e-9:
                u, obj, grad = u_try, obj_try, grad_try
                accepted = True
                break
            alpha *= 0.5
        if not accepted:
            break

    return u, actual_iters


def run_stage0_global(
    frames: Optional[np.ndarray],
    pixel_size: float = 0.885,
    gauge_weights: Optional[np.ndarray] = None,
    do_fine_refine: bool = True,
    cuda_backend=None,
    max_ds: int = 8,
    band: int = 4,
    n_fine_iters: int = 5,
    smooth_pad: bool = True,
) -> Stage0Result:
    """Run Stage 0 coarse-to-fine robust global capture."""
    if frames is not None:
        n_frames, ny, nx = frames.shape
    elif cuda_backend is not None:
        n_frames, ny, nx = cuda_backend.n_frames, cuda_backend.ny, cuda_backend.nx
    else:
        raise ValueError("Either frames or a resident cuda_backend must be provided")

    if gauge_weights is None:
        gauge_weights = np.full(n_frames, 1.0 / n_frames, dtype=np.float64)
    else:
        gauge_weights = np.asarray(gauge_weights, dtype=np.float64)
        gauge_weights = gauge_weights / gauge_weights.sum()

    min_dim = min(ny, nx)
    if int(max_ds) >= 8 and min_dim >= 3072:
        ds = 8
    elif min_dim >= 1536:
        ds = 4
    elif min_dim >= 512:
        ds = 2
    else:
        ds = 1
    eff_band = min(int(band), max(1, n_frames - 1))

    # Full GPU-resident Stage 0 path (zero full-frame D2H/H2D, GPU fine Fourier LOO!)
    can_gpu_stage0 = (
        cuda_backend is not None
        and hasattr(cuda_backend, "stage0_pairwise_resident")
        and ((ds > 1) or (nx % 2 == 0) or bool(smooth_pad))
    )
    if can_gpu_stage0:
        pairs = _build_stage0_pairs(n_frames, band=eff_band)
        pair_i = np.array([p[0] for p in pairs], dtype=np.int32)
        pair_j = np.array([p[1] for p in pairs], dtype=np.int32)
        dx, dy, psr, ny_d, nx_d = cuda_backend.stage0_pairwise_resident(
            ds=ds,
            pixel_size=pixel_size,
            pair_i=pair_i,
            pair_j=pair_j,
            smooth_pad=smooth_pad,
        )
        deltas = np.stack([dx * float(ds), dy * float(ds)], axis=-1)
        weights = np.maximum(0.05, psr)
        u_coarse = _solve_pairwise_irls_huber(
            n_frames=n_frames,
            pairs=pairs,
            deltas=deltas,
            base_weights=weights,
            gauge_weights=gauge_weights,
            huber_delta=max(0.75, 0.5 * ds),
        )
        residual = _pairwise_residual(u_coarse, pairs, deltas)
        group_size = 1
        n_pairs = len(pairs)
        if residual > 2.0 * ds:
            if hasattr(cuda_backend, "stage0_pairwise_pooled"):
                u_coarse, n_pairs, group_size, residual = _capture_temporal_groups_resident(
                    cuda_backend, n_frames, ds, pixel_size, gauge_weights, residual,
                )
            else:
                # Transfer only the existing reduced grid; preserve resident full
                # frames and their fine-refinement workspace.
                ds_frames = cuda_backend.downsample_frames(None, ds)
                u_coarse, n_pairs, group_size, residual = _capture_temporal_groups(
                    ds_frames, ds, pixel_size, gauge_weights, residual,
                    smooth_pad=smooth_pad,
                )
        if do_fine_refine:
            u_fine, n_fine_iters = _refine_global_fourier_resident(
                cuda_session=cuda_backend,
                init_shifts=u_coarse,
                ny=ny,
                nx=nx,
                ds_in=ds,
                ny_d=ny_d,
                nx_d=nx_d,
                pixel_size=pixel_size,
                gauge_weights=gauge_weights,
                n_iters=int(n_fine_iters),
                smooth_pad=smooth_pad,
            )
        else:
            u_fine, n_fine_iters = u_coarse.copy(), 0
        return Stage0Result(
            shifts=u_fine,
            coarse_shifts=u_coarse,
            pyramid_factor=ds,
            n_pairs=n_pairs,
            n_fine_iters=n_fine_iters,
            temporal_group_size=group_size,
            pairwise_residual_px=residual,
        )

    if frames is None:
        # Resident-only input the GPU path cannot take (ds == 1 with odd width):
        # fetch the session's preprocessed frames once and use the host path.
        frames = cuda_backend.get_frames_f32()

    # Downsample ONCE (on GPU if cuda_backend supports it, else CPU)
    if cuda_backend is not None and ds > 1 and hasattr(cuda_backend, "downsample_frames"):
        ds_frames = cuda_backend.downsample_frames(frames, ds)
    else:
        ds_frames = _downsample_frames(frames, ds)

    # Level 1: Coarse 8x/4x (or 2x/1x) unrestricted pairwise phase correlation + IRLS Huber
    diagnostics = {}
    u_coarse, n_pairs = _pairwise_pyramid_level(
        frames=frames,
        ds=ds,
        pixel_size=pixel_size,
        gauge_weights=gauge_weights,
        band=eff_band,
        cuda_backend=cuda_backend,
        ds_frames=ds_frames,
        diagnostics=diagnostics,
        smooth_pad=smooth_pad,
    )
    residual = diagnostics['pairwise_residual_px']
    group_size = 1
    if residual > 2.0 * ds:
        u_coarse, n_pairs, group_size, residual = _capture_temporal_groups(
            ds_frames, ds, pixel_size, gauge_weights, residual,
            smooth_pad=smooth_pad,
        )

    # Level 2: Direct continuous Fourier leave-one-out refinement (Stage 2 then
    # jointly refines global + local shifts at full resolution).
    if do_fine_refine:
        u_fine, n_fine_iters = _refine_global_fourier(
            frames=frames,
            init_shifts=u_coarse,
            pixel_size=pixel_size,
            gauge_weights=gauge_weights,
            n_iters=int(n_fine_iters),
            ds_work=ds_frames,
            ds_factor=ds,
            smooth_pad=smooth_pad,
        )
    else:
        u_fine, n_fine_iters = u_coarse.copy(), 0

    return Stage0Result(
        shifts=u_fine,
        coarse_shifts=u_coarse,
        pyramid_factor=ds,
        n_pairs=n_pairs,
        n_fine_iters=n_fine_iters,
        temporal_group_size=group_size,
        pairwise_residual_px=residual,
    )
