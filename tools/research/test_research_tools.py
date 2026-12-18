#!/usr/bin/env python3
"""Unit tests for the thinning, FRC/SSNR, transfer, warp and CRB math in tools/research.

Run: python3 tools/research/test_research_tools.py   (needs numpy, scipy, tifffile)
Each statistical test uses a fixed seed and a tolerance of several standard errors, and each
has a case that must fail when the property is broken (noted inline).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import thin_movie as tm  # noqa: E402
import score_thinned_frc as sf  # noqa: E402
import crb_audit as ca  # noqa: E402


class Thinning(unittest.TestCase):
    def test_parts_sum_exactly_and_dtype_kept(self):
        rng = np.random.default_rng(1)
        c = rng.poisson(3.0, (64, 64)).astype(np.uint16)
        parts = tm.thin_counts(c, [1 / 3, 1 / 3, 1 / 3], tm.frame_rng(7, "m", 0))
        self.assertTrue(all(p.dtype == np.uint16 for p in parts))
        self.assertTrue(np.array_equal(sum(p.astype(np.int64) for p in parts), c))

    def test_reproducible_per_movie_and_frame(self):
        c = np.full((32, 32), 5, dtype=np.uint16)
        a1 = tm.thin_counts(c, [0.5, 0.5], tm.frame_rng(3, "movie.tiff", 4))[0]
        a2 = tm.thin_counts(c, [0.5, 0.5], tm.frame_rng(3, "movie.tiff", 4))[0]
        b = tm.thin_counts(c, [0.5, 0.5], tm.frame_rng(3, "movie.tiff", 5))[0]
        d = tm.thin_counts(c, [0.5, 0.5], tm.frame_rng(3, "other.tiff", 4))[0]
        self.assertTrue(np.array_equal(a1, a2))
        self.assertFalse(np.array_equal(a1, b))
        self.assertFalse(np.array_equal(a1, d))

    def test_poisson_parts_are_independent_poisson(self):
        rng = np.random.default_rng(2)
        lam = 1.0
        c = rng.poisson(lam, 2_000_000).astype(np.uint16)
        a, b, cc = tm.thin_counts(c, [1 / 3, 1 / 3, 1 / 3], tm.frame_rng(1, "x", 0))
        for p in (a, b, cc):
            m, v = p.mean(), p.var()
            self.assertAlmostEqual(m, lam / 3, delta=5 * np.sqrt(lam / 3 / c.size))
            self.assertAlmostEqual(v / m, 1.0, delta=0.01)
        r = np.corrcoef(a.astype(float), b.astype(float))[0, 1]
        self.assertLess(abs(r), 5 / np.sqrt(c.size))

    def test_non_poisson_input_gives_predicted_covariance(self):
        # Sub-Poissonian counts (Fano 0.5): Cov(A, B) = p(1-p)(Var c - E c) < 0.
        # A Poisson-only implementation of the audit would miss this; the formula must hold.
        rng = np.random.default_rng(3)
        c = rng.binomial(4, 0.5, 2_000_000).astype(np.uint16)       # mean 2, var 1
        a, b = tm.thin_counts(c, [0.5, 0.5], tm.frame_rng(2, "x", 0))
        cov = np.cov(a.astype(float), b.astype(float))[0, 1]
        self.assertAlmostEqual(cov, 0.25 * (1.0 - 2.0), delta=0.004)

    def test_rejects_float_and_bad_probs(self):
        with self.assertRaises(ValueError):
            tm.thin_counts(np.ones((4, 4)), [0.5, 0.5], tm.frame_rng(0, "x", 0))
        with self.assertRaises(ValueError):
            tm.thin_counts(np.ones((4, 4), int), [0.6, 0.6], tm.frame_rng(0, "x", 0))

    def test_tiff_roundtrip_and_split_receipt(self):
        rng = np.random.default_rng(4)
        movie = rng.poisson(1.0, (3, 40, 30)).astype(np.uint16)
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "m.tiff"
            tm.write_tiff_stack(src, movie)
            back, info = tm.read_tiff_stack(src)
            self.assertTrue(np.array_equal(back, movie))
            self.assertEqual(info["compression"], 8)
            rec = tm.split_movie(src, Path(d) / "out", 2, seed=5)
            a, _ = tm.read_tiff_stack(rec["files"]["A"]["path"])
            b, _ = tm.read_tiff_stack(rec["files"]["B"]["path"])
            self.assertTrue(np.array_equal(a.astype(int) + b, movie))


class FrcMath(unittest.TestCase):
    def test_identical_images_frc_one(self):
        rng = np.random.default_rng(5)
        a = rng.standard_normal((128, 96))
        s = sf.ring_sums(a, a, 32)
        frc = sf.frc_from_sums(s)
        self.assertTrue(np.allclose(frc[1:], 1.0))

    def test_parseval(self):
        rng = np.random.default_rng(6)
        a = rng.standard_normal((64, 80))
        s = sf.ring_sums(a, a, 400)
        # the rings stop at 0.5 cycles/pixel; corners beyond are excluded, so compare with
        # the full-plane sum restricted the same way
        A = np.fft.fft2(a)
        fy = np.fft.fftfreq(64)[:, None]
        fx = np.fft.fftfreq(80)[None, :]
        inside = np.sqrt(fx * fx + fy * fy) < 0.5
        self.assertAlmostEqual(s["pa"].sum() / (np.abs(A[inside]) ** 2).sum(), 1.0, places=6)

    def test_known_ssnr_recovered(self):
        # B = S + N1, C = S + N2 with white S, N: FRC = s2 / (s2 + n2), SSNR = s2 / n2.
        rng = np.random.default_rng(7)
        S = rng.standard_normal((512, 512)) * 0.5
        b = S + rng.standard_normal(S.shape)
        c = S + rng.standard_normal(S.shape)
        pooled = sf.ring_sums(b, c, 10)
        ssnr = sf.ssnr_from_frc(sf.frc_from_sums(pooled))
        self.assertTrue(np.all(np.abs(ssnr[2:] - 0.25) < 0.03))
        # independent images: FRC ~ 0 (fails if the cross term were |A||B|)
        z = sf.frc_from_sums(sf.ring_sums(rng.standard_normal(S.shape),
                                          rng.standard_normal(S.shape), 10))
        self.assertTrue(np.all(np.abs(z[2:]) < 0.02))

    def test_gg_weight_matches_motioncorr_formula(self):
        # 4 A, exposure 10 e/A^2 at 200 kV: N = 10 / 0.8, Nc = 0.245 * 0.25^-1.665 + 2.81
        nc = 0.245 * 0.25 ** -1.665 + 2.81
        want = np.exp(-(10 / 0.8) / (2 * nc))
        self.assertAlmostEqual(float(sf.gg_weight(0.25, 10.0, 200.0)), want, places=12)
        self.assertNotAlmostEqual(float(sf.gg_weight(0.25, 10.0, 300.0)), want, places=3)

    def test_group_transfer_recovers_relative_attenuation(self):
        rng = np.random.default_rng(8)
        S = rng.standard_normal((256, 256))
        groups = np.array([S + rng.standard_normal(S.shape) * 3,
                           0.5 * S + rng.standard_normal(S.shape) * 3])
        c = 1.5 * S + rng.standard_normal(S.shape) * 3
        t = sf.group_transfer(groups, c, nbins=8)
        r = t["x"][1, 2:].sum() / t["x"][0, 2:].sum()
        self.assertAlmostEqual(r, 0.5, delta=0.05)

    def test_leave_group_out_removes_same_frame_noise_correlation(self):
        # B_g and C_g share a noise term (non-Poisson detector); C groups differ in frames.
        rng = np.random.default_rng(12)
        S = rng.standard_normal((256, 256)) * 0.3
        shared = [rng.standard_normal(S.shape) for _ in range(3)]
        gb = np.array([S + shared[g] + rng.standard_normal(S.shape) for g in range(3)])
        gc = np.array([S - shared[g] + rng.standard_normal(S.shape) for g in range(3)])
        naive = sf.group_transfer(gb, gc.sum(0), nbins=8)
        loo = sf.group_transfer(gb, gc.sum(0), nbins=8, groups_c=gc)
        clean = np.array([S, S, S])
        ref = sf.group_transfer(clean, clean.sum(0), nbins=8, groups_c=clean)["x"][:, 2:].sum()
        self.assertLess(naive["x"][:, 2:].sum(), 0)          # anti-correlated noise dominates
        self.assertAlmostEqual(loo["x"][:, 2:].sum() / ref, 1.0, delta=0.15)


class WarpMath(unittest.TestCase):
    def _star(self, nx, ny, cx, cy):
        import motion_field as mf
        z = np.zeros(1)
        return mf.MotionStar(path=Path("x"), nx=nx, ny=ny, n_frames=2, first_frame=1,
                             pixel_size=1.0, binning=1.0, motion_model_version=1,
                             global_shift_x=np.zeros(2), global_shift_y=np.zeros(2),
                             coeff_x=np.asarray(cx, float), coeff_y=np.asarray(cy, float))

    def test_fourier_tiled_equals_exact_shift_for_constant_field(self):
        import motion_field as mf
        import render_aligned as ra
        rng = np.random.default_rng(9)
        img = rng.standard_normal((256, 256))
        img = np.fft.irfft2(np.fft.rfft2(img) * (np.hypot(*np.meshgrid(
            np.fft.rfftfreq(256), np.fft.fftfreq(256))) < 0.3), s=img.shape)
        cx = np.zeros(18)
        cy = np.zeros(18)
        cx[0], cy[0] = 0.37, -0.81          # constant local shift at z = 1
        st = self._star(256, 256, cx, cy)
        got = ra.warp_fourier_tiled(img, st, 1.0, tile=64)
        want = mf.shift_frame_fourier(img, 0.37, -0.81)
        m = 40
        e = (got - want)[m:-m, m:-m] / img.std()
        self.assertLess(np.abs(e).max(), 0.025)     # ringing from the non-periodic tile block
        self.assertLess(e.std(), 0.01)
        # bilinear must be measurably worse on the same band-limited content
        bil = mf.apply_local_model(img, st, 1.0)
        self.assertGreater(np.abs(bil - want)[m:-m, m:-m].std(), 5 * np.abs(got - want)[m:-m, m:-m].std())

    def test_bilinear_noise_transfer_formula(self):
        # mean |h|^2 for bilinear at fractional offset f, white noise: (1-f)^2 + f^2 per axis at
        # the 'mean over k' level, i.e. noise variance ratio = ((1-f)^2 + f^2)^2 in 2D.
        import motion_field as mf
        rng = np.random.default_rng(10)
        img = rng.standard_normal((256, 256))
        cx = np.zeros(18)
        cy = np.zeros(18)
        cx[0], cy[0] = 0.3, 0.3
        out = mf.apply_local_model(img, self._star(256, 256, cx, cy), 1.0)
        v = out[8:-8, 8:-8].var()
        self.assertAlmostEqual(v, (0.7 ** 2 + 0.3 ** 2) ** 2, delta=0.02)


class CrbMath(unittest.TestCase):
    def test_model_fisher_matches_brute_force(self):
        # Tiny image: build I(theta) by explicit Jacobians of the linearised model with the
        # template profiled out, and compare with the moment-based assembly.
        rng = np.random.default_rng(11)
        nx, ny, F = 12, 10, 4
        gx = rng.standard_normal((ny, nx))
        gy = rng.standard_normal((ny, nx))
        s2 = 0.7
        M = ca.fisher_moments(gx * gx / s2, gx * gy / s2, gy * gy / s2, nx, ny, block=3)
        I, Bs = ca.model_fisher(M, F)
        nth = Bs.shape[2]
        iy, ix = np.mgrid[0:ny, 0:nx]
        S = ca.spatial_S(ix, iy, nx, ny).reshape(6, -1)            # (6, X)
        X = nx * ny
        # observation vector y_f(x) = T(x) - gx d_fx - gy d_fy ; params [T (X), theta (2 nth)]
        J = np.zeros((F * X, X + 2 * nth))
        for f in range(F):
            rows = slice(f * X, (f + 1) * X)
            J[rows, :X] = np.eye(X)
            D = S.T @ Bs[f]                                           # (X, nth)
            J[rows, X:X + nth] = -gx.ravel()[:, None] * D
            J[rows, X + nth:] = -gy.ravel()[:, None] * D
        full = J.T @ J / s2
        A, Bm, C = full[:X, :X], full[:X, X:], full[X:, X:]
        prof = C - Bm.T @ np.linalg.solve(A, Bm)
        self.assertTrue(np.allclose(prof, I, rtol=1e-8, atol=1e-8))

    def test_rigid_crb_factor_two(self):
        # Pure translation, unknown template: var(d_f - d_1) = 2 / G per axis.
        G = np.diag([4.0, 9.0])
        M = np.zeros((2, 2, 6, 6))
        M[:, :, 0, 0] = G
        self.assertAlmostEqual(ca.global_crb_simple(M, 10), 2 / 4 + 2 / 9)

    def test_blur_gain_is_one_without_motion_and_above_one_with(self):
        v0 = np.zeros((1, 24, 2))
        g0, _ = ca.blur_gain(v0, 0.3, 0.885, 1.277, 200.0)
        self.assertAlmostEqual(g0, 1.0, places=12)
        v = np.zeros((1, 24, 2))
        v[0, :3, 0] = [2.0, 1.0, 0.5]
        g, _ = ca.blur_gain(v, 0.3, 0.885, 1.277, 200.0)
        self.assertGreater(g, 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
