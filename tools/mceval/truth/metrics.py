#!/usr/bin/env python3
"""Metrics for the engine-agnostic known-motion truth benchmark.

Definitions:
  Given estimated applied field E(f, p, 2) and true applied field T(f, p, 2) in unbinned
  pixels on a fixed interior lattice (F frames, P positions), let e = E - T and let w_f be
  normalized per-frame dose weights (sum w_f = 1):

  (a) Relative (sharpness) error — gauge-invariant:
        r(f, p) = e(f, p) - sum_{f'} w_{f'} e(f', p)
        Report RMS, P95, max of ||r||_2 in Å (and px).
        Equivalent motion B-factor:
          B_mot = 8 * pi^2 * <|r_A|^2> / 2 = 4 * pi^2 * mean(||r_A||_2^2)  [Å²]
        (per-axis Gaussian envelope exp(-B_mot / (4 d^2))).

  (b) Absolute (registration) error — two gauges, reported separately:
        frame0:   e_f0(f, p) = (E(f, p) - E(0, p)) - (T(f, p) - T(0, p))
        centroid: e_c(f, p)  = (E(f, p) - bar_E)   - (T(f, p) - bar_T)
                  where bar_X = sum_{f,p} w_f X(f, p) / P is the global spatio-temporal mean.
        Note: a constant per-position offset c(p) (with non-zero variation across p) leaves
        metric (a) identically unchanged while changing both frame0 and centroid in (b).

  (c) Spectral transfer (via tools/check_realistic_image.py bands [0.01,0.04..0.12,0.16] cyc/px):
        T_inband, T_hi (band [0.12, 0.16]), FRC_inband, border_rel_rms.

  (d) CRB efficiency eta = CRB / MSE (frame-0 gauge, frames 2..N) where a model-matched bound
        applies (in-model polynomial classes without unmodeled defects).

  (e) Failure classification:
        - crash / nonzero exit code
        - missing output or non-finite field value (NaN / Inf)
        - captured global drift wrong by > 1.0 px (max_f ||global_est_f0(f) - global_truth_f0(f)||_2 > 1.0)
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import check_realistic_image as img_eval  # noqa: E402
from .crb import compute_eta  # noqa: E402

DRIFT_FAILURE_THRESHOLD_PX = 1.0
LATTICE_N = 129
LATTICE_MARGIN = 32


def interior_lattice(nx: int, ny: int, n: int = LATTICE_N, margin: int = LATTICE_MARGIN):
    """Fixed interior spatial lattice matching tools/check_realistic_motion.py."""
    xs = np.linspace(float(margin), float(nx - 1 - margin), n)
    ys = np.linspace(float(margin), float(ny - 1 - margin), n)
    gx, gy = np.meshgrid(xs, ys, indexing="xy")
    return gx.ravel(), gy.ravel()


def _vec_stats(err_px: np.ndarray, pixel_size: float) -> Dict[str, float]:
    mag_px = np.hypot(err_px[..., 0], err_px[..., 1]).ravel()
    rms_px = float(np.sqrt(np.mean(mag_px * mag_px)))
    p95_px = float(np.percentile(mag_px, 95.0))
    max_px = float(np.max(mag_px))
    return {
        "rms_px": rms_px,
        "p95_px": p95_px,
        "max_px": max_px,
        "rms_A": rms_px * float(pixel_size),
        "p95_A": p95_px * float(pixel_size),
        "max_A": max_px * float(pixel_size),
    }


def normalized_dose_weights(n_frames: int, frame_doses: Optional[np.ndarray] = None) -> np.ndarray:
    if frame_doses is None:
        return np.full(n_frames, 1.0 / float(n_frames), dtype=np.float64)
    w = np.asarray(frame_doses, dtype=np.float64)
    if w.shape != (n_frames,) or not np.all(np.isfinite(w)) or np.any(w < 0) or float(w.sum()) <= 0:
        raise ValueError("Invalid frame_doses for dose-weighted gauge")
    return w / float(w.sum())


def field_metrics(
    est_applied_px: np.ndarray,
    truth_applied_px: np.ndarray,
    pixel_size: float,
    frame_doses: Optional[np.ndarray] = None,
    crb_px2: Optional[float] = None,
    crb_reason: Optional[str] = None,
    exit_code: Optional[int] = 0,
) -> Dict[str, object]:
    """Compute metrics (a), (b), (d), and (e) for one movie + arm."""
    est = np.asarray(est_applied_px, dtype=np.float64)
    tru = np.asarray(truth_applied_px, dtype=np.float64)
    if est.shape != tru.shape or est.ndim != 3 or est.shape[-1] != 2:
        raise ValueError(f"Field shape mismatch: est={est.shape}, truth={tru.shape}")

    reasons: List[str] = []
    if exit_code is not None and int(exit_code) != 0:
        reasons.append(f"exit_code={exit_code}")

    if not np.all(np.isfinite(est)):
        reasons.append("nonfinite_field")
        return {
            "failed": True,
            "failure_reasons": reasons,
            "relative": None,
            "b_mot_A2": None,
            "absolute_frame0": None,
            "absolute_centroid": None,
            "global_drift_err_px": None,
            "crb": {"applicable": crb_px2 is not None, "reason": crb_reason},
        }

    n_frames = est.shape[0]
    w = normalized_dose_weights(n_frames, frame_doses)[:, None, None]

    # (a) Relative (sharpness) error: subtract per-position dose-weighted frame mean of e = E - T.
    err = est - tru
    mean_per_pos = np.sum(w * err, axis=0, keepdims=True)
    rel = err - mean_per_pos
    rel_stats = _vec_stats(rel, pixel_size)
    # B_mot = 8 * pi^2 * <|r_A|^2> / 2 = 4 * pi^2 * rms_A^2
    b_mot_a2 = float(4.0 * math.pi * math.pi * rel_stats["rms_A"] * rel_stats["rms_A"])

    # (b) Absolute (registration) error in frame-0 gauge and global centroid gauge.
    est_f0 = est - est[0:1]
    tru_f0 = tru - tru[0:1]
    abs_f0 = _vec_stats(est_f0 - tru_f0, pixel_size)

    est_bar = np.sum(w * est, axis=0, keepdims=True).mean(axis=1, keepdims=True)
    tru_bar = np.sum(w * tru, axis=0, keepdims=True).mean(axis=1, keepdims=True)
    abs_centroid = _vec_stats((est - est_bar) - (tru - tru_bar), pixel_size)

    # (e) Global captured drift error (frame-0 gauge, spatial mean across lattice).
    g_est = est_f0.mean(axis=1)
    g_tru = tru_f0.mean(axis=1)
    g_err_mag = np.hypot(g_est[:, 0] - g_tru[:, 0], g_est[:, 1] - g_tru[:, 1])
    g_err_max = float(np.max(g_err_mag))
    g_err_rms = float(np.sqrt(np.mean(g_err_mag * g_err_mag)))
    if g_err_max > DRIFT_FAILURE_THRESHOLD_PX:
        reasons.append(f"drift_err_max_px={g_err_max:.4f}>{DRIFT_FAILURE_THRESHOLD_PX}")

    # (d) CRB efficiency where applicable.
    if crb_px2 is not None:
        eta_info = compute_eta(crb_px2, est, tru)
        crb_block = {
            "applicable": True,
            "reason": crb_reason or "in-model polynomial with Poisson counting noise",
            "crb_px2": eta_info["crb_px2"],
            "crb_rmse_A": float(eta_info["crb_rmse_px"] * pixel_size),
            "mse_px2": eta_info["mse_px2"],
            "rmse_A": float(eta_info["rmse_px"] * pixel_size),
            "eta": eta_info["eta"],
        }
    else:
        crb_block = {
            "applicable": False,
            "reason": crb_reason or "no model-matched CRB applies",
            "eta": None,
        }

    return {
        "failed": bool(reasons),
        "failure_reasons": reasons,
        "relative": rel_stats,
        "b_mot_A2": b_mot_a2,
        "absolute_frame0": abs_f0,
        "absolute_centroid": abs_centroid,
        "global_drift_err_px": {"max_px": g_err_max, "rms_px": g_err_rms},
        "crb": crb_block,
    }


def transfer_metrics(recipe: dict, sum_image_2d: np.ndarray, truth_scene_2d: np.ndarray) -> Dict[str, object]:
    """(c) Spectral transfer metrics reusing tools/check_realistic_image.py bands."""
    res = img_eval.evaluate_sum(recipe, sum_image_2d, truth_scene_2d)
    bands = res["interior"]["bands"]
    t_hi = None
    frc_hi = None
    for b in bands:
        if abs(b["band"][0] - 0.12) < 1e-9 and abs(b["band"][1] - 0.16) < 1e-9:
            t_hi = float(b["transfer"])
            frc_hi = float(b["frc"])
    return {
        "transfer_inband": float(res["interior"]["transfer_inband"]),
        "transfer_hi": t_hi,
        "frc_inband": float(res["interior"]["frc_inband"]),
        "frc_hi": frc_hi,
        "relrmse_inband": float(res["interior"]["relrmse_inband"]),
        "border_rel_rms": float(res["border"]["border_rel_rms"]),
        "interior_rel_rms": float(res["border"]["interior_rel_rms"]),
        "bands": bands,
    }
