#!/usr/bin/env python3
"""Frozen TEST and DEV census specifications for the known-motion truth benchmark."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List

from .motion_specs import PIXEL_SIZE, SCHEMA, TUTORIAL_FRAMES, TUTORIAL_NX, TUTORIAL_NY, VOLTAGE

TEST_SCENE_SEED = 918273  # Fresh scene seed; DEV used 238267.
TEST_SCENE_MARGIN = 112   # Single shared halo margin across ALL TEST movies (covers large_drift > 78 px).
DEV_SCENE_SEED = 238267

# (movie_class, n_seeds, seed_start, overrides)
TEST_CLASSES = [
    ("inmodel_d05", 3, 10, dict(dose=0.5, motion="inmodel", crb_applicable=True, skip_defect=True)),
    ("inmodel_d1", 3, 10, dict(dose=1.0, motion="inmodel", crb_applicable=True, skip_defect=True)),
    ("inmodel_d2", 3, 10, dict(dose=2.0, motion="inmodel", crb_applicable=True, skip_defect=True)),
    ("inmodel_d4", 3, 10, dict(dose=4.0, motion="inmodel", crb_applicable=True, skip_defect=True)),
    ("outmodel", 3, 10, dict(dose=1.0, motion="outmodel", crb_applicable=False, crb_reason="out-of-model sinusoidal displacement", skip_defect=True)),
    ("exp_r3_doming", 3, 10, dict(dose=1.0, motion="exp_r3_doming", crb_applicable=False, crb_reason="out-of-model exponential early jump + r^3 doming", skip_defect=True)),
    ("zero_control", 3, 10, dict(dose=1.0, motion="inmodel", control="zero", poisson_control=True, crb_applicable=True, crb_reason="zero motion lies inside polynomial model span (hallucination floor)", skip_defect=True)),
    ("large_drift", 3, 10, dict(dose=1.0, motion="large_drift", margin=112, crb_applicable=True, skip_defect=True)),
    ("defect_gain", 2, 10, dict(dose=1.0, motion="inmodel", defects=dict(gain_error=True, gain_sigma_px=0.05, gain_sigma_col=0.02, gain_sigma_row=0.01), crb_applicable=False, crb_reason="unmodeled static multiplicative gain error", skip_defect=False)),
    ("defect_dead", 2, 10, dict(dose=1.0, motion="inmodel", defects=dict(dead_fraction=0.0002), crb_applicable=False, crb_reason="unmodeled static exact-zero dead pixels (~0.02%)", skip_defect=False)),
    ("defect_hot", 2, 10, dict(dose=1.0, motion="inmodel", defects=dict(hot_fraction=0.00005), crb_applicable=False, crb_reason="unmodeled static hot pixels (~0.005%)", skip_defect=False)),
    ("defect_k2_combo", 2, 10, dict(dose=1.0, motion="inmodel", defects=dict(gain_error=True, gain_sigma_px=0.05, gain_sigma_col=0.02, gain_sigma_row=0.01, dead_fraction=0.0002, hot_fraction=0.00005), crb_applicable=False, crb_reason="unmodeled K2-like gain error + dead + hot pixels", skip_defect=False)),
    ("frames5", 2, 10, dict(dose=1.0, frames=5, motion="inmodel", crb_applicable=True, skip_defect=True)),
    ("frames9", 2, 10, dict(dose=1.0, frames=9, motion="inmodel", crb_applicable=True, skip_defect=True)),
]


def _noise_seed(movie_class: str, seed_idx: int) -> int:
    # Stable, collision-free fresh seed >= 100000 derived from class name and seed index.
    h = int(hashlib.sha256(f"mceval-test-v1/{movie_class}/s{seed_idx:02d}".encode()).hexdigest()[:6], 16)
    return 100000 + h


def build_test_specs() -> List[Dict[str, object]]:
    specs: List[Dict[str, object]] = []
    for movie_class, n_seeds, seed_start, ov in TEST_CLASSES:
        for k in range(n_seeds):
            s_idx = seed_start + k
            movie_id = f"{movie_class}-s{s_idx:02d}"
            dose = float(ov["dose"])
            frames = int(ov.get("frames", TUTORIAL_FRAMES))
            recipe = dict(
                schema=SCHEMA,
                condition=movie_class,
                nx=TUTORIAL_NX,
                ny=TUTORIAL_NY,
                frames=frames,
                dose=dose,
                pedestal=dose,
                scale=1.0,
                texture_rms=0.04,
                oversample=2,
                pixel_size=PIXEL_SIZE,
                voltage=VOLTAGE,
                motion=ov["motion"],
                scene_seed=TEST_SCENE_SEED,
                noise_seed=_noise_seed(movie_class, s_idx),
                control=ov.get("control"),
                poisson_control=bool(ov.get("poisson_control", True)),
                margin=int(ov.get("margin", TEST_SCENE_MARGIN)),
                defects=ov.get("defects"),
            )
            specs.append(
                dict(
                    id=movie_id,
                    movie_class=movie_class,
                    seed_label=f"s{s_idx:02d}",
                    split="test",
                    relpath=movie_id,
                    movie_file="movie.mrcs",
                    input_star="input.star",
                    skip_defect=bool(ov["skip_defect"]),
                    patch_x=5,
                    patch_y=5,
                    crb_applicable=bool(ov["crb_applicable"]),
                    crb_reason=ov.get("crb_reason"),
                    recipe=recipe,
                    expectation_group=f"{recipe['motion']}_c{recipe['control'] or 'none'}_{recipe['nx']}x{recipe['ny']}x{recipe['frames']}_m{recipe['margin'] or 'auto'}",
                )
            )
    return specs


# Existing DEV split (reused read-only from trackD/fixtures_realistic, s00-s02).
DEV_REALISTIC_SPECS = [
    ("dose05-s00", "inmodel_d05", "dose05", 0, "inmodel", None, True, None),
    ("dose05-s01", "inmodel_d05", "dose05", 1, "inmodel", None, True, None),
    ("dose05-s02", "inmodel_d05", "dose05", 2, "inmodel", None, True, None),
    ("dose1-s00", "inmodel_d1", "dose1", 0, "inmodel", None, True, None),
    ("dose1-s01", "inmodel_d1", "dose1", 1, "inmodel", None, True, None),
    ("dose1-s02", "inmodel_d1", "dose1", 2, "inmodel", None, True, None),
    ("dose2-s00", "inmodel_d2", "dose2", 0, "inmodel", None, True, None),
    ("dose2-s01", "inmodel_d2", "dose2", 1, "inmodel", None, True, None),
    ("dose4-s00", "inmodel_d4", "dose4", 0, "inmodel", None, True, None),
    ("dose4-s01", "inmodel_d4", "dose4", 1, "inmodel", None, True, None),
    ("pedestal0-s00", "pedestal", "pedestal0", 0, "inmodel", None, True, None),
    ("pedestal32-s00", "pedestal", "pedestal32", 0, "inmodel", None, True, None),
    ("contrast025-s00", "contrast", "contrast025", 0, "inmodel", None, True, None),
    ("contrast025-s01", "contrast", "contrast025", 1, "inmodel", None, True, None),
    ("contrast4-s00", "contrast", "contrast4", 0, "inmodel", None, True, None),
    ("outmodel-s00", "outmodel", "outmodel", 0, "outmodel", None, False, "out-of-model sinusoidal displacement"),
    ("outmodel-s01", "outmodel", "outmodel", 1, "outmodel", None, False, "out-of-model sinusoidal displacement"),
    ("outmodel-s02", "outmodel", "outmodel", 2, "outmodel", None, False, "out-of-model sinusoidal displacement"),
    ("exp_r3_doming-d1-s00", "exp_r3_doming", "dose1", 10, "exp_r3_doming", None, False, "out-of-model exponential early jump + r^3 doming"),
    ("exp_r3_doming-d1-s01", "exp_r3_doming", "dose1", 11, "exp_r3_doming", None, False, "out-of-model exponential early jump + r^3 doming"),
    ("exp_r3_doming-d1-s02", "exp_r3_doming", "dose1", 12, "exp_r3_doming", None, False, "out-of-model exponential early jump + r^3 doming"),
    ("exp_r3_doming-d05-s00", "exp_r3_doming", "dose05", 13, "exp_r3_doming", None, False, "out-of-model exponential early jump + r^3 doming"),
    ("zero_control-s00", "zero_control", "dose1", 20, "inmodel", "zero", True, "zero motion lies inside polynomial model span (hallucination floor)"),
    ("zero_control-s01", "zero_control", "dose1", 21, "inmodel", "zero", True, "zero motion lies inside polynomial model span (hallucination floor)"),
]


def build_dev_specs() -> List[Dict[str, object]]:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "test-data"))
    import generate_realistic_motion as rm_gen  # noqa: E402

    specs: List[Dict[str, object]] = []
    for movie_id, movie_class, cond, seed, motion, control, crb_ok, crb_reason in DEV_REALISTIC_SPECS:
        extra = {}
        if motion == "exp_r3_doming":
            extra["motion"] = "exp_r3_doming"
            if cond == "dose05":
                # PR #317 reused exp_r3_doming_4096x40.npy (built with dose=1.0) for d05-s00.
                extra["motion_dose"] = 1.0
        if control is not None:
            extra["control"] = control
        r = rm_gen.recipe(cond, seed, **extra)
        r["voltage"] = VOLTAGE
        r["poisson_control"] = True
        r["margin"] = 32
        specs.append(
            dict(
                id=movie_id,
                movie_class=movie_class,
                seed_label=f"s{seed:02d}",
                split="dev",
                relpath=f"movies/{movie_id}",
                movie_file="movie.mrcs",
                input_star="input.star",
                skip_defect=True,
                patch_x=5,
                patch_y=5,
                crb_applicable=bool(crb_ok),
                crb_reason=crb_reason,
                recipe=r,
                expectation_group=f"{motion}_c{control or 'none'}_{r['nx']}x{r['ny']}x{r['frames']}_m32",
            )
        )
    return specs


def load_manifest(path: Path) -> Dict[str, object]:
    return json.loads(Path(path).read_text())


def manifest_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
