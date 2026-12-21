"""Stage 3: Single-pass tiled Fourier-exact warp + blur-aware matched filter.

Key properties:
- Single resampling pass directly from raw gain-corrected frames (NO circular
  global wrap and NO bilinear/cubic interpolation MTF attenuation!).
- Integer-pixel tile extraction + fractional Fourier phase ramp (|u_frac| <= 0.5 px)
  inside padded 256x256/384x384 tiles (Hann partition-of-unity core + 32-px halo).
- Anisotropic matched-filter frame combination with dose, velocity-blur, and
  motion-uncertainty Debye-Waller factors:
    H_t(k) = H_dose,t(k) * sinc(k . v_{w,t}) * exp(-2 pi^2 k^T Sigma_u(q_w, t) k)
  with white-noise-preserving normalization sqrt(N) * sum(H_t * F_t) / sqrt(sum(H_t^2)).
- Outputs both aligned_dw (matched-filter dose/blur-weighted sum) and aligned_noDW
  (single-pass Fourier-exact unweighted sum), plus an exact temporal coverage mask.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Literal, Optional, Tuple

import numpy as np

from .basis import DisplacementBasis
from .stage1_weights import equivalent_300kv_doses, grant_grigorieff_amp


# Measured bound on 512x512 affine expansion (k=0.35 cyc/px, 384/32 tile core=320):
# at 0.25% expansion, max corner spread is 0.566 px and amplitude transfer is 0.980.
INTRATILE_SPREAD_WARN_PX: float = 0.55

ADAPTIVE_RECON_LADDER: Tuple[Tuple[int, int], ...] = (
    (384, 32),
    (256, 32),
    (192, 32),
    (128, 16),
    (96, 16),
    (64, 16),
)


@dataclass
class Stage3Result:
    """Output micrographs and temporal coverage mask from Stage 3."""

    micrograph_dw: np.ndarray  # (H, W) float32 matched-filter dose/blur-weighted sum
    micrograph_nodw: np.ndarray  # (H, W) float32 single-pass Fourier-exact unweighted sum
    coverage_mask: np.ndarray  # (H, W) float32 fraction of frames with full detector support [0, 1]
    tile_fft_size: int
    tile_stride: int
    n_tiles: int


def _recon_tile_stride(fft_size: int, pad: int, blend: int = 0) -> int:
    """Return effective Stage 3 tile stride for Hann (blend<=0) or Tukey POU (blend>0)."""
    core_w = int(fft_size) - 2 * int(pad)
    if int(blend) <= 0:
        return core_w // 2
    b = min(int(blend), core_w // 2)
    return core_w - b


@lru_cache(maxsize=32)
def _build_recon_tile_plan(
    ny: int,
    nx: int,
    fft_size: int = 256,
    pad: int = 32,
    blend: int = 0,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, int, int]:
    """Build exact partition-of-unity Hann or Tukey synthesis tile grid with safety halo.

    When blend <= 0 (legacy Hann): core width core_w = fft_size - 2*pad, stride = core_w // 2.
      sin^2(pi*(i+0.5)/core_w) + sin^2(pi*(i+0.5-stride)/core_w) == 1.0 identically.
    When blend > 0 (Tukey POU): flat plateau of 1.0 in core center with sin^2 ramps of width
      b = min(blend, core_w // 2) on each side and stride = core_w - b.
      sin^2(pi*(i+0.5)/(2*b)) + sin^2(pi*(b-1-i+0.5)/(2*b)) == 1.0 identically.
    """
    # Adapt cleanly for small test movies (e.g. 512x512)
    min_dim = min(ny, nx)
    if min_dim < fft_size:
        fft_size = 128 if min_dim >= 128 else 64
        pad = fft_size // 8
    core_w = fft_size - 2 * pad
    b = min(int(blend), core_w // 2) if int(blend) > 0 else 0

    if b > 0 and b < (core_w // 2):
        stride = core_w - b

        def _tile_starts_tukey(length: int) -> list[int]:
            starts: list[int] = []
            c0 = -b
            while True:
                starts.append(c0)
                if c0 + core_w - b >= length:
                    break
                c0 += stride
            return starts

        cy_starts = _tile_starts_tukey(ny)
        cx_starts = _tile_starts_tukey(nx)

        w1d = np.ones(core_w, dtype=np.float64)
        ramp = np.sin(np.pi * (np.arange(b, dtype=np.float64) + 0.5) / (2.0 * float(b))) ** 2
        w1d[:b] = ramp
        w1d[core_w - b :] = ramp[::-1]
    else:
        stride = core_w // 2

        def _tile_starts(length: int) -> list[int]:
            # Tile core starts at c0; FFT box starts at c0 - pad
            # Cover [0, length) completely with stride spacing
            starts = list(range(-stride, length, stride))
            # Keep only tiles whose core [c0, c0 + core_w) intersects [0, length)
            return [c0 for c0 in starts if (c0 + core_w > 0) and (c0 < length)]

        cy_starts = _tile_starts(ny)
        cx_starts = _tile_starts(nx)

        # Exact sin^2 (Hann) window on [0, core_w)
        idx = np.arange(core_w, dtype=np.float64)
        w1d = np.sin(np.pi * (idx + 0.5) / float(core_w)) ** 2

    c0y_list, c0x_list = [], []
    for c0y in cy_starts:
        for c0x in cx_starts:
            c0y_list.append(c0y)
            c0x_list.append(c0x)

    c0y_arr = np.array(c0y_list, dtype=np.int32)
    c0x_arr = np.array(c0x_list, dtype=np.int32)
    syn_win = np.outer(w1d, w1d).astype(np.float32)  # (core_w, core_w)

    return c0y_arr, c0x_arr, syn_win, fft_size, pad


_SPREAD_PHI_CACHE: dict[tuple, tuple] = {}


def compute_intratile_displacement_spread(
    basis: DisplacementBasis,
    theta: np.ndarray,
    gauge: Literal["centroid", "frame0"] = "frame0",
    fft_size: int = 384,
    pad: int = 32,
    blend: int = 0,
) -> float:
    """Return max over tiles and frames of |u(core corner/edge) - u(tile center)| in px.

    Uses the exact Stage 3 tile plan (clamped core intersection with [0, nx] x [0, ny])
    and reconstruction gauge. Cheap: evaluates only 9 points per tile.
    """
    ny, nx = basis.ny, basis.nx
    key = (id(basis), ny, nx, int(fft_size), int(pad), int(blend))
    # Entries keep the keyed object alive so its id() cannot be reused by
    # another movie's object while the entry exists; check identity on hit.
    hit = _SPREAD_PHI_CACHE.get(key)
    cached = hit[1] if hit is not None and hit[0] is basis else None
    if cached is None:
        c0y_arr, c0x_arr, _, fft_size_eff, pad_eff = _build_recon_tile_plan(
            ny, nx, fft_size=fft_size, pad=pad, blend=blend
        )
        hw = fft_size_eff - 2 * pad_eff
        cx = c0x_arr.astype(np.float64) + 0.5 * hw
        cy = c0y_arr.astype(np.float64) + 0.5 * hw
        x0 = np.maximum(0.0, c0x_arr.astype(np.float64))
        x1 = np.minimum(float(nx), c0x_arr.astype(np.float64) + hw)
        y0 = np.maximum(0.0, c0y_arr.astype(np.float64))
        y1 = np.minimum(float(ny), c0y_arr.astype(np.float64) + hw)
        xm = 0.5 * (x0 + x1)
        ym = 0.5 * (y0 + y1)
        pts_x = np.stack([x0, x1, x0, x1, xm, xm, x0, x1], axis=0).ravel()
        pts_y = np.stack([y0, y0, y1, y1, y0, y1, ym, ym], axis=0).ravel()
        Phi_c = basis.eval_spatial(cx, cy)
        Phi_p = basis.eval_spatial(pts_x, pts_y)
        n_tiles = len(c0y_arr)
        if len(_SPREAD_PHI_CACHE) >= 16:
            _SPREAD_PHI_CACHE.clear()
        cached = (Phi_c, Phi_p, n_tiles)
        _SPREAD_PHI_CACHE[key] = (basis, cached)
    else:
        Phi_c, Phi_p, n_tiles = cached

    u_center = basis.eval_field_with_phi(theta, Phi_c, gauge=gauge)  # (N, W, 2)
    u_pts = basis.eval_field_with_phi(theta, Phi_p, gauge=gauge).reshape(
        basis.n_frames, 8, n_tiles, 2
    )
    diff = u_pts - u_center[:, None, :, :]
    return float(np.sqrt(np.max(diff[..., 0] ** 2 + diff[..., 1] ** 2)))


def choose_adaptive_recon_tile_params(
    basis: DisplacementBasis,
    theta: np.ndarray,
    gauge: Literal["centroid", "frame0"] = "frame0",
    fft_size: int = 384,
    pad: int = 32,
    spread_thresh_px: float = INTRATILE_SPREAD_WARN_PX,
    blend: int = 0,
) -> Tuple[int, int, float]:
    """Shrink Stage 3 (fft_size, pad) until within-tile spread <= spread_thresh_px."""
    spread = compute_intratile_displacement_spread(
        basis, theta, gauge=gauge, fft_size=fft_size, pad=pad, blend=blend
    )
    if spread <= spread_thresh_px:
        return int(fft_size), int(pad), spread

    cur_core = int(fft_size) - 2 * int(pad)
    best_f, best_p, best_s = int(fft_size), int(pad), spread
    for cand_f, cand_p in ADAPTIVE_RECON_LADDER:
        if (cand_f - 2 * cand_p) >= cur_core:
            continue
        if min(basis.ny, basis.nx) < cand_f:
            continue
        cand_s = compute_intratile_displacement_spread(
            basis, theta, gauge=gauge, fft_size=cand_f, pad=cand_p, blend=blend
        )
        best_f, best_p, best_s = int(cand_f), int(cand_p), cand_s
        if cand_s <= spread_thresh_px:
            return best_f, best_p, best_s
    return best_f, best_p, best_s


def _extract_clamped_tile(
    frames: np.ndarray,
    y_start: int,
    x_start: int,
    size: int,
) -> np.ndarray:
    """Extract (N, size, size) tile from frames with fast edge-clamp padding (zero wrap)."""
    n_frames, ny, nx = frames.shape
    y_end = y_start + size
    x_end = x_start + size
    if y_start >= 0 and y_end <= ny and x_start >= 0 and x_end <= nx:
        return frames[:, y_start:y_end, x_start:x_end]
    ys = np.clip(np.arange(y_start, y_end), 0, ny - 1)
    xs = np.clip(np.arange(x_start, x_end), 0, nx - 1)
    return frames[:, ys, :][:, :, xs]


def compute_coverage_mask(
    basis: DisplacementBasis,
    theta: np.ndarray,
    gauge: Literal["centroid", "frame0"] = "centroid",
) -> np.ndarray:
    """Compute exact per-pixel temporal support fraction in [0, 1] across all frames.

    Evaluates the smooth displacement field on a 65x65 lattice and checks only
    border pixels within max(|u|) + 2 of the four detector edges (interior pixels
    have exact coverage == 1.0 identically).
    """
    ny, nx = basis.ny, basis.nx
    gx = min(65, nx)
    gy = min(65, ny)
    xs = np.linspace(0.0, nx - 1.0, gx)
    ys = np.linspace(0.0, ny - 1.0, gy)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    u_grid = basis.eval_field(theta, xx.ravel(), yy.ravel(), gauge=gauge).reshape(
        basis.n_frames, gy, gx, 2
    )

    max_ux = int(np.ceil(float(np.max(np.abs(u_grid[..., 0]))))) + 2
    max_uy = int(np.ceil(float(np.max(np.abs(u_grid[..., 1]))))) + 2
    cov = np.ones((ny, nx), dtype=np.float32)
    if max_ux <= 0 and max_uy <= 0:
        return cov

    # Build boolean mask of border candidate pixels only
    border = np.zeros((ny, nx), dtype=bool)
    my = min(ny, max_uy)
    mx = min(nx, max_ux)
    border[:my, :] = True
    border[ny - my :, :] = True
    border[:, :mx] = True
    border[:, nx - mx :] = True

    by, bx = np.nonzero(border)
    if by.size == 0:
        return cov

    fy = by.astype(np.float64) * ((gy - 1) / max(1.0, ny - 1.0))
    fx = bx.astype(np.float64) * ((gx - 1) / max(1.0, nx - 1.0))
    iy0 = np.clip(np.floor(fy).astype(np.int32), 0, gy - 2)
    ix0 = np.clip(np.floor(fx).astype(np.int32), 0, gx - 2)
    wy = (fy - iy0).astype(np.float32)
    wx = (fx - ix0).astype(np.float32)
    w00 = (1.0 - wy) * (1.0 - wx)
    w01 = (1.0 - wy) * wx
    w10 = wy * (1.0 - wx)
    w11 = wy * wx

    ug32 = u_grid.astype(np.float32)
    bx32 = bx.astype(np.float32)
    by32 = by.astype(np.float32)
    hits = np.zeros(by.size, dtype=np.float32)
    for t in range(basis.n_frames):
        ux_t = ug32[t, :, :, 0]
        uy_t = ug32[t, :, :, 1]
        ux = (
            w00 * ux_t[iy0, ix0]
            + w01 * ux_t[iy0, ix0 + 1]
            + w10 * ux_t[iy0 + 1, ix0]
            + w11 * ux_t[iy0 + 1, ix0 + 1]
        )
        uy = (
            w00 * uy_t[iy0, ix0]
            + w01 * uy_t[iy0, ix0 + 1]
            + w10 * uy_t[iy0 + 1, ix0]
            + w11 * uy_t[iy0 + 1, ix0 + 1]
        )
        sx = bx32 + ux
        sy = by32 + uy
        hits += ((sx >= 0.0) & (sx <= nx - 1.0) & (sy >= 0.0) & (sy <= ny - 1.0))

    cov[by, bx] = hits / float(basis.n_frames)
    return cov


def reconstruct_single_pass_cpu(
    frames: np.ndarray,
    basis: DisplacementBasis,
    theta: np.ndarray,
    Sigma_theta: Optional[np.ndarray],
    pixel_size: float = 0.885,
    voltage: float = 300.0,
    dose_per_frame: float = 1.0,
    pre_exposure: float = 0.0,
    do_dose_weighting: bool = True,
    use_velocity_blur: bool = True,
    use_uncertainty_envelope: bool = True,
    gauge: Literal["centroid", "frame0"] = "centroid",
    fft_size: int = 256,
    pad: int = 32,
    blend: int = 0,
    compute_nodw: bool = True,
    compute_dw: bool = True,
) -> Stage3Result:
    """CPU reference implementation of Stage 3 single-pass tiled Fourier-exact warp."""
    if not compute_nodw and not compute_dw:
        compute_nodw = True
        compute_dw = True
    n_frames, ny, nx = frames.shape
    c0y_arr, c0x_arr, syn_win, fft_size, pad = _build_recon_tile_plan(
        ny, nx, fft_size=fft_size, pad=pad, blend=blend
    )
    hann_w = fft_size - 2 * pad
    stride = _recon_tile_stride(fft_size, pad, blend=blend)
    n_tiles = len(c0y_arr)

    centers_x = c0x_arr.astype(np.float64) + 0.5 * hann_w
    centers_y = c0y_arr.astype(np.float64) + 0.5 * hann_w

    # Displacements (N, W, 2) and intra-frame velocities (N, W, 2) at tile centers
    u_nw = basis.eval_field(theta, centers_x, centers_y, gauge=gauge)
    v_nw = basis.eval_velocities(theta, centers_x, centers_y)

    # Per-tile-frame posterior displacement covariance (N, W, 2, 2)
    if use_uncertainty_envelope and Sigma_theta is not None:
        cov_nw = basis.point_displacement_covariance(
            Sigma_theta, centers_x, centers_y, gauge=gauge
        )
    else:
        cov_nw = np.zeros((n_frames, n_tiles, 2, 2), dtype=np.float64)

    # Frequency grid for fft_size x fft_size rfft2
    ky = np.fft.fftfreq(fft_size)[:, None]
    kx = np.fft.rfftfreq(fft_size)[None, :]
    k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))

    if do_dose_weighting and dose_per_frame > 0.0:
        doses_300 = equivalent_300kv_doses(
            n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
        )
        H_dose = grant_grigorieff_amp(k_inv_ang, doses_300).astype(np.float64)
    else:
        H_dose = np.ones((n_frames, fft_size, fft_size // 2 + 1), dtype=np.float64)

    out_dw = np.zeros((ny, nx), dtype=np.float64)
    out_nodw = np.zeros((ny, nx), dtype=np.float64)
    w_sum = np.zeros((ny, nx), dtype=np.float64)
    sqrt_N = np.sqrt(float(n_frames))

    for w in range(n_tiles):
        c0y = int(c0y_arr[w])
        c0x = int(c0x_arr[w])
        # Clip core intersection with [0, ny) x [0, nx)
        iy0 = max(0, c0y)
        iy1 = min(ny, c0y + hann_w)
        ix0 = max(0, c0x)
        ix1 = min(nx, c0x + hann_w)
        sy0 = iy0 - c0y
        sy1 = iy1 - c0y
        sx0 = ix0 - c0x
        sx1 = ix1 - c0x

        # Extract per-frame integer-shifted tiles (N, fft_size, fft_size)
        u_int = np.rint(u_nw[:, w, :]).astype(np.int32)  # (N, 2)
        u_frac = u_nw[:, w, :] - u_int.astype(np.float64)  # (N, 2) in [-0.5, 0.5]

        stack = np.empty((n_frames, fft_size, fft_size), dtype=np.float32)
        for t in range(n_frames):
            ty = c0y - pad + int(u_int[t, 1])
            tx = c0x - pad + int(u_int[t, 0])
            stack[t] = _extract_clamped_tile(frames[t : t + 1], ty, tx, fft_size)[0]

        F_stack = np.fft.rfft2(stack, axes=(-2, -1))  # (N, fft_size, fft_size//2+1)

        # Apply fractional phase ramp and accumulate both noDW and blur-aware BLUE/Wiener DW
        acc_nodw = np.zeros(F_stack.shape[1:], dtype=np.complex128)
        acc_dw = np.zeros(F_stack.shape[1:], dtype=np.complex128)
        H2_sum = np.zeros(F_stack.shape[1:], dtype=np.float64)

        for t in range(n_frames):
            ph_x = 2.0 * np.pi * kx * u_frac[t, 0]
            ph_y = 2.0 * np.pi * ky * u_frac[t, 1]
            # Exact Hermitian-symmetric Fourier shift (real cos at Nyquist kx=0.5 / ky=-0.5)
            mx = np.exp(1j * ph_x)
            mx[:, -1] = np.cos(np.pi * u_frac[t, 0])
            my = np.exp(1j * ph_y)
            my[fft_size // 2, :] = np.cos(np.pi * u_frac[t, 1])
            shifted = F_stack[t] * (my * mx)
            acc_nodw += shifted

            H_t = H_dose[t]
            if use_velocity_blur:
                kv = kx * v_nw[t, w, 0] + ky * v_nw[t, w, 1]
                H_t = H_t * np.sinc(kv)
            if use_uncertainty_envelope and Sigma_theta is not None:
                c00 = cov_nw[t, w, 0, 0]
                c01 = cov_nw[t, w, 0, 1]
                c11 = cov_nw[t, w, 1, 1]
                quad = kx * kx * c00 + 2.0 * kx * ky * c01 + ky * ky * c11
                H_t = H_t * np.exp(-2.0 * (np.pi**2) * np.maximum(0.0, quad))

            acc_dw += H_t * shifted
            H2_sum += H_t * H_t

        # White-noise-preserving BLUE/Wiener normalization
        win_sub = syn_win[sy0:sy1, sx0:sx1]
        if compute_nodw:
            tile_nodw = np.fft.irfft2(acc_nodw, s=(fft_size, fft_size))[
                pad : pad + hann_w, pad : pad + hann_w
            ]
            out_nodw[iy0:iy1, ix0:ix1] += win_sub * tile_nodw[sy0:sy1, sx0:sx1]
        if compute_dw:
            acc_dw = acc_dw * (sqrt_N / np.sqrt(H2_sum + 1e-12))
            tile_dw = np.fft.irfft2(acc_dw, s=(fft_size, fft_size))[
                pad : pad + hann_w, pad : pad + hann_w
            ]
            out_dw[iy0:iy1, ix0:ix1] += win_sub * tile_dw[sy0:sy1, sx0:sx1]
        w_sum[iy0:iy1, ix0:ix1] += win_sub

    w_safe = np.maximum(w_sum, 1e-12)
    out_nodw = (out_nodw / w_safe).astype(np.float32) if compute_nodw else None
    out_dw = (out_dw / w_safe).astype(np.float32) if compute_dw else None
    cov_mask = compute_coverage_mask(basis, theta, gauge=gauge)

    return Stage3Result(
        micrograph_dw=out_dw,
        micrograph_nodw=out_nodw,
        coverage_mask=cov_mask,
        tile_fft_size=fft_size,
        tile_stride=stride,
        n_tiles=n_tiles,
    )


def run_stage3_reconstruct(
    frames: np.ndarray,
    basis: DisplacementBasis,
    theta: np.ndarray,
    Sigma_theta: Optional[np.ndarray],
    pixel_size: float = 0.885,
    voltage: float = 300.0,
    dose_per_frame: float = 1.0,
    pre_exposure: float = 0.0,
    do_dose_weighting: bool = True,
    use_velocity_blur: bool = True,
    use_uncertainty_envelope: bool = True,
    gauge: Literal["centroid", "frame0"] = "centroid",
    fft_size: int = 256,
    pad: int = 32,
    blend: int = 0,
    compute_nodw: bool = True,
    compute_dw: bool = True,
    cuda_backend=None,
) -> Stage3Result:
    """Dispatch Stage 3 reconstruction to CUDA backend if available, else CPU."""
    if cuda_backend is not None:
        return cuda_backend.reconstruct_single_pass(
            frames=frames,
            basis=basis,
            theta=theta,
            Sigma_theta=Sigma_theta,
            pixel_size=pixel_size,
            voltage=voltage,
            dose_per_frame=dose_per_frame,
            pre_exposure=pre_exposure,
            do_dose_weighting=do_dose_weighting,
            use_velocity_blur=use_velocity_blur,
            use_uncertainty_envelope=use_uncertainty_envelope,
            gauge=gauge,
            fft_size=fft_size,
            pad=pad,
            blend=blend,
            compute_nodw=compute_nodw,
            compute_dw=compute_dw,
        )
    return reconstruct_single_pass_cpu(
        frames=frames,
        basis=basis,
        theta=theta,
        Sigma_theta=Sigma_theta,
        pixel_size=pixel_size,
        voltage=voltage,
        dose_per_frame=dose_per_frame,
        pre_exposure=pre_exposure,
        do_dose_weighting=do_dose_weighting,
        use_velocity_blur=use_velocity_blur,
        use_uncertainty_envelope=use_uncertainty_envelope,
        gauge=gauge,
        fft_size=fft_size,
        pad=pad,
        blend=blend,
        compute_nodw=compute_nodw,
        compute_dw=compute_dw,
    )
