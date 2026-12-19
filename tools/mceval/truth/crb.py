#!/usr/bin/env python3
"""Model-matched Cramér–Rao bound for MotionCorr's polynomial + global-shift estimator.

Adapted from PR #309 (af20d092:tools/research/crb_audit.py), GPL-2.0-or-later.
Computes the CRB for a free global shift per frame (frame 0 pinned to 0) plus the
third-order polynomial local model {u, u^2, v, v^2, uv} x {z, z^2, z^3}, treating the
specimen template as an unknown nuisance.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

FD8 = np.array([1 / 280, -4 / 105, 1 / 5, -4 / 5, 0.0, 4 / 5, -1 / 5, 4 / 105, -1 / 280])


def spatial_S(x: np.ndarray, y: np.ndarray, nx: int, ny: int) -> np.ndarray:
    u = np.asarray(x, dtype=np.float64) / float(nx) - 0.5
    v = np.asarray(y, dtype=np.float64) / float(ny) - 0.5
    return np.stack([np.ones_like(u), u, u * u, v, v * v, u * v], axis=0)


def fisher_moments(gxx: np.ndarray, gxy: np.ndarray, gyy: np.ndarray, nx: int, ny: int, block: int = 256) -> np.ndarray:
    M = np.zeros((2, 2, 6, 6), dtype=np.float64)
    G = {(0, 0): gxx, (0, 1): gxy, (1, 0): gxy, (1, 1): gyy}
    for y0 in range(0, ny, block):
        iy, ix = np.mgrid[y0 : min(y0 + block, ny), 0:nx]
        S = spatial_S(ix, iy, nx, ny).reshape(6, -1)
        for (a, b), g in G.items():
            w = g[y0 : y0 + block].ravel()
            M[a, b] += (S * w) @ S.T
    return M


def frame_B(n_frames: int) -> np.ndarray:
    nth = (n_frames - 1) + 15
    Bs = []
    for f in range(1, n_frames + 1):
        z = float(f - 1)
        B = np.zeros((6, nth), dtype=np.float64)
        if f >= 2:
            B[0, f - 2] = 1.0
        T = np.array([z, z * z, z**3], dtype=np.float64)
        for s in range(1, 6):
            B[s, (n_frames - 1) + 3 * (s - 1) : (n_frames - 1) + 3 * s] = T
        Bs.append(B)
    return np.asarray(Bs, dtype=np.float64)


def model_fisher(M: np.ndarray, n_frames: int, template_known: bool = False) -> Tuple[np.ndarray, np.ndarray]:
    Bs = frame_B(n_frames)
    nth = Bs.shape[2]
    I = np.zeros((2 * nth, 2 * nth), dtype=np.float64)
    Bsum = Bs.sum(axis=0)
    for a in range(2):
        for b in range(2):
            blk = np.einsum("fsi,st,ftj->ij", Bs, M[a, b], Bs)
            if not template_known:
                blk -= Bsum.T @ M[a, b] @ Bsum / float(n_frames)
            I[a * nth : (a + 1) * nth, b * nth : (b + 1) * nth] = blk
    return I, Bs


def field_crb(I: np.ndarray, Bs: np.ndarray, x: np.ndarray, y: np.ndarray, nx: int, ny: int) -> Tuple[float, List[float]]:
    """Mean over lattice points and frames 2..N of CRB(|d_f(x)|^2) in px^2."""
    cov = np.linalg.inv(I)
    nth = Bs.shape[2]
    S = spatial_S(x, y, nx, ny)
    per_frame: List[float] = []
    for B in Bs[1:]:
        J = S.T @ B
        vx = np.einsum("pi,ij,pj->p", J, cov[:nth, :nth], J)
        vy = np.einsum("pi,ij,pj->p", J, cov[nth:, nth:], J)
        per_frame.append(float((vx + vy).mean()))
    return float(np.mean(per_frame)), per_frame


def grad_fd8(img: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    from scipy.ndimage import correlate1d

    gx = correlate1d(img, FD8, axis=1, mode="nearest")
    gy = correlate1d(img, FD8, axis=0, mode="nearest")
    gx[:, :4] = np.gradient(img, axis=1)[:, :4]
    gx[:, -4:] = np.gradient(img, axis=1)[:, -4:]
    gy[:4] = np.gradient(img, axis=0)[:4]
    gy[-4:] = np.gradient(img, axis=0)[-4:]
    return gx, gy


def poisson_fisher_moments_from_unit_scene(
    unit_expectation_f0: np.ndarray, dose: float, nx: int, ny: int
) -> np.ndarray:
    """Fisher moments M for a Poisson counting movie with unit-dose frame 0 expectation `1 + s(q)`.

    Invariant to positive affine gain `scale` and pedestal offset because (scale*dose)^2 / (scale^2*dose*e) = dose / e.
    """
    e = np.asarray(unit_expectation_f0, dtype=np.float64)
    gx, gy = grad_fd8(e)
    w = float(dose) / np.maximum(e, 1e-12)
    return fisher_moments(w * gx * gx, w * gx * gy, w * gy * gy, nx, ny)


def compute_poisson_crb_spec(
    unit_expectation_f0: np.ndarray,
    dose: float,
    nx: int,
    ny: int,
    n_frames: int,
    x: np.ndarray,
    y: np.ndarray,
    moments: Optional[np.ndarray] = None,
) -> Dict[str, object]:
    """Compute CRB (px^2) for a movie's lattice (frames 2..N in frame-0 gauge)."""
    M = moments if moments is not None else poisson_fisher_moments_from_unit_scene(unit_expectation_f0, dose, nx, ny)
    I, Bs = model_fisher(M, n_frames, template_known=False)
    crb_px2, per_frame = field_crb(I, Bs, x, y, nx, ny)
    G = M[:, :, 0, 0]
    rigid_crb_px2 = float(np.trace(2.0 * np.linalg.inv(G)))
    return {
        "crb_px2": crb_px2,
        "crb_rmse_px": float(np.sqrt(crb_px2)),
        "rigid_shift_crb_px2": rigid_crb_px2,
        "per_frame_px2": per_frame,
    }


def compute_eta(crb_px2: float, est_applied: np.ndarray, truth_applied: np.ndarray) -> Dict[str, float]:
    """CRB efficiency eta = CRB / MSE over frames 2..N in the frame-0 gauge."""
    rec = est_applied - est_applied[0:1]
    tru = truth_applied - truth_applied[0:1]
    err = (rec - tru)[1:]
    mse_px2 = float(np.mean(np.sum(err * err, axis=-1)))
    eta = float(crb_px2 / mse_px2) if mse_px2 > 0.0 else None
    return {
        "crb_px2": float(crb_px2),
        "mse_px2": mse_px2,
        "rmse_px": float(np.sqrt(mse_px2)),
        "crb_rmse_px": float(np.sqrt(crb_px2)),
        "eta": eta,
    }
