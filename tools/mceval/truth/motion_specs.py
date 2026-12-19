#!/usr/bin/env python3
"""Motion models, continuous scene synthesis, detector defects, and MRC/STAR I/O.

Extends test-data/generate_realistic_motion.py with:
- exp_r3_doming (exponential early jump + radial r^3 doming + swirl, matching PR #317)
- large_drift (end-to-end global drift > 50 px, exceeding MotionCorr's default search range)
- K2-like detector defects: static multiplicative gain error, exact-zero dead pixels (~0.02%),
  and static hot pixels.
- Automatic synthesis halo sizing so large displacements never clip.
"""
from __future__ import annotations

import hashlib
import json
import platform
import struct
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "test-data"))

import generate_realistic_motion as rm_gen  # noqa: E402
from generate_known_motion_fixture import STAR_TEMPLATE  # noqa: E402

SCHEMA = "mceval-truth-movie/1"
PIXEL_SIZE = 0.885
VOLTAGE = 300.0

# Tutorial geometry: fits 36 movies in ~42 GiB on scratch (under the 50 GB budget).
TUTORIAL_NX = 3838
TUTORIAL_NY = 3710
TUTORIAL_FRAMES = 24


def displacement(r: dict, f: int, x, y) -> np.ndarray:
    """Forward material displacement in px (NOT applied correction field).

    Returns array of shape (*broadcast(x, y).shape, 2).
    """
    motion = r.get("motion", "inmodel")
    control = r.get("control")
    if control in ("zero", "translation"):
        return rm_gen.displacement(r, f, x, y)
    if motion in ("inmodel", "outmodel"):
        return rm_gen.displacement(r, f, x, y)

    t = f / float(r["frames"] - 1)
    dose = f * float(r.get("motion_dose", r["dose"]))
    x, y = np.broadcast_arrays(np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64))
    u = x / float(r["nx"]) - 0.5
    v = y / float(r["ny"]) - 0.5

    if motion == "exp_r3_doming":
        g = np.array(
            [
                9.5 * (-np.expm1(-dose / 0.8)) + 3.5 * t,
                -6.5 * (-np.expm1(-dose / 1.2)) - 2.5 * t,
            ],
            dtype=np.float64,
        )
        r2 = u * u + v * v
        dome_t = (-np.expm1(-dose / 2.5)) + 0.35 * t
        lx = (18.0 * r2 * u - 4.5 * r2 * v + 2.0 * u) * dome_t
        ly = (18.0 * r2 * v + 4.5 * r2 * u - 1.8 * v) * dome_t
        return np.stack((lx + g[0], ly + g[1]), axis=-1)

    if motion == "large_drift":
        # End-to-end global shift ~ (62, -48) px -> |g| ~ 78.4 px (> 50 px).
        # Total path length > 80 px, stressing coarse capture beyond default search windows.
        gx = 24.0 * (-np.expm1(-t / 0.12)) + 38.0 * t
        gy = -18.0 * (-np.expm1(-t / 0.15)) - 30.0 * t
        lx = (3.0 * u - 2.0 * v + 4.0 * (u * u - 1.0 / 12.0) + 2.0 * u * v) * (t + 0.3 * t * t - 0.3 * t**3)
        ly = (-2.0 * u - 3.0 * v + 3.0 * (v * v - 1.0 / 12.0) - u * v) * (t - 0.2 * t * t + 0.2 * t**3)
        return np.stack((lx + gx, ly + gy), axis=-1)

    raise ValueError(f"Unsupported motion type: {motion!r}")


def max_displacement_px(r: dict) -> float:
    """Upper bound on |displacement| over all frames and the four corners + center."""
    xs = np.array([0.0, r["nx"] - 1.0, 0.0, r["nx"] - 1.0, r["nx"] / 2.0])
    ys = np.array([0.0, 0.0, r["ny"] - 1.0, r["ny"] - 1.0, r["ny"] / 2.0])
    mx = 0.0
    for f in range(r["frames"]):
        d = displacement(r, f, xs, ys)
        mx = max(mx, float(np.max(np.abs(d))))
    return mx


