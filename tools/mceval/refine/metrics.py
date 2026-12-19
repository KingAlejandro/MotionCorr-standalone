"""Pure metric and statistical helpers for FSC/SSNR/jackknife evaluation."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .common import DEFAULT_BAND_A, DEFAULT_FSC_FLOOR, FSC_BANDS_A, PROBE_RES_A

FSC_COL = "_rlnFourierShellCorrelationCorrected"
RES_COL = "_rlnAngstromResolution"
# Two-sided 95% Student-t critical values for common df (df = n - 1).
_T975 = {
    1: 12.7062, 2: 4.3027, 3: 3.1824, 4: 2.7764, 5: 2.5706,
    21: 2.0796, 22: 2.0739, 23: 2.0687,
}


def t_critical_975(df: int) -> float:
    if df in _T975:
        return _T975[df]
    if df > 23:
        return 1.96 + 2.4 / df
    raise ValueError(f"Unsupported degrees of freedom for t_critical_975: {df}")


def parse_postprocess_star(path: Path) -> Dict[str, Any]:
    """Parse data_general and data_fsc from a RELION postprocess.star file."""
    lines = path.read_text().splitlines()
    out: Dict[str, Any] = {"general": {}, "fsc": {}}
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s == "data_general":
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("data_"):
                fields = lines[i].split()
                if len(fields) == 2 and fields[0].startswith("_rln"):
                    out["general"][fields[0]] = fields[1]
                i += 1
            continue
        if s == "data_fsc":
            while i < len(lines) and lines[i].strip() != "loop_":
                i += 1
            i += 1
            cols: List[str] = []
            while i < len(lines) and lines[i].strip().startswith("_rln"):
                cols.append(lines[i].strip().split()[0])
                i += 1
            rows: List[List[float]] = []
            while i < len(lines):
                rs = lines[i].strip()
                if not rs or rs.startswith("data_"):
                    break
                rows.append([float(x) for x in rs.split()])
                i += 1
            if not cols or not rows:
                raise ValueError(f"Empty data_fsc block in {path}")
            arr = np.asarray(rows, dtype=np.float64)
            out["fsc"] = {c: arr[:, idx] for idx, c in enumerate(cols)}
            continue
        i += 1
    if not out["general"] or not out["fsc"]:
        raise ValueError(f"Missing data_general or data_fsc in {path}")
    return out


def ssnr_from_fsc(fsc: np.ndarray) -> np.ndarray:
    """Gold-standard half-map SSNR = 2 * FSC / (1 - FSC)."""
    clipped = np.clip(np.asarray(fsc, dtype=np.float64), -0.999, 0.999)
    return 2.0 * clipped / (1.0 - clipped)


def compute_rho(
    arm_pp: Dict[str, Any],
    ref_pp: Dict[str, Any],
    band_A: Tuple[float, float] = DEFAULT_BAND_A,
    fsc_floor: float = DEFAULT_FSC_FLOOR,
    col: str = FSC_COL,
    min_shells: int = 10,
) -> Optional[float]:
    """Median SSNR_arm / SSNR_ref over shells in band_A where ref FSC >= fsc_floor."""
    d_ref = np.asarray(ref_pp["fsc"][RES_COL], dtype=np.float64)
    f_ref = np.asarray(ref_pp["fsc"][col], dtype=np.float64)
    f_arm = np.asarray(arm_pp["fsc"][col], dtype=np.float64)
    if f_arm.shape != f_ref.shape:
        raise ValueError(f"FSC shell count mismatch: {f_arm.shape} vs {f_ref.shape}")
    low_A, high_A = band_A
    # Handle DC shell (inf or 0) safely: only include strictly finite positive d.
    valid = np.isfinite(d_ref) & (d_ref > 0) & (d_ref <= low_A) & (d_ref >= high_A) & (f_ref >= fsc_floor)
    if int(valid.sum()) < min_shells:
        return None
    s_ref = ssnr_from_fsc(f_ref[valid])
    s_arm = ssnr_from_fsc(f_arm[valid])
    return float(np.median(s_arm / s_ref))


def band_mean_fsc(
    pp: Dict[str, Any],
    low_A: float,
    high_A: float,
    col: str = FSC_COL,
) -> float:
    """Mean FSC over shells with high_A <= resolution <= low_A."""
    d = np.asarray(pp["fsc"][RES_COL], dtype=np.float64)
    f = np.asarray(pp["fsc"][col], dtype=np.float64)
    mask = np.isfinite(d) & (d > 0) & (d <= low_A) & (d >= high_A)
    if not np.any(mask):
        raise ValueError(f"No FSC shells in band [{low_A}, {high_A}] A")
    return float(np.mean(f[mask]))


def fsc_at_res(pp: Dict[str, Any], d_A: float, col: str = FSC_COL) -> float:
    """Linearly interpolate FSC in spatial frequency 1/d at resolution d_A."""
    d = np.asarray(pp["fsc"][RES_COL], dtype=np.float64)
    f = np.asarray(pp["fsc"][col], dtype=np.float64)
    valid = np.isfinite(d) & (d > 0)
    s = 1.0 / d[valid]
    fv = f[valid]
    order = np.argsort(s)
    return float(np.interp(1.0 / d_A, s[order], fv[order]))


def extract_endpoints(pp: Dict[str, Any], col: str = FSC_COL) -> Dict[str, float]:
    """Extract scalar refinement/reconstruction endpoints from parsed postprocess."""
    out: Dict[str, float] = {
        "d143_A": float(pp["general"]["_rlnFinalResolution"]),
        "bfactor_A2": float(pp["general"]["_rlnBfactorUsedForSharpening"]),
    }
    for name, (low_A, high_A) in FSC_BANDS_A.items():
        out[f"fsc_band_{name}"] = band_mean_fsc(pp, low_A, high_A, col=col)
    for d0 in PROBE_RES_A:
        out[f"fsc_{d0:.1f}A"] = fsc_at_res(pp, d0, col=col)
    return out


def jackknife_stats(
    full_value: float,
    fold_values: Sequence[float],
    null_value: float = 0.0,
) -> Dict[str, Any]:
    """Leave-one-out jackknife SE, 95% CI, and z-score relative to null_value."""
    r = np.asarray(fold_values, dtype=np.float64)
    n = int(r.size)
    if n < 2:
        raise ValueError(f"Need at least 2 jackknife folds, got {n}")
    if not np.all(np.isfinite(r)):
        raise ValueError("Non-finite value in jackknife fold_values")
    mean_r = float(np.mean(r))
    se = float(math.sqrt((n - 1) / n * np.sum((r - mean_r) ** 2)))
    tcrit = t_critical_975(n - 1)
    z = float((full_value - null_value) / se) if se > 0 else None
    return {
        "value": float(full_value),
        "null": float(null_value),
        "jackknife_se": se,
        "fold_mean": mean_r,
        "n": n,
        "ci95": [float(full_value - tcrit * se), float(full_value + tcrit * se)],
        "z": z,
    }


def paired_seed_stats(values: Sequence[float]) -> Dict[str, Any]:
    """Summary statistics across paired seeds (mean, sample SD, SE, min, max)."""
    arr = np.asarray(values, dtype=np.float64)
    n = int(arr.size)
    if n < 1:
        raise ValueError("Need at least 1 seed value")
    mean = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1)) if n > 1 else 0.0
    se = float(sd / math.sqrt(n)) if n > 1 else 0.0
    return {
        "n": n,
        "mean": mean,
        "sd": sd,
        "se": se,
        "min": float(np.min(arr)),
        "max": float(np.max(arr)),
        "values": [float(v) for v in arr],
    }


def evaluate_controls(
    comparisons: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Check benchmark positive and null controls against acceptance criteria.

    Criteria:
      - v1_rerun: |rho - 1| / se <= 2.0 (null control consistent with identity)
      - v1_noise20: (rho - 1) / se <= -3.0 (positive control detected as loss)
      - v1_noise05: reported only (marginal detection expected)
    """
    verdicts: Dict[str, Any] = {}
    all_pass = True

    if "v1_rerun" in comparisons and "rho_lomo" in comparisons["v1_rerun"]:
        rl = comparisons["v1_rerun"]["rho_lomo"]
        rho_val = rl["value"]
        se = rl["jackknife_se"]
        if se == 0.0:
            ok = abs(rho_val - 1.0) < 1e-6
            z = 0.0 if ok else None
        else:
            z = (rho_val - 1.0) / se
            ok = abs(z) <= 2.0
        verdicts["v1_rerun"] = {
            "criterion": "|rho - 1| <= 2 * SE",
            "rho": rho_val,
            "se": se,
            "z_vs_1": z,
            "pass": bool(ok),
        }
        all_pass = all_pass and bool(ok)
    else:
        verdicts["v1_rerun"] = {"pass": False, "error": "missing"}
        all_pass = False

    if "v1_noise20" in comparisons and "rho_lomo" in comparisons["v1_noise20"]:
        rl = comparisons["v1_noise20"]["rho_lomo"]
        rho_val = rl["value"]
        se = rl["jackknife_se"]
        z = ((rho_val - 1.0) / se) if se > 0 else None
        ok = z is not None and z <= -3.0
        verdicts["v1_noise20"] = {
            "criterion": "(rho - 1) / SE <= -3.0",
            "rho": rho_val,
            "se": se,
            "z_vs_1": z,
            "pass": bool(ok),
        }
        all_pass = all_pass and bool(ok)
    else:
        verdicts["v1_noise20"] = {"pass": False, "error": "missing"}
        all_pass = False

    if "v1_noise05" in comparisons and "rho_lomo" in comparisons["v1_noise05"]:
        rl = comparisons["v1_noise05"]["rho_lomo"]
        rho_val = rl["value"]
        se = rl["jackknife_se"]
        z = ((rho_val - 1.0) / se) if se > 0 else None
        verdicts["v1_noise05"] = {
            "criterion": "reported (marginal detection expected)",
            "rho": rho_val,
            "se": se,
            "z_vs_1": z,
            "pass": True,
        }

    return {"all_required_pass": bool(all_pass), "controls": verdicts}
