"""Helpers for 2x2 Stage 2 (field) vs Stage 3 (warp) attribution arms."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Tuple

import numpy as np
from scipy.ndimage import map_coordinates

from .basis import DisplacementBasis
from .stage1_weights import equivalent_300kv_doses, grant_grigorieff_amp
from .stage3_reconstruct import Stage3Result, compute_coverage_mask, run_stage3_reconstruct


class MotionStarBasisAdapter:
    """Adapter exposing a RELION MotionStar field through the Stage 3 basis interface.

    Converts MotionStar's applied convention D = global + local_poly into
    nextgen_mc's forward material displacement convention u = -D.
    """

    def __init__(self, star) -> None:
        self.star = star
        self.n_frames = int(star.n_frames)
        self.nx = int(star.nx)
        self.ny = int(star.ny)
        self._frames_1 = np.arange(1, self.n_frames + 1, dtype=np.float64)

    def eval_field(
        self,
        theta: Optional[np.ndarray],
        x: np.ndarray,
        y: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "frame0",
    ) -> np.ndarray:
        del theta
        # MotionStar.field returns applied D(frame, pt, 2); nextgen uses forward u = -D.
        u = -self.star.field(self._frames_1, x, y, use_local=True)
        if gauge == "frame0":
            u = u - u[0:1, :, :]
        elif gauge == "centroid":
            u = u - np.mean(u, axis=0, keepdims=True)
        return u

    def eval_velocities(
        self,
        theta: Optional[np.ndarray],
        x: np.ndarray,
        y: np.ndarray,
    ) -> np.ndarray:
        u = self.eval_field(theta, x, y, gauge="centroid")
        v = np.zeros_like(u)
        if self.n_frames == 1:
            return v
        v[0] = u[1] - u[0]
        v[-1] = u[-1] - u[-2]
        if self.n_frames > 2:
            v[1:-1] = 0.5 * (u[2:] - u[:-2])
        return v


def reconstruct_v1_field_ng_warp(
    frames: np.ndarray,
    star,
    pixel_size: float,
    voltage: float,
    dose_per_frame: float,
    pre_exposure: float = 0.0,
    gauge: Literal["centroid", "frame0"] = "frame0",
    fft_size: int = 384,
    pad: int = 32,
    cuda_backend=None,
) -> Stage3Result:
    """Push a v1 MotionStar displacement field through Stage 3 Fourier-exact warp."""
    adapter = MotionStarBasisAdapter(star)
    return run_stage3_reconstruct(
        frames=frames,
        basis=adapter,  # type: ignore[arg-type]
        theta=np.zeros(1, dtype=np.float64),
        Sigma_theta=None,
        pixel_size=pixel_size,
        voltage=voltage,
        dose_per_frame=dose_per_frame,
        pre_exposure=pre_exposure,
        do_dose_weighting=True,
        use_velocity_blur=False,
        use_uncertainty_envelope=False,
        gauge=gauge,
        fft_size=fft_size,
        pad=pad,
        cuda_backend=cuda_backend,
    )


def _eval_field_on_grid(
    basis: DisplacementBasis,
    theta: np.ndarray,
    nx: int,
    ny: int,
    gauge: Literal["centroid", "frame0"] = "frame0",
    grid_n: int = 65,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate (global_u (N,2), local_u_grid (N, gy, gx, 2)) on a smooth lattice."""
    u_g = basis.eval_global(theta)
    if gauge == "frame0":
        u_g = u_g - u_g[0:1]

    gx = min(grid_n, nx)
    gy = min(grid_n, ny)
    xs = np.linspace(0.0, nx - 1.0, gx)
    ys = np.linspace(0.0, ny - 1.0, gy)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    u_all = basis.eval_field(theta, xx.ravel(), yy.ravel(), gauge=gauge).reshape(
        basis.n_frames, gy, gx, 2
    )
    u_loc = u_all - u_g[:, None, None, :]
    return u_g, u_loc, u_all