def inverse(r: dict, f: int, x, y) -> Tuple[np.ndarray, np.ndarray]:
    """Fixed-point contraction inverse verified by forward closure."""
    x, y = np.broadcast_arrays(np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64))
    qx, qy = x.copy(), y.copy()
    for _ in range(40):
        d = displacement(r, f, qx, qy)
        ax, ay = x - d[..., 0], y - d[..., 1]
        if max(float(np.max(np.abs(ax - qx))), float(np.max(np.abs(ay - qy)))) < 2e-10:
            qx, qy = ax, ay
            break
        qx, qy = ax, ay
    d = displacement(r, f, qx, qy)
    err = max(float(np.max(np.abs(qx + d[..., 0] - x))), float(np.max(np.abs(qy + d[..., 1] - y))))
    if err > 1e-7:
        raise ValueError(f"Inverse closure failed for motion={r.get('motion')} f={f}: {err}")
    return qx, qy


def scene_margin(r: dict) -> int:
    if r.get("margin") is not None:
        return int(r["margin"])
    # Ensure at least 32 px (matching generate_realistic_motion.py) and enough halo for drift.
    return max(32, int(np.ceil(max_displacement_px(r) + 20.0)))


def scene_key(r: dict) -> dict:
    """Parameters that determine the synthetic 2D scene; identifies a cached truth scene."""
    return {
        "scene_seed": int(r["scene_seed"]),
        "nx": int(r["nx"]),
        "ny": int(r["ny"]),
        "margin": int(scene_margin(r)),
        "oversample": int(r["oversample"]),
        "texture_rms": float(r["texture_rms"]),
    }


def make_scene(r: dict) -> Tuple[np.ndarray, int]:
    """Continuous 2x-oversampled cubic B-spline scene.

    Uses rfftfreq on the rfft2 x-axis so the envelope always matches the spectrum shape.
    """
    from scipy.ndimage import spline_filter

    margin = scene_margin(r)
    s = int(r["oversample"])
    ny, nx = (int(r["ny"]) + 2 * margin) * s, (int(r["nx"]) + 2 * margin) * s
    rng = np.random.Generator(np.random.PCG64(int(r["scene_seed"])))
    a = rng.standard_normal((ny, nx), dtype=np.float32)
    spec = np.fft.rfft2(a)
    del a
    fy = np.fft.fftfreq(ny, d=1.0 / s)[:, None]
    fx = np.fft.rfftfreq(nx, d=1.0 / s)[None, :]
    k2 = fx * fx + fy * fy
    envelope = np.exp(-k2 / (2.0 * 0.055**2)) * (1.0 - np.exp(-k2 / (2.0 * 0.007**2)))
    envelope[k2 > 0.16**2] = 0.0
    spec *= envelope
    del envelope, k2
    a = np.fft.irfft2(spec, s=(ny, nx)).astype(np.float32)
    del spec
    a -= a.mean(dtype=np.float64)
    a *= float(r["texture_rms"]) / a.std(dtype=np.float64)
    if np.max(np.abs(a)) >= 0.8:
        raise ValueError("nonpositive counting intensity")
    return spline_filter(a, order=3, output=np.float32, mode="mirror"), margin


def truth_scene_2d(r: dict, coeff: Optional[np.ndarray] = None, margin: Optional[int] = None) -> np.ndarray:
    """Noise-free scene s(q) on the detector grid of frame 0."""
    from scipy.ndimage import map_coordinates

    if coeff is None or margin is None:
        coeff, margin = make_scene(r)
    s = int(r["oversample"])
    out = np.empty((r["ny"], r["nx"]), np.float32)
    for y0 in range(0, r["ny"], 256):
        y, x = np.mgrid[y0 : min(y0 + 256, r["ny"]), : r["nx"]].astype(float)
        out[y0 : y0 + len(y)] = map_coordinates(
            coeff, [(y + margin) * s, (x + margin) * s], order=3, prefilter=False, mode="mirror"
        )
    return out


