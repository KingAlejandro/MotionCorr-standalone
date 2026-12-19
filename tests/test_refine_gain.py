#!/usr/bin/env python3
"""Unit tests for tools/refine_gain.py (negative and positive controls)."""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tools"))
import refine_gain as rg  # noqa: E402


def _make_mrc_header(ny: int, nx: int) -> bytes:
    h = bytearray(1024)
    struct.pack_into("<4i", h, 0, nx, ny, 1, 2)  # mode 2 float32
    h[208:212] = b"MAP "
    return bytes(h)


class TestRefineGain(unittest.TestCase):
    def test_negative_control_exact_unit_gain_is_bit_identical(self):
        rng = np.random.default_rng(12345)
        shape = (128, 128)
        gain = np.ones(shape, dtype=np.float32)
        raw_sums = [rng.poisson(25.0, size=shape).astype(np.float64) for _ in range(16)]
        g_ref, info = rg.refine_gain_from_training(raw_sums, gain, list(range(16)))
        self.assertTrue(info["exact_identity"], f"expected exact identity, got {info}")
        self.assertEqual(info["n_defect_zero"], 0)
        self.assertEqual(info["n_defect_outlier"], 0)
        self.assertFalse(info["wiener"]["any_active_weight"])
        self.assertTrue(np.array_equal(g_ref, gain), "exact-gain data array must be bit-identical")

    def test_broadband_low_snr_wiener_beats_baseline_and_unshrunk(self):
        rng = np.random.default_rng(20261219)
        shape = (128, 128)
        ny, nx = shape
        # True detector response has 2.5% broadband pixel gain error; supplied gain is flat 1.0.
        true_resp = np.clip(1.0 + rng.normal(0.0, 0.025, size=shape), 0.5, 1.5)
        gain = np.ones(shape, dtype=np.float32)
        mu = 25.0
        # 16 training + 16 held-out test movies
        raw_train = [rng.poisson(mu * true_resp).astype(np.float64) for _ in range(16)]
        raw_test = [rng.poisson(mu * true_resp).astype(np.float64) for _ in range(16)]

        g_wiener, info_w = rg.refine_gain_from_training(
            raw_train, gain, list(range(16)), shrink=True, axis_wiener=True, defect_mask=True, nbins=16
        )
        g_unshrunk, _ = rg.refine_gain_from_training(
            raw_train, gain, list(range(16)), shrink=False, defect_mask=False, nbins=16
        )
        self.assertGreater(info_w["wiener"]["mean_wiener_weight"], 0.05)
        self.assertLess(info_w["wiener"]["mean_wiener_weight"], 0.90)

        ev_w = rg.evaluate_gains(raw_test, gain, [g_wiener] * len(raw_test), sigma=16.0)
        ev_u = rg.evaluate_gains(raw_test, gain, [g_unshrunk] * len(raw_test), sigma=16.0)

        # Wiener strictly reduces out-of-sample fixed-pattern power and total variance.
        self.assertLess(ev_w["fp_power_ratio_clean"], 0.95)
        self.assertLess(ev_w["total_var_delta"], 0.0)
        # Unshrunk naive division strictly injects noise and worsens total variance.
        self.assertGreater(ev_u["total_var_delta"], 0.0)
        self.assertGreater(ev_u["fp_power_ratio_clean"], 1.5)

    def test_dead_cluster_and_stripes_removed(self):
        rng = np.random.default_rng(77)
        shape = (128, 128)
        ny, nx = shape
        # Build true response: row stripes + col stripes + dead cluster.
        col_err = rng.normal(0.0, 0.025, size=(1, nx))
        row_err = rng.normal(0.0, 0.025, size=(ny, 1))
        true_resp = np.clip(1.0 + col_err + row_err, 0.5, 1.5)
        dead = np.zeros(shape, dtype=bool)
        dead[20:26, 40:48] = True
        true_resp[dead] = 0.0
        gain = np.ones(shape, dtype=np.float32)

        raw_train = [rng.poisson(25.0 * true_resp).astype(np.float64) for _ in range(16)]
        raw_test = [rng.poisson(25.0 * true_resp).astype(np.float64) for _ in range(16)]

        g_ref, info = rg.refine_gain_from_training(
            raw_train, gain, list(range(16)), shrink=True, axis_wiener=True, defect_mask=True, nbins=16
        )
        self.assertEqual(info["n_defect_zero"], int(dead.sum()))
        self.assertTrue(np.all(g_ref[dead] == 0.0))
        self.assertGreater(info["wiener"]["axes"]["col_kx0"]["weight"], 0.5)
        self.assertGreater(info["wiener"]["axes"]["row_ky0"]["weight"], 0.5)

        ev = rg.evaluate_gains(raw_test, gain, [g_ref] * len(raw_test), sigma=16.0)
        self.assertLess(ev["col_stripe_ratio"], 0.30)
        self.assertLess(ev["row_stripe_ratio"], 0.30)
        self.assertLess(ev["fp_power_ratio_all"], 0.15)
        self.assertLess(ev["total_var_delta"], 0.0)

    def test_null_z_calibration(self):
        rng = np.random.default_rng(314159)
        shape = (64, 64)
        z_col, z_row, z_rad = [], [], []
        for _ in range(200):
            res_a = rng.normal(0.0, 1.0, size=shape)
            res_b = rng.normal(0.0, 1.0, size=shape)
            _, info = rg.wiener_filter_2d(res_a, res_b, (10, 10), nbins=8, axis_wiener=True, z_gate=4.0)
            z_col.append(info["axes"]["col_kx0"]["z_score"])
            z_row.append(info["axes"]["row_ky0"]["z_score"])
            z_rad.append(info["shells"]["z_score"][4])
        for name, vals in (("col_kx0", z_col), ("row_ky0", z_row), ("radial_shell4", z_rad)):
            sd = float(np.std(vals, ddof=1))
            self.assertGreater(sd, 0.80, f"{name} z std too low: {sd:.3f}")
            self.assertLess(sd, 1.20, f"{name} z std too high: {sd:.3f}")

    def test_mrc_roundtrip_and_stats(self):
        shape = (32, 48)
        header = _make_mrc_header(*shape)
        data = np.linspace(0.5, 1.5, shape[0] * shape[1], dtype=np.float32).reshape(shape)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "g.mrc"
            rg.write_gain_like(p, header, data)
            out, out_hdr = rg.read_mrc(p)
            self.assertEqual(out.shape, (1, *shape))
            self.assertTrue(np.array_equal(out[0], data))
            dmin, dmax, dmean = struct.unpack_from("<3f", out_hdr, 76)
            rms = struct.unpack_from("<f", out_hdr, 216)[0]
            self.assertAlmostEqual(dmin, 0.5, places=6)
            self.assertAlmostEqual(dmax, 1.5, places=6)
            self.assertAlmostEqual(dmean, 1.0, places=6)
            self.assertAlmostEqual(rms, float(data.std()), places=6)


if __name__ == "__main__":
    unittest.main()