def reconstruct_ng_field_spatial_warp(
    frames: np.ndarray,
    basis: DisplacementBasis,
    theta: np.ndarray,
    pixel_size: float,
    voltage: float,
    dose_per_frame: float,
    interp: Literal["bilinear", "cubic"] = "bilinear",
    pre_exposure: float = 0.0,
    gauge: Literal["centroid", "frame0"] = "frame0",
    grid_n: int = 65,
) -> Stage3Result:
    """Apply nextgen_mc's displacement field with v1-style global FFT shift + spatial warp.

    For each frame t:
      1. Fourier-shift frame t by the global displacement (-u_g[t]).
      2. Apply Grant-Grigorieff dose weighting (for DW sum; unweighted for noDW sum).
      3. Resample locally at detector coordinate q + u_loc(q, t) using bilinear
         (order=1) or cubic B-spline (order=3) interpolation with edge-clamp border.
    Matches the exact two-pass (Fourier global + real-space local) architecture
    of MotionCorr v1 so Stage 2 vs Stage 3 attribution is clean.
    """
    n_frames, ny, nx = frames.shape
    order = 1 if interp == "bilinear" else 3
    if interp not in ("bilinear", "cubic"):
        raise ValueError(f"Unsupported interp mode: {interp}")

    u_g, u_loc_grid, _ = _eval_field_on_grid(
        basis, theta, nx=nx, ny=ny, gauge=gauge, grid_n=grid_n
    )
    gy, gx = u_loc_grid.shape[1], u_loc_grid.shape[2]

    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
    doses_300 = equivalent_300kv_doses(
        n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
    )
    H_dose = grant_grigorieff_amp(k_inv_ang, doses_300).astype(np.float64)

    # White-noise-preserving normalization matching Stage 3 / RELION DW.
    H2_sum = np.sum(H_dose * H_dose, axis=0)
    dw_norm = np.sqrt(float(n_frames)) / np.sqrt(H2_sum + 1e-12)

    # Precompute bilinear upsampling weights from the 65x65 smooth field lattice.
    row_f = np.linspace(0.0, float(gy - 1), ny, dtype=np.float64)
    col_f = np.linspace(0.0, float(gx - 1), nx, dtype=np.float64)
    iy0 = np.clip(np.floor(row_f).astype(np.int32), 0, max(0, gy - 2))
    ix0 = np.clip(np.floor(col_f).astype(np.int32), 0, max(0, gx - 2))
    wy = (row_f - iy0).astype(np.float32)
    wx = (col_f - ix0).astype(np.float32)

    base_y = np.arange(ny, dtype=np.float32)[:, None]
    base_x = np.arange(nx, dtype=np.float32)[None, :]

    acc_nodw = np.zeros((ny, nx), dtype=np.float64)
    acc_dw = np.zeros((ny, nx), dtype=np.float64)

    for t in range(n_frames):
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

        # Bilinearly expand smooth local displacement field to full (ny, nx).
        ux_g = u_loc_grid[t, :, :, 0].astype(np.float32)
        uy_g = u_loc_grid[t, :, :, 1].astype(np.float32)
        ux_row = ux_g[:, ix0] * (1.0 - wx)[None, :] + ux_g[:, np.minimum(ix0 + 1, gx - 1)] * wx[None, :]
        uy_row = uy_g[:, ix0] * (1.0 - wx)[None, :] + uy_g[:, np.minimum(ix0 + 1, gx - 1)] * wx[None, :]
        ux_full = ux_row[iy0, :] * (1.0 - wy)[:, None] + ux_row[np.minimum(iy0 + 1, gy - 1), :] * wy[:, None]
        uy_full = uy_row[iy0, :] * (1.0 - wy)[:, None] + uy_row[np.minimum(iy0 + 1, gy - 1), :] * wy[:, None]

        # Sample globally aligned frame at (x + u_loc_x, y + u_loc_y).
        coords = np.empty((2, ny, nx), dtype=np.float32)
        coords[0] = base_y + uy_full
        coords[1] = base_x + ux_full

        acc_nodw += map_coordinates(img_nodw, coords, order=order, mode="nearest", prefilter=(order == 3))
        acc_dw += map_coordinates(img_dw, coords, order=order, mode="nearest", prefilter=(order == 3))

    cov_mask = compute_coverage_mask(basis, theta, gauge=gauge)
    return Stage3Result(
        micrograph_dw=acc_dw.astype(np.float32),
        micrograph_nodw=acc_nodw.astype(np.float32),
        coverage_mask=cov_mask,
        tile_fft_size=0,
        tile_stride=0,
        n_tiles=0,
    )