def build_expectation(r: dict, out_npy: Path, coeff: Optional[np.ndarray] = None, margin: Optional[int] = None) -> dict:
    """Compute noise-free unit-dose expectation stack (F, H, W) float32."""
    from scipy.ndimage import map_coordinates

    if coeff is None or margin is None:
        coeff, margin = make_scene(r)
    s = int(r["oversample"])
    out_npy.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_npy.with_suffix(".tmp.npy")
    movie = np.lib.format.open_memmap(tmp, mode="w+", dtype="<f4", shape=(r["frames"], r["ny"], r["nx"]))
    closure = 0.0
    for f in range(r["frames"]):
        for y0 in range(0, r["ny"], 64):
            y, x = np.mgrid[y0 : min(y0 + 64, r["ny"]), : r["nx"]].astype(float)
            qx, qy = inverse(r, f, x, y)
            d = displacement(r, f, qx, qy)
            closure = max(
                closure,
                float(np.max(np.abs(qx + d[..., 0] - x))),
                float(np.max(np.abs(qy + d[..., 1] - y))),
            )
            if (
                min(float(qx.min()), float(qy.min())) < -margin + 2
                or float(qx.max()) >= r["nx"] + margin - 2
                or float(qy.max()) >= r["ny"] + margin - 2
            ):
                raise ValueError(f"Synthesis halo exhausted (margin={margin}) at f={f}")
            movie[f, y0 : y0 + len(y)] = 1.0 + map_coordinates(
                coeff, [(qy + margin) * s, (qx + margin) * s], order=3, prefilter=False, mode="mirror"
            )
        movie.flush()
    del movie
    tmp.replace(out_npy)
    return dict(forward_inverse_max_px=closure, margin=margin, expectation_sha256=digest(out_npy))


