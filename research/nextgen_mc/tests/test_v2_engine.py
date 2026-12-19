"""Unit tests for v2 engine additions:
- Defect detection (gain=0, all-zero dead cluster with gain>0, hot/cold)
- Negative/positive control proving K2-like dead cluster anchoring is eliminated
- Poisson guard preventing false-positive dead flagging on ultra-low-dose frames
- Sparse harmonic inpainting continuity on isolated defects and clusters
- Tile validity downweighting/exclusion in Stage 2
- Convergence criterion stopping vs max_iters truncation on steep corner motion
- RELION ThirdOrderPolynomialModel fit conventions and round-trip via MotionStar
- Attribution helpers (MotionStarBasisAdapter sign parity, cubic > bilinear MTF)
- CPU vs CUDA parity with defect masking enabled
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from motion_field import read_motion_star  # noqa: E402
from research.nextgen_mc.attribution import (  # noqa: E402
    MotionStarBasisAdapter,
    reconstruct_ng_field_spatial_warp,
)
from research.nextgen_mc.basis import build_displacement_basis  # noqa: E402
from research.nextgen_mc.defects import (  # noqa: E402
    compute_tile_valid_fraction,
    detect_defect_mask,
    inpaint_defects,
)
from research.nextgen_mc.io import MovieData, write_mrc_2d, read_mrc  # noqa: E402
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction  # noqa: E402
from research.nextgen_mc.relion_io import (  # noqa: E402
    fit_third_order_poly_model,
    write_corrected_micrographs_star,
    write_relion_motion_star,
)
from research.nextgen_mc.tests.test_nextgen_mc import (  # noqa: E402
    _make_bandlimited_scene,
    _shift_fourier,
)


def _inject_k2_like_defects(frames: np.ndarray, seed: int = 123) -> tuple[np.ndarray, np.ndarray]:
    """Inject a K2-like dense dead cluster (all-zero) plus scattered dead pixels."""
    out = frames.copy()
    _, ny, nx = out.shape
    mask = np.zeros((ny, nx), dtype=bool)
    # Dense rectangular dead cluster scaled to image size (e.g. 24x24 on 256x256).
    cy0, cy1 = int(0.15 * ny), int(0.25 * ny)
    cx0, cx1 = int(0.75 * nx), int(0.85 * nx)
    mask[cy0:cy1, cx0:cx1] = True
    # Scattered dead pixels.
    rng = np.random.Generator(np.random.PCG64(seed))
    ys = rng.integers(2, ny - 2, size=max(16, (ny * nx) // 2000))
    xs = rng.integers(2, nx - 2, size=max(16, (ny * nx) // 2000))
    mask[ys, xs] = True
    out[:, mask] = 0.0
    return out, mask


class TestV2Engine(unittest.TestCase):
    def test_detect_defect_mask_catches_gain_zero_and_all_zero_cluster(self) -> None:
        ny, nx, n_frames = 256, 256, 20
        rng = np.random.Generator(np.random.PCG64(42))
        # Counting-like movie with mean 1.5 counts/px/frame -> total mean 30.0 (> 16 guard)
        frames = rng.poisson(1.5, size=(n_frames, ny, nx)).astype(np.float32)
        gain = np.ones((ny, nx), dtype=np.float32)
        # 1) gain=0 defect
        gain[10:15, 20:25] = 0.0
        frames[:, 10:15, 20:25] = 0.0
        # 2) K2-like dead cluster where gain > 0
        frames[:, 50:70, 180:200] = 0.0
        # 3) Persistent hot pixel
        frames[:, 120, 130] = 25.0

        mask, stats = detect_defect_mask(frames, gain=gain)
        self.assertEqual(stats.n_gain_zero, 25)
        self.assertEqual(stats.n_all_zero, 400)
        self.assertGreaterEqual(stats.n_hot_cold, 1)
        self.assertTrue(np.all(mask[10:15, 20:25]))
        self.assertTrue(np.all(mask[50:70, 180:200]))
        self.assertTrue(mask[120, 130])

    def test_detect_defect_mask_poisson_guard_low_dose(self) -> None:
        """Ultra-low-dose counting movie must not falsely flag valid Poisson zeros."""
        rng = np.random.Generator(np.random.PCG64(7))
        # 10 frames x 0.4 e-/px = 4.0 total mean -> exp(-4) = 1.8% all-zero valid pixels.
        frames = rng.poisson(0.4, size=(10, 128, 128)).astype(np.float32)
        mask, stats = detect_defect_mask(frames, gain=None)
        self.assertEqual(stats.n_all_zero, 0)

    def test_inpaint_defects_preserves_gradient_and_valid_pixels(self) -> None:
        ny, nx, n_frames = 64, 64, 4
        yy, xx = np.mgrid[:ny, :nx].astype(np.float32)
        plane = 10.0 + 0.2 * xx + 0.3 * yy
        frames = np.stack([plane + t for t in range(n_frames)], axis=0)
        mask = np.zeros((ny, nx), dtype=bool)
        mask[20:32, 22:34] = True  # 12x12 hole
        mask[5, 5] = True  # isolated defect
        corrupted = frames.copy()
        corrupted[:, mask] = 0.0

        filled = inpaint_defects(corrupted, mask, jacobi_iters=40)
        # Valid pixels must be bit-identical.
        np.testing.assert_array_equal(filled[:, ~mask], frames[:, ~mask])
        # Harmonic function (linear plane) must be recovered accurately inside the hole.
        err = np.abs(filled[:, mask] - frames[:, mask])
        self.assertLess(float(np.max(err)), 0.15, f"Max harmonic inpaint error: {err.max()}")

    def test_dead_cluster_anchoring_eliminated_known_drift(self) -> None:
        """Known-drift movie with K2-like dead cluster: unmasked anchors toward 0, masked recovers truth."""
        ny, nx, n_frames = 256, 256, 16
        scene = _make_bandlimited_scene(ny, nx, seed=101)
        # Positive counting-like background mean so dead pixels (0.0) create a strong static anchor.
        rng = np.random.Generator(np.random.PCG64(102))
        true_shifts = np.stack(
            [np.linspace(0.0, 9.0, n_frames), np.linspace(0.0, -7.5, n_frames)], axis=-1
        )
        base = 20.0
        frames = np.stack(
            [
                np.maximum(0.0, base + 1.5 * _shift_fourier(scene, true_shifts[t, 0], true_shifts[t, 1]) + 1.0 * rng.standard_normal((ny, nx)))
                for t in range(n_frames)
            ],
            axis=0,
        ).astype(np.float32)
        frames_def, def_mask = _inject_k2_like_defects(frames)

        # Control: defect_mode='none' MUST show severe zero-shift anchoring (proves test can fail!)
        cfg_none = MotionCorrConfig(
            use_cuda=False, run_reconstruction=False, tile_size=128,
            defect_mode="none", output_gauge="frame0", remove_fixed_pattern=True,
        )
        res_none = run_motion_correction(
            MovieData(frames=frames_def, pixel_size=1.0, voltage=300.0, dose_per_frame=1.2), cfg_none
        )
        g_none = res_none.basis.eval_global(res_none.stage2.theta)
        g_none = g_none - g_none[0:1]
        err_none = float(np.sqrt(np.mean((g_none - true_shifts) ** 2)))

        # Candidate: defect_mode='mask_inpaint' MUST eliminate anchoring and recover true drift.
        cfg_mask = MotionCorrConfig(
            use_cuda=False, run_reconstruction=False, tile_size=128,
            defect_mode="mask_inpaint", output_gauge="frame0", remove_fixed_pattern=True,
        )
        res_mask = run_motion_correction(
            MovieData(frames=frames_def, pixel_size=1.0, voltage=300.0, dose_per_frame=1.2), cfg_mask
        )
        g_mask = res_mask.basis.eval_global(res_mask.stage2.theta)
        g_mask = g_mask - g_mask[0:1]
        err_mask = float(np.sqrt(np.mean((g_mask - true_shifts) ** 2)))

        # Also check Stage 3 defect-masked output has no dead hole.
        cfg_mask_s3 = MotionCorrConfig(
            use_cuda=False, run_reconstruction=True, tile_size=128,
            recon_fft_size=128, recon_pad=16, defect_mode="mask_inpaint", output_gauge="frame0",
        )
        res_s3 = run_motion_correction(
            MovieData(frames=frames_def, pixel_size=1.0, voltage=300.0, dose_per_frame=1.2), cfg_mask_s3
        )
        hole_mean = float(np.mean(res_s3.stage3.micrograph_dw[def_mask]))
        self.assertGreater(hole_mean, 0.5 * base, "Stage 3 left dead cluster near zero")

        # Verify unmasked actually degraded substantially relative to masked.
        self.assertGreater(err_none, 0.5, f"Test fixture did not trigger anchoring (err_none={err_none})")
        self.assertLess(err_mask, 0.12, f"Masked solver failed to recover drift (err_mask={err_mask})")
        self.assertLess(err_mask, 0.2 * err_none)

    def test_dead_cluster_zero_motion_control(self) -> None:
        """Zero-motion movie with K2-like dead cluster must stay near zero without false FP."""
        ny, nx, n_frames = 256, 256, 12
        scene = _make_bandlimited_scene(ny, nx, seed=201)
        rng = np.random.Generator(np.random.PCG64(202))
        frames = np.stack(
            [np.maximum(0.0, 20.0 + 1.5 * scene + 1.2 * rng.standard_normal((ny, nx))) for _ in range(n_frames)],
            axis=0,
        ).astype(np.float32)
        frames_def, _ = _inject_k2_like_defects(frames, seed=203)

        cfg = MotionCorrConfig(
            use_cuda=False, run_reconstruction=False, tile_size=128,
            defect_mode="mask_inpaint", output_gauge="frame0",
        )
        res = run_motion_correction(
            MovieData(frames=frames_def, pixel_size=1.0, voltage=300.0, dose_per_frame=1.5), cfg
        )
        g = res.basis.eval_global(res.stage2.theta)
        g = g - g[0:1]
        self.assertLess(float(np.max(np.abs(g))), 0.08)
        self.assertLess(res.stage1.fixed_pattern_rms_rel, 1e-3)

    def test_tile_valid_fraction_excludes_corrupted_tiles(self) -> None:
        mask = np.zeros((128, 128), dtype=bool)
        mask[:64, :64] = True  # tile 0 is 100% defect
        mask[64:128, 0:16] = True  # partial defect (25%)
        w = compute_tile_valid_fraction(
            mask, np.array([0, 64]), np.array([0, 0]), 64, 64, min_valid_frac=0.5
        )
        self.assertEqual(w[0], 0.0)
        self.assertAlmostEqual(w[1], 0.75, places=6)

    def test_stage2_convergence_criterion(self) -> None:
        """Steep early-jump radial motion must converge under tolerance criterion."""
        ny, nx, n_frames = 256, 256, 12
        scene = _make_bandlimited_scene(ny, nx, seed=303)
        rng = np.random.Generator(np.random.PCG64(304))
        # Large shift (10 px) across frames so a tight fixed cap would under-converge.
        shifts = np.stack([np.linspace(0.0, 10.0, n_frames), np.linspace(0.0, 8.0, n_frames)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + 0.5 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)

        cfg = MotionCorrConfig(
            use_cuda=False, run_reconstruction=False, tile_size=128,
            max_iters=80, max_iters_per_outer=32, tol_step_px=1e-4, output_gauge="frame0",
        )
        res = run_motion_correction(
            MovieData(frames=frames, pixel_size=0.885, voltage=300.0, dose_per_frame=1.0), cfg
        )
        self.assertTrue(res.stage2.converged, f"Stage 2 did not converge: {res.stage2.stop_reason}")
        self.assertIn(res.stage2.stop_reason, ("step_tol", "rel_obj_tol", "grad_tol"))

    def test_relion_star_and_mrc_roundtrip(self) -> None:
        """Written RELION motion STAR must parse cleanly and match polynomial fit."""
        n_frames, nx, ny = 12, 512, 512
        basis = build_displacement_basis(
            n_frames=n_frames, nx=nx, ny=ny, dose_per_frame=1.2,
            spatial_kind="bspline", temporal_kind="relaxation", bspline_grid=5,
        )
        rng = np.random.Generator(np.random.PCG64(505))
        theta = np.zeros(basis.n_params)
        theta[: basis.n_global_axis] = rng.standard_normal(basis.n_global_axis) * 2.0
        # Add smooth quadratic/cubic local motion (should fit ThirdOrderPolynomialModel closely).
        theta[basis.n_global_axis : basis.n_axis] = rng.standard_normal(basis.n_local_axis) * 0.1

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            star_p = td_p / "movie.star"
            fit = write_relion_motion_star(
                out_path=star_p,
                movie_path=td_p / "movie.tiff",
                basis=basis,
                theta=theta,
                pixel_size=0.885,
                voltage=200.0,
                dose_per_frame=1.277,
                gauge="frame0",
            )
            ms = read_motion_star(star_p)
            self.assertEqual(ms.nx, nx)
            self.assertEqual(ms.ny, ny)
            self.assertEqual(ms.n_frames, n_frames)
            self.assertEqual(ms.motion_model_version, 1)
            self.assertEqual(ms.coeff_x.shape, (18,))
            self.assertEqual(ms.coeff_y.shape, (18,))
            # Frame 0 gauge: exact 0 global shift AND 0 local shift at z=0.
            self.assertAlmostEqual(float(ms.global_shift_x[0]), 0.0, places=6)
            self.assertAlmostEqual(float(ms.global_shift_y[0]), 0.0, places=6)
            loc0 = ms.local_field([1], [100.0, 400.0], [100.0, 400.0])
            np.testing.assert_allclose(loc0, 0.0, atol=1e-12)

            # Verify MotionStarBasisAdapter sign parity with nextgen_mc forward convention
            # on the exact 25x25 lattice used by fit_third_order_poly_model.
            adapter = MotionStarBasisAdapter(ms)
            ix = np.linspace(0.0, float(nx - 1), 25)
            iy = np.linspace(0.0, float(ny - 1), 25)
            xx, yy = np.meshgrid(ix, iy, indexing="xy")
            u_ng = basis.eval_field(theta, xx.ravel(), yy.ravel(), gauge="frame0")
            u_ad = adapter.eval_field(None, xx.ravel(), yy.ravel(), gauge="frame0")
            err = float(np.sqrt(np.mean(np.sum((u_ng - u_ad) ** 2, axis=-1))))
            self.assertAlmostEqual(err, fit.rms_residual_px, places=5)

            # MRC header pixel size round-trip.
            mrc_p = td_p / "mic.mrc"
            write_mrc_2d(mrc_p, np.zeros((64, 80), dtype=np.float32), pixel_size=0.885)
            arr, meta = read_mrc(mrc_p)
            self.assertEqual(arr.shape, (1, 64, 80))
            self.assertAlmostEqual(meta["pixel_size"], 0.885, places=5)

            # corrected_micrographs.star write check.
            cm_p = td_p / "corrected_micrographs.star"
            write_corrected_micrographs_star(
                out_path=cm_p,
                entries=[{
                    "micrograph_nodw": mrc_p,
                    "micrograph_dw": mrc_p,
                    "metadata_star": star_p,
                    "accum_total_A": 10.0,
                    "accum_early_A": 2.0,
                    "accum_late_A": 8.0,
                }],
                pixel_size=0.885,
                voltage=200.0,
            )
            self.assertIn("data_optics", cm_p.read_text())
            self.assertIn("data_micrographs", cm_p.read_text())

    def test_spatial_warp_attribution_helper(self) -> None:
        """Sanity check: ng_field+cubic retains more high-k power than ng_field+bilinear."""
        ny, nx, n_frames = 128, 128, 6
        yy, xx = np.mgrid[:ny, :nx].astype(np.float64)
        # High-frequency signal with small fractional local warp
        scene = np.cos(2.0 * np.pi * (0.28 * xx + 0.19 * yy))
        frames = np.stack([scene.astype(np.float32) for _ in range(n_frames)], axis=0)
        basis = build_displacement_basis(
            n_frames=n_frames, nx=nx, ny=ny, dose_per_frame=1.0,
            spatial_kind="bspline", temporal_kind="relaxation", bspline_grid=5,
        )
        theta = np.zeros(basis.n_params)
        theta[basis.n_global_axis : basis.n_axis] = 0.08  # nonzero fractional local shift
        r_bil = reconstruct_ng_field_spatial_warp(
            frames, basis, theta, pixel_size=0.885, voltage=200.0, dose_per_frame=1.0, interp="bilinear"
        )
        r_cub = reconstruct_ng_field_spatial_warp(
            frames, basis, theta, pixel_size=0.885, voltage=200.0, dose_per_frame=1.0, interp="cubic"
        )
        sl = np.s_[16:-16, 16:-16]
        self.assertGreater(float(np.std(r_cub.micrograph_nodw[sl])), float(np.std(r_bil.micrograph_nodw[sl])))

    def test_cuda_parity_with_defects(self) -> None:
        """CPU fp64 vs CUDA parity must hold with defect masking and convergence criterion."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built")
        ny, nx, n_frames = 256, 256, 10
        scene = _make_bandlimited_scene(ny, nx, seed=606)
        rng = np.random.Generator(np.random.PCG64(607))
        shifts = np.stack([np.linspace(0.0, 5.0, n_frames), np.linspace(0.0, -4.0, n_frames)], axis=-1)
        frames = np.stack(
            [np.maximum(0.0, 20.0 + 1.5 * _shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + 0.7 * rng.standard_normal((ny, nx))) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)
        frames_def, _ = _inject_k2_like_defects(frames, seed=608)

        cfg_cpu = MotionCorrConfig(use_cuda=False, tile_size=128, recon_fft_size=128, recon_pad=16, defect_mode="mask_inpaint")
        cfg_gpu = MotionCorrConfig(use_cuda=True, tile_size=128, recon_fft_size=128, recon_pad=16, defect_mode="mask_inpaint")
        r_cpu = run_motion_correction(MovieData(frames=frames_def, pixel_size=0.885, voltage=200.0, dose_per_frame=1.2), cfg_cpu)
        r_gpu = run_motion_correction(MovieData(frames=frames_def, pixel_size=0.885, voltage=200.0, dose_per_frame=1.2), cfg_gpu, cuda_backend=backend)
        xs = np.linspace(16, nx - 17, 17)
        ys = np.linspace(16, ny - 17, 17)
        xx, yy = np.meshgrid(xs, ys)
        u_cpu = r_cpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        u_gpu = r_gpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        self.assertLess(float(np.max(np.abs(u_cpu - u_gpu))), 1e-3)
        sl = np.s_[16:-16, 16:-16]
        a, b = r_cpu.stage3.micrograph_dw[sl], r_gpu.stage3.micrograph_dw[sl]
        rel_rmse = float(np.sqrt(np.mean((a - b) ** 2)) / (np.std(a) + 1e-12))
        self.assertLess(rel_rmse, 2e-3)

    def test_gpu_resident_dead_cluster_inpaint(self) -> None:
        """Resident #320 GPU defect path must detect and inpaint K2-like all-zero dead clusters."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.fail("libnextgen_mc_cuda.so not built")
        ny, nx, n_frames = 256, 256, 20
        rng = np.random.Generator(np.random.PCG64(909))
        frames = rng.poisson(1.5, size=(n_frames, ny, nx)).astype(np.float32) + 20.0
        frames[:, 80:100, 140:160] = 0.0  # 20x20 = 400 px dead cluster (0.61% < 1% max_fraction)
        sess = backend.create_resident_session()
        try:
            n_bad = sess.load_frames_f32(frames, apply_gain=False, clean_hot=True)
            out = sess.get_frames_f32()
        finally:
            sess.destroy()
        self.assertGreaterEqual(n_bad, 400)
        # Interior center of dead cluster must be smoothly filled near 21.5, not 0.0.
        center_mean = float(np.mean(out[:, 88:92, 148:152]))
        self.assertGreater(center_mean, 18.0)
        self.assertLess(center_mean, 25.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
