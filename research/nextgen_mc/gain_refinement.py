"""Leave-one-movie-out empirical-Bayes residual gain refinement wrapper.

Reuses tools/refine_gain.py (PR #315) directly so no movie's own data ever
informs its refined gain reference.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np

from tools.refine_gain import (
    ORIENT,
    evaluate_gains,
    movie_sum,
    orientation_check,
    read_mrc as rg_read_mrc,
    refine_gain_from_training,
    write_gain_like,
)


def compute_movie_sums(
    movie_paths: Sequence[Path],
    gain_path: Path,
    sums_dir: Path,
) -> Tuple[List[str], List[np.ndarray]]:
    """Compute or load cached per-movie float64 raw count sums in gain coordinates."""
    sums_dir = Path(sums_dir)
    sums_dir.mkdir(parents=True, exist_ok=True)
    gain = rg_read_mrc(gain_path)[0][0]
    names: List[str] = []
    raw_sums: List[np.ndarray] = []

    for mp in movie_paths:
        mp = Path(mp)
        name = mp.stem
        npy_path = sums_dir / f"{name}.npy"
        if npy_path.exists():
            arr = np.load(npy_path).astype(np.float64)
        else:
            s, orient, _ = movie_sum(mp)
            var = orientation_check(s, gain)
            best = min(var, key=var.get)
            if best != orient:
                raise RuntimeError(
                    f"{mp}: expected orientation {orient} but gain-corrected "
                    f"variance is minimized by {best}: {var}"
                )
            arr = ORIENT[orient](s).astype(np.float64)
            np.save(npy_path, arr.astype(np.float32))
        names.append(name)
        raw_sums.append(arr)
    return names, raw_sums


def build_loo_refined_gains(
    movie_paths: Sequence[Path],
    gain_path: Path,
    out_dir: Path,
    sums_dir: Path | None = None,
    sigma: float = 32.0,
    nbins: int = 64,
    axis_wiener: bool = True,
    defect_mask: bool = True,
    z_gate: float = 4.0,
    z_defect: float = 6.5,
) -> Tuple[Dict[str, Path], Dict[str, object]]:
    """Build strictly leave-one-movie-out refined gain MRCs using tools/refine_gain.py.

    Returns:
        (gain_map, report) where gain_map maps movie stem -> gain_loo_<stem>.mrc path.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if sums_dir is None:
        sums_dir = out_dir / "sums"

    gain3, header = rg_read_mrc(gain_path)
    gain = gain3[0]
    names, raw_sums = compute_movie_sums(movie_paths, gain_path, sums_dir)
    n = len(names)
    if n < 3:
        raise ValueError(f"LOO gain refinement requires at least 3 movies, got {n}")

    gain_map: Dict[str, Path] = {}
    folds_info: Dict[str, object] = {}
    for held in range(n):
        train = [j for j in range(n) if j != held]
        g_ref, info = refine_gain_from_training(
            raw_sums=raw_sums,
            gain=gain,
            train_idx=train,
            sigma=sigma,
            nbins=nbins,
            shrink=True,
            axis_wiener=axis_wiener,
            defect_mask=defect_mask,
            z_gate=z_gate,
            z_defect=z_defect,
        )
        fn = out_dir / f"gain_loo_{names[held]}.mrc"
        write_gain_like(fn, header, g_ref)
        gain_map[names[held]] = fn
        folds_info[names[held]] = {
            "gain_file": str(fn),
            "n_train": info["n_train"],
            "n_defect_zero": info["n_defect_zero"],
            "n_defect_outlier": info["n_defect_outlier"],
            "estimated_fp_power_removed_frac": info["estimated_fp_power_removed_frac"],
            "exact_identity": info["exact_identity"],
        }

    # Unbiased disjoint 2-fold CV summary
    cv_folds = []
    for tr, te in (
        (list(range(0, n, 2)), list(range(1, n, 2))),
        (list(range(1, n, 2)), list(range(0, n, 2))),
    ):
        g_fold, _ = refine_gain_from_training(
            raw_sums, gain, tr,
            sigma=sigma, nbins=nbins, shrink=True,
            axis_wiener=axis_wiener, defect_mask=defect_mask,
            z_gate=z_gate, z_defect=z_defect,
        )
        cv_folds.append(
            evaluate_gains([raw_sums[i] for i in te], gain, [g_fold] * len(te), sigma=sigma)
        )
    report: Dict[str, object] = {
        "n_movies": n,
        "base_gain": str(gain_path),
        "cv_2fold": {
            "fp_power_ratio_all": float(np.mean([e["fp_power_ratio_all"] for e in cv_folds])),
            "fp_power_ratio_clean": float(np.mean([e["fp_power_ratio_clean"] for e in cv_folds])),
            "col_stripe_ratio": float(np.mean([e["col_stripe_ratio"] for e in cv_folds])),
            "row_stripe_ratio": float(np.mean([e["row_stripe_ratio"] for e in cv_folds])),
            "total_var_delta": float(np.mean([e["total_var_delta"] for e in cv_folds])),
        },
        "folds": folds_info,
    }
    (out_dir / "loo_gain_report.json").write_text(json.dumps(report, indent=2) + "\n")
    return gain_map, report