def make_defect_maps(r: dict) -> Dict[str, object]:
    """Deterministic static detector-coordinate K2-like defect maps.

    Returns dict containing optional arrays/indices:
      - gain_map: (ny, nx) float32 multiplicative residual gain error (mean ~1.0)
      - dead_yx: (M, 2) int32 coordinates of exact-zero dead pixels (~0.02%)
      - hot_yx: (K, 2) int32 coordinates of static hot pixels (~0.005%)
      - hot_val: float hot-pixel value in final detector units
    """
    defects = r.get("defects") or {}
    if not defects:
        return {}
    ny, nx = int(r["ny"]), int(r["nx"])
    seed = int(r["noise_seed"]) + 700001
    rng = np.random.Generator(np.random.PCG64(seed))
    out: Dict[str, object] = {}

    if defects.get("gain_error"):
        sigma_px = float(defects.get("gain_sigma_px", 0.05))
        sigma_col = float(defects.get("gain_sigma_col", 0.02))
        sigma_row = float(defects.get("gain_sigma_row", 0.01))
        g_px = rng.normal(0.0, sigma_px, (ny, nx))
        g_col = rng.normal(0.0, sigma_col, (1, nx))
        g_row = rng.normal(0.0, sigma_row, (ny, 1))
        g = np.clip(1.0 + g_px + g_col + g_row, 0.5, 1.5).astype(np.float32)
        out["gain_map"] = g

    if defects.get("dead_fraction", 0.0) > 0.0:
        frac = float(defects["dead_fraction"])
        n_dead = int(round(frac * ny * nx))
        # Avoid outer 4-pixel border so neighbor median checks are clean.
        flat_idx = rng.choice((ny - 8) * (nx - 8), size=n_dead, replace=False)
        dy = (flat_idx // (nx - 8) + 4).astype(np.int32)
        dx = (flat_idx % (nx - 8) + 4).astype(np.int32)
        out["dead_yx"] = np.stack((dy, dx), axis=-1)

    if defects.get("hot_fraction", 0.0) > 0.0:
        frac = float(defects["hot_fraction"])
        n_hot = int(round(frac * ny * nx))
        flat_idx = rng.choice((ny - 8) * (nx - 8), size=n_hot, replace=False)
        hy = (flat_idx // (nx - 8) + 4).astype(np.int32)
        hx = (flat_idx % (nx - 8) + 4).astype(np.int32)
        # Ensure hot and dead pixels don't collide.
        if "dead_yx" in out:
            dead_set = set(map(tuple, out["dead_yx"].tolist()))
            keep = [(int(y), int(x)) for y, x in zip(hy, hx) if (int(y), int(x)) not in dead_set]
            out["hot_yx"] = np.asarray(keep, dtype=np.int32)
        else:
            out["hot_yx"] = np.stack((hy, hx), axis=-1)
        # Hot value: well above Poisson mean + shot-noise std.
        dose = float(r["dose"])
        scale = float(r["scale"])
        ped = float(r["pedestal"])
        out["hot_val"] = float(ped + scale * 40.0 * np.sqrt(dose))

    return out


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(8 << 20), b""):
            h.update(block)
    return h.hexdigest()


def mrc_header(r: dict, lo: float, hi: float, mean: float, rms: float) -> bytearray:
    h = bytearray(1024)
    nx, ny, nz = int(r["nx"]), int(r["ny"]), int(r["frames"])
    apix = float(r["pixel_size"])
    struct.pack_into("<4i", h, 0, nx, ny, nz, 2)
    struct.pack_into("<3i", h, 28, nx, ny, nz)
    struct.pack_into("<3f", h, 40, nx * apix, ny * apix, nz * apix)
    struct.pack_into("<3f", h, 52, 90.0, 90.0, 90.0)
    struct.pack_into("<3i", h, 64, 1, 2, 3)
    struct.pack_into("<3f", h, 76, lo, hi, mean)
    h[208:212] = b"MAP "
    h[212:216] = bytes((68, 65, 0, 0))
    struct.pack_into("<f", h, 216, rms)
    return h


def generate_movie(r: dict, exp_npy: Path, out_dir: Path) -> dict:
    """Materialize one Poisson counting-statistics MRC movie + input.star + RECEIPT.json."""
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    movie_path = out_dir / "movie.mrcs"
    star_path = out_dir / "input.star"
    receipt_path = out_dir / "RECEIPT.json"

    exp = np.load(exp_npy, mmap_mode="r", allow_pickle=False)
    if exp.shape != (r["frames"], r["ny"], r["nx"]):
        raise ValueError(f"Expectation shape {exp.shape} != {(r['frames'], r['ny'], r['nx'])}")

    defect_maps = make_defect_maps(r)
    gain_map = defect_maps.get("gain_map")
    dead_yx = defect_maps.get("dead_yx")
    hot_yx = defect_maps.get("hot_yx")
    hot_val = defect_maps.get("hot_val")

    rng = np.random.Generator(np.random.PCG64(int(r["noise_seed"])))
    dose = float(r["dose"])
    scale = float(r["scale"])
    ped = float(r["pedestal"])
    lo, hi, total, total2, n_pix = float("inf"), -float("inf"), 0.0, 0.0, 0

    with movie_path.open("wb") as fh:
        fh.write(bytes(1024))
        for frame in exp:
            if r.get("control") in ("zero", "translation") and not r.get("poisson_control", True):
                counts = frame.astype(np.float64) * dose
            else:
                counts = rng.poisson(frame.astype(np.float64) * dose)
            pixels = (ped + scale * (counts - dose)).astype("<f4")
            if gain_map is not None:
                pixels *= gain_map
            if dead_yx is not None and len(dead_yx) > 0:
                pixels[dead_yx[:, 0], dead_yx[:, 1]] = 0.0
            if hot_yx is not None and len(hot_yx) > 0:
                pixels[hot_yx[:, 0], hot_yx[:, 1]] = np.float32(hot_val)
            pixels.tofile(fh)
            lo = min(lo, float(pixels.min()))
            hi = max(hi, float(pixels.max()))
            total += float(pixels.sum(dtype=np.float64))
            total2 += float(np.square(pixels, dtype=np.float64).sum())
            n_pix += pixels.size
        mean = total / n_pix
        rms = float(np.sqrt(max(0.0, total2 / n_pix - mean * mean)))
        fh.seek(0)
        fh.write(mrc_header(r, lo, hi, mean, rms))

    star_path.write_text(
        STAR_TEMPLATE.format(pixel_size=float(r["pixel_size"]), voltage=float(r.get("voltage", VOLTAGE)), movie="movie.mrcs")
    )

    defect_summary = {}
    if gain_map is not None:
        defect_summary["gain_error"] = True
        defect_summary["gain_sigma_px"] = r["defects"].get("gain_sigma_px", 0.05)
        defect_summary["gain_sigma_col"] = r["defects"].get("gain_sigma_col", 0.02)
        defect_summary["gain_sigma_row"] = r["defects"].get("gain_sigma_row", 0.01)
    if dead_yx is not None:
        defect_summary["n_dead_pixels"] = int(len(dead_yx))
    if hot_yx is not None:
        defect_summary["n_hot_pixels"] = int(len(hot_yx))
        defect_summary["hot_val"] = float(hot_val)

    receipt = dict(
        schema=SCHEMA,
        recipe=r,
        files={"movie.mrcs": digest(movie_path), "input.star": digest(star_path)},
        movie_bytes=int(movie_path.stat().st_size),
        mean=mean,
        std=rms,
        min=lo,
        max=hi,
        defects_applied=defect_summary,
        numpy=np.__version__,
        python=platform.python_version(),
        seconds=time.time() - t0,
    )
    receipt_path.write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")
    return receipt
