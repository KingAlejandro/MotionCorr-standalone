#!/usr/bin/env python3
"""Engine-agnostic output adapters for the known-motion truth benchmark.

Contract:
  Every adapter takes an arm's per-movie output directory and returns a dict with:
    - field_applied_px: float64 array of shape (n_frames, n_lattice, 2) in unbinned pixels,
      using MotionCorr's applied-field convention (-injected_motion).
    - sum_mrc_path: Optional[Path] to a 2D float32 MRC non-dose-weighted sum.
    - exit_code: Optional[int] from RUN.json (if present).
    - wall_sec: Optional[float] from RUN.json (if present).
    - extra: dict of provenance/metadata fields.

Supported formats:
  - ``motion_star``: MotionCorr per-micrograph motion STAR (+ non-DW .mrc). Used by v1,
    v1_cubic, v2cpp, and any future engine emitting MotionCorr STAR.
  - ``field_npz``: generic engine-agnostic bundle ``field.npz`` with keys:
      * ``field_applied_px``: float64 [frames, lattice, 2]
      * ``x``: float64 [lattice]
      * ``y``: float64 [lattice]
    and optional ``sum.mrc``. Used by nextgen and any non-STAR engine.
  - ``truth``: oracle arm returning exact ``-displacement(recipe, f, x, y)``.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from motion_field import read_motion_star, read_mrc  # noqa: E402
from .motion_specs import displacement  # noqa: E402


@dataclass
class AdapterOutput:
    field_applied_px: np.ndarray
    sum_mrc_path: Optional[Path]
    exit_code: Optional[int]
    wall_sec: Optional[float]
    compute_sec: Optional[float]
    extra: Dict[str, object]


def _read_run_json(arm_movie_dir: Path) -> Dict[str, object]:
    p = arm_movie_dir / "RUN.json"
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return {}
    return {}


def _find_nodw_mrc(arm_movie_dir: Path) -> Optional[Path]:
    for cand in (arm_movie_dir / "sum.mrc", arm_movie_dir / "movie.mrc"):
        if cand.exists():
            return cand
    mrcs = sorted(
        p for p in arm_movie_dir.glob("*.mrc")
        if not p.name.endswith("_DW.mrc")
        and not p.name.endswith("_coverage.mrc")
        and not p.name.endswith("_Bmot.mrc")
    )
    return mrcs[0] if mrcs else None


def _find_motion_star(arm_movie_dir: Path) -> Optional[Path]:
    stars = sorted(p for p in arm_movie_dir.glob("*.star") if p.name != "corrected_micrographs.star")
    if stars:
        return stars[0]
    # Also allow MotionCorr nested output subdirs (output/<stem>.star)
    stars = sorted(
        p for p in arm_movie_dir.rglob("*.star")
        if p.name != "corrected_micrographs.star" and p.name != "input.star"
    )
    return stars[0] if stars else None


def load_motion_star_arm(
    arm_movie_dir: Path,
    x: np.ndarray,
    y: np.ndarray,
    n_frames: int,
    nx: int,
    ny: int,
) -> AdapterOutput:
    run = _read_run_json(arm_movie_dir)
    exit_code = run.get("exit_code")
    wall_sec = run.get("wall_sec")
    compute_sec = run.get("compute_sec", wall_sec)
    star_path = _find_motion_star(arm_movie_dir)
    if star_path is None:
        return AdapterOutput(
            field_applied_px=np.full((n_frames, len(x), 2), np.nan, dtype=np.float64),
            sum_mrc_path=None,
            exit_code=exit_code if exit_code is not None else -1,
            wall_sec=wall_sec,
            compute_sec=compute_sec,
            extra={"error": f"missing motion STAR in {arm_movie_dir}", "run": run},
        )
    st = read_motion_star(star_path)
    if st.n_frames != n_frames or st.nx != nx or st.ny != ny:
        raise ValueError(
            f"{star_path}: geometry mismatch ({st.nx}x{st.ny}x{st.n_frames}) vs expected ({nx}x{ny}x{n_frames})"
        )
    if st.binning != 1.0:
        raise ValueError(f"{star_path}: expected bin_factor=1, got {st.binning}")
    frames = np.arange(1, n_frames + 1)
    fld = st.field(frames, x, y)
    sum_mrc = _find_nodw_mrc(arm_movie_dir)
    if sum_mrc is None and star_path.parent != arm_movie_dir:
        sum_mrc = _find_nodw_mrc(star_path.parent)
    return AdapterOutput(
        field_applied_px=fld,
        sum_mrc_path=sum_mrc,
        exit_code=exit_code if exit_code is not None else 0,
        wall_sec=wall_sec,
        compute_sec=compute_sec,
        extra={"star_path": str(star_path), "motion_model_version": st.motion_model_version, "run": run},
    )


def load_field_npz_arm(
    arm_movie_dir: Path,
    x: np.ndarray,
    y: np.ndarray,
    n_frames: int,
) -> AdapterOutput:
    run = _read_run_json(arm_movie_dir)
    exit_code = run.get("exit_code")
    wall_sec = run.get("wall_sec")
    compute_sec = run.get("compute_sec", wall_sec)
    npz_path = arm_movie_dir / "field.npz"
    if not npz_path.exists():
        return AdapterOutput(
            field_applied_px=np.full((n_frames, len(x), 2), np.nan, dtype=np.float64),
            sum_mrc_path=None,
            exit_code=exit_code if exit_code is not None else -1,
            wall_sec=wall_sec,
            compute_sec=compute_sec,
            extra={"error": f"missing field.npz in {arm_movie_dir}", "run": run},
        )
    data = np.load(npz_path, allow_pickle=False)
    fld = np.asarray(data["field_applied_px"], dtype=np.float64)
    if fld.shape != (n_frames, len(x), 2):
        raise ValueError(f"{npz_path}: field shape {fld.shape} != {(n_frames, len(x), 2)}")
    if "x" in data and "y" in data:
        if not (np.allclose(data["x"], x, atol=1e-6, rtol=0) and np.allclose(data["y"], y, atol=1e-6, rtol=0)):
            raise ValueError(f"{npz_path}: lattice coordinates do not match manifest lattice")
    sum_mrc = _find_nodw_mrc(arm_movie_dir)
    return AdapterOutput(
        field_applied_px=fld,
        sum_mrc_path=sum_mrc,
        exit_code=exit_code if exit_code is not None else 0,
        wall_sec=wall_sec,
        compute_sec=compute_sec,
        extra={"npz_path": str(npz_path), "run": run},
    )


def load_truth_arm(recipe: dict, x: np.ndarray, y: np.ndarray) -> AdapterOutput:
    fld = -np.stack([displacement(recipe, f, x, y) for f in range(int(recipe["frames"]))], axis=0)
    return AdapterOutput(
        field_applied_px=fld,
        sum_mrc_path=None,
        exit_code=0,
        wall_sec=0.0,
        compute_sec=0.0,
        extra={"oracle": True},
    )


def load_arm_output(
    fmt: str,
    arm_movie_dir: Optional[Path],
    recipe: dict,
    x: np.ndarray,
    y: np.ndarray,
) -> AdapterOutput:
    if fmt == "truth":
        return load_truth_arm(recipe, x, y)
    if arm_movie_dir is None:
        raise ValueError(f"arm_movie_dir required for format={fmt!r}")
    if fmt == "motion_star":
        return load_motion_star_arm(arm_movie_dir, x, y, int(recipe["frames"]), int(recipe["nx"]), int(recipe["ny"]))
    if fmt == "field_npz":
        return load_field_npz_arm(arm_movie_dir, x, y, int(recipe["frames"]))
    raise ValueError(f"Unsupported adapter format: {fmt!r}")


def read_sum_2d(path: Path) -> np.ndarray:
    data, _ = read_mrc(path)
    if data.shape[0] != 1:
        raise ValueError(f"{path}: expected 2D sum MRC (nz=1), got shape {data.shape}")
    return data[0]
