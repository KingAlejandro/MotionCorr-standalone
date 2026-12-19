#!/usr/bin/env python3
"""Self-validation tests for the known-motion truth benchmark harness.

Each test is designed to fail if the corresponding metric, gauge, CRB, failure
check, or adapter invariant breaks.
"""
from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import motion_field as mf  # noqa: E402
from tools.mceval.truth.adapters import load_arm_output  # noqa: E402
from tools.mceval.truth.crb import compute_eta  # noqa: E402
from tools.mceval.truth.metrics import field_metrics, interior_lattice  # noqa: E402
from tools.mceval.truth.motion_specs import displacement, inverse  # noqa: E402


def _make_recipe(motion="inmodel", control=None, nx=512, ny=384, frames=24, dose=1.0):
    return dict(
        nx=nx, ny=ny, frames=frames, dose=dose, pixel_size=0.885,
        motion=motion, control=control,
    )


class TestKnownMotionTruthHarness(unittest.TestCase):
    def setUp(self):
        self.r = _make_recipe()
        self.x, self.y = interior_lattice(self.r["nx"], self.r["ny"], n=33, margin=16)
        self.truth = -np.stack([displacement(self.r, f, self.x, self.y) for f in range(self.r["frames"])], axis=0)

    def test_truth_arm_scores_zero(self):
        out = load_arm_output("truth", None, self.r, self.x, self.y)
        m = field_metrics(out.field_applied_px, self.truth, self.r["pixel_size"])
        self.assertFalse(m["failed"])
        self.assertEqual(m["failure_reasons"], [])
        self.assertEqual(m["relative"]["rms_A"], 0.0)
        self.assertEqual(m["relative"]["p95_A"], 0.0)
        self.assertEqual(m["relative"]["max_A"], 0.0)
        self.assertEqual(m["b_mot_A2"], 0.0)
        self.assertEqual(m["absolute_frame0"]["rms_A"], 0.0)
        self.assertEqual(m["absolute_centroid"]["rms_A"], 0.0)
        self.assertEqual(m["global_drift_err_px"]["max_px"], 0.0)

    def test_injected_gaussian_perturbation_matches_prediction(self):
        rng = np.random.default_rng(42)
        sigma_px = 0.1
        noise = rng.normal(0.0, sigma_px, size=self.truth.shape)
        est = self.truth + noise
        m = field_metrics(est, self.truth, self.r["pixel_size"])
        f = self.r["frames"]
        # Subtracting temporal mean removes 1/F of variance -> E[RMS(|r|)] = sigma*sqrt(2*(F-1)/F).
        pred_rms_px = sigma_px * math.sqrt(2.0 * (f - 1.0) / f)
        pred_rms_a = pred_rms_px * self.r["pixel_size"]
        pred_bmot = 4.0 * math.pi * math.pi * pred_rms_a * pred_rms_a
        self.assertAlmostEqual(m["relative"]["rms_px"], pred_rms_px, delta=0.004)
        self.assertAlmostEqual(m["relative"]["rms_A"], pred_rms_a, delta=0.004)
        self.assertAlmostEqual(m["b_mot_A2"], pred_bmot, delta=0.05)

    def test_sign_flipped_field_fails_catastrophically(self):
        m = field_metrics(-self.truth, self.truth, self.r["pixel_size"])
        self.assertTrue(m["failed"])
        self.assertTrue(any("drift_err_max_px" in s for s in m["failure_reasons"]))
        self.assertGreater(m["relative"]["rms_A"], 2.0)
        self.assertGreater(m["global_drift_err_px"]["max_px"], 10.0)

    def test_constant_per_position_offset_gauge_invariance(self):
        u = self.x / self.r["nx"] - 0.5
        v = self.y / self.r["ny"] - 0.5
        offset = np.stack([0.4 * u, -0.3 * v], axis=-1)[None, :, :]  # constant in time
        offset = offset - offset.mean(axis=1, keepdims=True)  # exact zero spatial mean
        base = field_metrics(self.truth, self.truth, self.r["pixel_size"])
        shifted = field_metrics(self.truth + offset, self.truth, self.r["pixel_size"])
        # Metric (a) is strictly invariant to constant per-position offset.
        self.assertAlmostEqual(shifted["relative"]["rms_A"], base["relative"]["rms_A"], places=12)
        self.assertAlmostEqual(shifted["b_mot_A2"], base["b_mot_A2"], places=12)
        # Metric (b) frame-0 gauge: subtracting frame 0 cancels a time-constant offset too;
        # verify centroid gauge DOES change by exact RMS(offset), and also verify non-zero
        # frame-0 anchor shift changes frame-0 gauge when frame 0 itself is shifted separately.
        expected_off_a = float(np.sqrt(np.mean(np.sum(offset * offset, axis=-1))) * self.r["pixel_size"])
        self.assertAlmostEqual(shifted["absolute_centroid"]["rms_A"], expected_off_a, places=12)
        # Now perturb ONLY frame 0 by a position-varying offset: frame0 changes, centroid changes slightly.
        frame0_only = np.zeros_like(self.truth)
        frame0_only[0] = offset[0]
        m_f0 = field_metrics(self.truth + frame0_only, self.truth, self.r["pixel_size"])
        self.assertGreater(m_f0["absolute_frame0"]["rms_A"], 0.05)

    def test_crb_eta_scaling(self):
        rng = np.random.default_rng(7)
        sigma_px = 0.05
        crb_px2 = 2.0 * sigma_px * sigma_px  # 2D MSE for N(0, sigma^2) per axis
        err1 = rng.normal(0.0, sigma_px, size=self.truth.shape)
        err1[0] = 0.0
        eta1 = compute_eta(crb_px2, self.truth + err1, self.truth)["eta"]
        eta2 = compute_eta(crb_px2, self.truth + 2.0 * err1, self.truth)["eta"]
        self.assertAlmostEqual(eta1, 1.0, delta=0.05)
        self.assertAlmostEqual(eta1 / eta2, 4.0, places=10)

    def test_failure_modes(self):
        # NaN field
        bad = self.truth.copy()
        bad[3, 5, 0] = np.nan
        m_nan = field_metrics(bad, self.truth, self.r["pixel_size"])
        self.assertTrue(m_nan["failed"])
        self.assertIn("nonfinite_field", m_nan["failure_reasons"])
        # Non-zero exit code
        m_exit = field_metrics(self.truth, self.truth, self.r["pixel_size"], exit_code=139)
        self.assertTrue(m_exit["failed"])
        self.assertIn("exit_code=139", m_exit["failure_reasons"])
        # > 1 px global drift error
        drifted = self.truth.copy()
        drifted[10:, :, 0] += 1.5
        m_drift = field_metrics(drifted, self.truth, self.r["pixel_size"])
        self.assertTrue(m_drift["failed"])
        self.assertTrue(any("drift_err_max_px" in s for s in m_drift["failure_reasons"]))

    def test_motion_star_and_npz_adapters_nonsquare(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Field NPZ round-trip
            np.savez(d / "field.npz", field_applied_px=self.truth, x=self.x, y=self.y)
            out_npz = load_arm_output("field_npz", d, self.r, self.x, self.y)
            m_npz = field_metrics(out_npz.field_applied_px, self.truth, self.r["pixel_size"])
            self.assertAlmostEqual(m_npz["relative"]["rms_A"], 0.0, places=12)

            # MotionSTAR round-trip on non-square geometry (catches nx/ny swap and sign errors)
            star_dir = d / "star_arm"
            star_dir.mkdir()
            gx = np.linspace(0.0, 4.0, self.r["frames"])
            gy = np.linspace(0.0, -3.0, self.r["frames"])
            cx = np.zeros(18)
            cy = np.zeros(18)
            cx[3] = 2.0  # u * z term
            cy[9] = -1.5  # v * z term
            st = mf.MotionStar(
                path=star_dir / "movie.star",
                nx=self.r["nx"], ny=self.r["ny"], n_frames=self.r["frames"],
                first_frame=1, pixel_size=self.r["pixel_size"], binning=1.0,
                motion_model_version=1,
                global_shift_x=gx, global_shift_y=gy,
                coeff_x=cx, coeff_y=cy,
                general={
                    "rlnImageSizeX": str(self.r["nx"]),
                    "rlnImageSizeY": str(self.r["ny"]),
                    "rlnImageSizeZ": str(self.r["frames"]),
                    "rlnMicrographStartFrame": "1",
                    "rlnMicrographOriginalPixelSize": str(self.r["pixel_size"]),
                    "rlnMicrographBinning": "1.0",
                    "rlnMotionModelVersion": "1",
                },
            )
            mf.write_motion_star(st, star_dir / "movie.star")
            out_star = load_arm_output("motion_star", star_dir, self.r, self.x, self.y)
            expected = st.field(np.arange(1, self.r["frames"] + 1), self.x, self.y)
            self.assertLess(np.max(np.abs(out_star.field_applied_px - expected)), 1e-10)

    def test_custom_motion_models_inverse_closure(self):
        for motion in ("exp_r3_doming", "large_drift"):
            r = _make_recipe(motion=motion, nx=3838, ny=3710, frames=24, dose=1.0)
            xs = np.array([0.0, r["nx"] / 2.0, r["nx"] - 1.0])
            ys = np.array([0.0, r["ny"] / 2.0, r["ny"] - 1.0])
            for f in (0, 1, 12, 23):
                qx, qy = inverse(r, f, xs, ys)
                d = displacement(r, f, qx, qy)
                err = max(float(np.max(np.abs(qx + d[..., 0] - xs))), float(np.max(np.abs(qy + d[..., 1] - ys))))
                self.assertLess(err, 1e-7)
        # large_drift must exceed 50 px
        r_ld = _make_recipe(motion="large_drift", nx=3838, ny=3710, frames=24, dose=1.0)
        d_end = displacement(r_ld, 23, r_ld["nx"] / 2.0, r_ld["ny"] / 2.0)
        self.assertGreater(float(np.hypot(d_end[0], d_end[1])), 50.0)



class TestTruthSceneCache(unittest.TestCase):
    """score_arm must reuse a cached truth scene only when its sidecar scene_key matches."""

    def _run(self, sidecar):
        import json
        from unittest import mock

        import tools.mceval.truth.score_arm as sa
        from tools.mceval.truth.motion_specs import scene_key

        r = _make_recipe(nx=64, ny=48, frames=4)
        r.update(scene_seed=7, oversample=2, texture_rms=0.3, margin=8)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            manifest = {"split": "unit", "lattice": {"n": 5, "margin": 4}, "movies": [
                {"id": "m0", "movie_class": "c", "seed_label": "s0", "recipe": r, "crb_applicable": False}]}
            (d / "manifest.json").write_text(json.dumps(manifest))
            np.save(d / "truth_scene_2d.npy", np.zeros((48, 64), np.float32))
            if sidecar == "match":
                (d / "truth_scene_2d.json").write_text(json.dumps(scene_key(r)))
            elif sidecar == "stale":
                (d / "truth_scene_2d.json").write_text(json.dumps(dict(scene_key(r), scene_seed=8)))
            synth = mock.Mock(return_value=np.ones((48, 64), np.float32))
            with mock.patch.object(sa, "make_scene", return_value=(None, 8)), \
                    mock.patch.object(sa, "truth_scene_2d", synth):
                sa.score_arm(d / "manifest.json", d, None, "truth", "truth", d / "out.json")
            return synth.call_count

    def test_matching_sidecar_reuses_cache(self):
        self.assertEqual(self._run("match"), 0)

    def test_stale_or_missing_sidecar_resynthesizes(self):
        self.assertEqual(self._run("stale"), 1)
        self.assertEqual(self._run(None), 1)

if __name__ == "__main__":
    unittest.main()
