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
    # Dense rectangular dead cluster scaled to image size (0.08x0.08 = 0.64% < 1% default cap).
    cy0, cy1 = int(0.15 * ny), int(0.23 * ny)
    cx0, cx1 = int(0.75 * nx), int(0.83 * nx)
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

    def test_defect_overflow_is_per_class_not_cancelling_dead_pixels(self) -> None:
        """Review #1: large hot-pixel count must never cancel dead or gain<=0 repairs."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 256, 256, 20
        rng = np.random.Generator(np.random.PCG64(1001))
        frames = (20.0 + rng.poisson(1.5, size=(n_frames, ny, nx))).astype(np.float32)
        # 520 exact-zero dead pixels (20x26 cluster, <= 655 max_bad at 1%).
        frames[:, 40:60, 40:66] = 0.0
        # 200 isolated hot pixels (their 3x3 neighbor rings push hot_cold > 655).
        ys = np.linspace(80, 240, 20, dtype=int)
        xs = np.linspace(10, 240, 10, dtype=int)
        for yy in ys:
            for xx in xs:
                frames[:, yy, xx] = 200.0

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.01)
        self.assertEqual(cpu_stats.n_all_zero, 520)
        self.assertTrue(cpu_stats.overflow_hot_cold)
        self.assertTrue(np.all(cpu_mask[40:60, 40:66]))

        sess = backend.create_resident_session()
        try:
            n_bad = sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.01)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
            out = sess.get_frames_f32()
        finally:
            sess.destroy()

        self.assertGreaterEqual(n_bad, 520)
        self.assertEqual(gpu_stats["n_all_zero"], 520)
        self.assertEqual(gpu_stats["overflow_hot_cold"], 1)
        self.assertTrue(np.all(gpu_mask[40:60, 40:66]))
        # Dead cluster interior must be repaired (not left at 0.0).
        self.assertGreater(float(np.mean(out[:, 48:52, 50:56])), 15.0)
        np.testing.assert_array_equal(gpu_mask, cpu_mask)

    def test_dim_patch_not_falsely_masked_as_dead(self) -> None:
        """Review #2: local Poisson guard must not mask a dim 20x20 patch at lambda=0.05."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 128, 128, 10
        rng = np.random.Generator(np.random.PCG64(2002))
        rate = np.full((ny, nx), 2.0, dtype=np.float64)
        rate[54:74, 54:74] = 0.05  # dim 20x20 patch (~240 natural zero pixels)
        frames = rng.poisson(rate[None, :, :], size=(n_frames, ny, nx)).astype(np.float32)

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.05)
        self.assertEqual(int(cpu_mask[54:74, 54:74].sum()), 0)
        self.assertEqual(cpu_stats.n_all_zero, 0)

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.05)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
        finally:
            sess.destroy()

        self.assertEqual(gpu_stats["n_all_zero"], 0)
        if gpu_mask is not None:
            self.assertEqual(int(gpu_mask[54:74, 54:74].sum()), 0)
            np.testing.assert_array_equal(gpu_mask, cpu_mask)
        else:
            self.assertEqual(int(cpu_mask.sum()), 0)

    def test_cpu_vs_gpu_raw_defect_detection_parity_low_dose_cluster(self) -> None:
        """Review #4: CPU and GPU-resident raw detection must agree on 0.8-count + 400-px cluster."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 256, 256, 10
        rng = np.random.Generator(np.random.PCG64(3003))
        frames = rng.poisson(0.8, size=(n_frames, ny, nx)).astype(np.float32)
        frames[:, 100:120, 100:120] = 0.0  # 400-px dead cluster

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.02)
        self.assertEqual(cpu_stats.n_all_zero, 400)

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.02)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
            gpu_out = sess.get_frames_f32()
        finally:
            sess.destroy()

        self.assertEqual(gpu_stats["n_all_zero"], 400)
        np.testing.assert_array_equal(gpu_mask, cpu_mask)
        self.assertGreater(float(np.mean(gpu_out[:, 108:112, 108:112])), 0.2)

    def test_gain_refinement_unique_stems_no_collision(self) -> None:
        """Review #3: a/movie.mrcs and b/movie.mrcs must not collide in LOO gain cache/keys."""
        from research.nextgen_mc.gain_refinement import build_loo_refined_gains
        from research.nextgen_mc.io import write_mrc_2d

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            gain_p = td_p / "gain.mrc"
            write_mrc_2d(gain_p, np.ones((64, 64), dtype=np.float32), pixel_size=1.0)
            mpaths = []
            for sub, val in (("a", 10.0), ("b", 20.0), ("c", 30.0), ("d", 40.0)):
                d = td_p / sub
                d.mkdir()
                mp = d / "movie.mrcs"
                import struct
                arr = np.full((2, 64, 64), val, dtype="<f4")
                hdr = bytearray(1024)
                struct.pack_into("<4i", hdr, 0, 64, 64, 2, 2)
                struct.pack_into("<3i", hdr, 28, 64, 64, 2)
                struct.pack_into("<3f", hdr, 40, 64.0, 64.0, 1.0)
                with mp.open("wb") as fh:
                    fh.write(hdr)
                    arr.tofile(fh)
                mpaths.append(mp)

            out_dir = td_p / "loo"
            gmap, rep = build_loo_refined_gains(mpaths, gain_p, out_dir, sums_dir=out_dir / "sums")
            self.assertEqual(len(gmap), 4)
            self.assertEqual(len(set(str(p) for p in gmap.values())), 4)
            for mp in mpaths:
                key = str(mp.resolve())
                self.assertIn(key, gmap)
                self.assertTrue(gmap[key].is_file())
            sums_files = sorted(p.name for p in (out_dir / "sums").glob("*.npy"))
            self.assertEqual(sums_files, ["a_movie.npy", "b_movie.npy", "c_movie.npy", "d_movie.npy"])
            self.assertEqual(rep["n_movies"], 4)

    def test_stage2_lm_damping_exhaustion_reports_not_converged(self) -> None:
        """Review #6: exhausting LM damping must report converged=False, stop_reason='stalled'."""
        from unittest.mock import patch
        from research.nextgen_mc.stage0_global import run_stage0_global
        from research.nextgen_mc.stage1_weights import run_stage1
        import research.nextgen_mc.stage2_solver as s2m

        ny, nx, n_frames = 128, 128, 6
        scene = _make_bandlimited_scene(ny, nx, seed=4004)
        rng = np.random.Generator(np.random.PCG64(4005))
        frames = np.stack(
            [_shift_fourier(scene, 0.2 * t, -0.1 * t) + 0.5 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)
        basis = build_displacement_basis(n_frames=n_frames, nx=nx, ny=ny, dose_per_frame=1.0)
        s0 = run_stage0_global(frames, pixel_size=1.0, gauge_weights=basis.gauge_weights)
        s1 = run_stage1(frames, s0.shifts, pixel_size=1.0, tile_size=64, remove_fixed_pattern=False)

        orig_eval = s2m.eval_likelihood_and_grad_cpu
        call_count = {"n": 0}

        def bad_eval(*args, **kwargs):
            obj, g, sc = orig_eval(*args, **kwargs)
            call_count["n"] += 1
            if call_count["n"] == 1:
                return 1e12, np.ones_like(g) * 1e3, sc
            # Always strictly worse than initial obj -> forces LM damping exhaustion.
            return -1e12, np.ones_like(g) * 1e3, sc

        with patch.object(s2m, "eval_likelihood_and_grad_cpu", side_effect=bad_eval):
            res = s2m.run_stage2_solver(
                s1, basis, s0.shifts, pixel_size=1.0,
                use_empirical_bayes=False, use_huber_irls=False, eb_outer_rounds=1,
            )
        self.assertFalse(res.converged)
        self.assertEqual(res.stop_reason, "stalled")

    def test_radial_gate_boundary_and_empty_shell(self) -> None:
        """Verify radial_gate='auto' turns on at n_frames=10 and off at n_frames=11, and handles empty shells."""
        from research.nextgen_mc.stage1_weights import _finalize_fisher_weights, build_tile_geometry

        geom = build_tile_geometry(256, 256, tile_size=128)
        kx = np.fft.rfftfreq(128)[:33]
        ky = np.fft.fftfreq(128)
        ky = ky[np.abs(ky) <= 0.25]
        # Strong positive signal at low k, negative median at high k (pure noise shell).
        km = np.hypot(kx[None, :], ky[:, None])
        S_raw = np.where(km < 0.12, 10.0, -1.0)
        # Put one positive speckle in high-k off-axis region so it survives se_thresh without radial gate.
        S_raw[5, 25] = 50.0
        P_mean = np.full_like(S_raw, 20.0)

        for nf, expect_zeroed in ((10, True), (11, False)):
            dose_amp = np.ones((nf, len(ky), len(kx)), dtype=np.float32)
            _, _, _, W = _finalize_fisher_weights(
                S_raw, P_mean, kx, ky, len(geom.y0s), nf, geom, 0.885, dose_amp,
                smooth_sigma=0.0, radial_gate="auto",
            )
            if expect_zeroed:
                self.assertEqual(float(W[5, 25]), 0.0, "n_frames=10 should gate negative-median shell")
            else:
                self.assertGreater(float(W[5, 25]), 0.0, "n_frames=11 should NOT apply auto radial gate")

        # Empty off-axis shell (only kx=0 axis present, width 1): must not crash or raise.
        kx1 = np.array([0.0])
        ky1 = np.array([0.0, 0.05, 0.10, -0.10, -0.05])
        da1 = np.ones((6, len(ky1), 1), dtype=np.float32)
        _, _, _, W1 = _finalize_fisher_weights(
            np.ones((len(ky1), 1)) * 5.0, np.ones((len(ky1), 1)) * 10.0,
            kx1, ky1, 4, 6, geom, 0.885, da1, smooth_sigma=0.0, radial_gate="on",
        )
        self.assertTrue(np.all(W1 == 0.0))

    def test_native_batch_passes_defect_mask_to_stage1(self) -> None:
        """Review #5: run_movie_batch_cuda must pass session defect_mask so tile_valid_frac < 1."""
        import struct
        from unittest.mock import patch
        import research.nextgen_mc.cli as cli_mod
        from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction_on_session as orig_on_sess

        ny, nx, n_frames = 256, 256, 20
        rng = np.random.Generator(np.random.PCG64(5005))
        frames = (20.0 + rng.poisson(1.5, size=(n_frames, ny, nx))).astype("<f4")
        # This checks mask transport through a successful correction, so supply
        # identifiable stationary texture rather than an unalignable noise-only movie.
        frames += _make_bandlimited_scene(ny, nx, seed=5006).astype(np.float32)[None]
        frames[:, 10:50, 10:26] = 0.0  # 640-px dead cluster (0.98% < 1% max_fraction)
        seen_masks = []

        def spy_on_sess(*args, **kwargs):
            seen_masks.append(kwargs.get("defect_mask"))
            return orig_on_sess(*args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mp = td_p / "m1.mrcs"
            hdr = bytearray(1024)
            struct.pack_into("<4i", hdr, 0, nx, ny, n_frames, 2)
            struct.pack_into("<3i", hdr, 28, nx, ny, n_frames)
            struct.pack_into("<3f", hdr, 40, float(nx), float(ny), 1.0)
            with mp.open("wb") as fh:
                fh.write(hdr)
                frames.tofile(fh)

            cfg = MotionCorrConfig(
                use_cuda=True, do_dose_weighting=False, use_velocity_blur=False,
                use_uncertainty_envelope=False, output_gauge="frame0",
                tile_size=128, recon_fft_size=128, recon_pad=16,
            )
            with patch.object(cli_mod, "run_motion_correction_on_session", side_effect=spy_on_sess):
                cli_mod.run_movie_batch_cuda(
                    movie_paths=[mp], outdir=td_p / "out", cfg=cfg,
                    apix=1.0, voltage=200.0, dose_per_frame=1.2,
                    skip_defect=False, save_noDW=True, enable_prefetch=False,
                )

        self.assertEqual(len(seen_masks), 1)
        m0 = seen_masks[0]
        self.assertIsNotNone(m0, "run_movie_batch_cuda dropped defect_mask!")
        if isinstance(m0, tuple):
            ys, xs = m0
            dense = np.zeros((ny, nx), dtype=bool)
            dense[ys, xs] = True
            self.assertTrue(np.all(dense[10:50, 10:26]))
        else:
            self.assertTrue(np.all(m0[10:50, 10:26]))

    def test_dim_patch_in_bright_bg_not_masked(self) -> None:
        """Re-review #1: 20x20 valid patch at lambda=0.05 inside lambda=20 bg must not be masked."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 128, 128, 10
        rng = np.random.Generator(np.random.PCG64(6006))
        rate = np.full((ny, nx), 20.0, dtype=np.float64)
        rate[54:74, 54:74] = 0.05
        frames = rng.poisson(rate[None, :, :], size=(n_frames, ny, nx)).astype(np.float32)

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.05)
        self.assertEqual(cpu_stats.n_all_zero, 0, f"CPU flagged {cpu_stats.n_all_zero} dim-patch zeros")
        # Interior pixels of the dim patch must never be masked (boundary step corners
        # can trigger the 3x3 hot/cold step detector against the 400x brighter background).
        self.assertEqual(int(cpu_mask[55:73, 55:73].sum()), 0)

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.05)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
        finally:
            sess.destroy()

        self.assertEqual(gpu_stats["n_all_zero"], 0, f"GPU flagged {gpu_stats['n_all_zero']} dim-patch zeros")
        if gpu_mask is not None:
            self.assertEqual(int(gpu_mask[55:73, 55:73].sum()), 0)
            np.testing.assert_array_equal(gpu_mask, cpu_mask)
        else:
            self.assertEqual(int(cpu_mask.sum()), 0)

    def test_dead_cluster_in_bright_bg_is_masked(self) -> None:
        """Re-review #1 contrast: same 20x20 geometry as a real dead cluster inside lambda=20 must be masked."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 128, 128, 10
        rng = np.random.Generator(np.random.PCG64(6007))
        frames = rng.poisson(20.0, size=(n_frames, ny, nx)).astype(np.float32)
        frames[:, 54:74, 54:74] = 0.0

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.05)
        self.assertEqual(cpu_stats.n_all_zero, 400)
        self.assertTrue(np.all(cpu_mask[54:74, 54:74]))

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.05)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
            out = sess.get_frames_f32()
        finally:
            sess.destroy()

        self.assertEqual(gpu_stats["n_all_zero"], 400)
        self.assertTrue(np.all(gpu_mask[54:74, 54:74]))
        np.testing.assert_array_equal(gpu_mask, cpu_mask)
        self.assertGreater(float(np.mean(out[:, 60:68, 60:68])), 15.0)

    def test_boundary_ring_threshold_tie_cpu_gpu_agree(self) -> None:
        """Integer-count ring exactly at q25 == 16 over 49 frames must pass the >= 16 guard.

        Both backends rebuild totals as mean * n_frames, and 16/49*49 == 15.999999999999998.
        """
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 64, 64, 49
        frames = np.zeros((n_frames, ny, nx), dtype=np.float32)
        frames[:16] = 1.0  # every pixel totals exactly 16 counts
        frames[:, 29:35, 29:35] = 0.0  # 6x6 dead cluster (no 7x7 core)

        cpu_mask, cpu_stats = detect_defect_mask(frames, gain=None, max_fraction=0.05)
        self.assertEqual(cpu_stats.n_all_zero, 36)

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.05)
            gpu_stats = sess.get_defect_stats()
            gpu_mask = sess.get_defect_mask()
        finally:
            sess.destroy()
        self.assertEqual(gpu_stats["n_all_zero"], 36)
        np.testing.assert_array_equal(gpu_mask, cpu_mask)

    def test_large_nan_block_no_nonfinite_survives_gpu(self) -> None:
        """Re-review #2: central 300x300 NaN block (> 2*128 peel rings) must leave zero non-finite pixels."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, n_frames = 320, 320, 2
        frames = np.full((n_frames, ny, nx), 12.0, dtype=np.float32)
        frames[:, 10:310, 10:310] = np.nan

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=True, max_fraction=0.01)
            out = sess.get_frames_f32()
        finally:
            sess.destroy()

        n_nonfin = int(np.sum(~np.isfinite(out)))
        self.assertEqual(n_nonfin, 0, f"{n_nonfin} non-finite pixels survived GPU defect repair")
        # Valid border pixels stay exact; interior fallback filled with valid mean (12.0).
        np.testing.assert_allclose(out[:, :10, :], 12.0)
        np.testing.assert_allclose(out[:, 150:170, 150:170], 12.0, atol=1e-4)

    def test_hessian_exact_for_tiny_weight_variation(self) -> None:
        """Re-review #3: tiny weight variations (1e-13..1e-11) must not be dropped by a tolerance."""
        from research.nextgen_mc.stage2_solver import build_fisher_hessian

        n_frames, n_tiles = 6, 4
        basis = build_displacement_basis(n_frames=n_frames, nx=128, ny=128, dose_per_frame=1.0)
        rng = np.random.Generator(np.random.PCG64(7007))
        Phi_s = rng.standard_normal((n_tiles, basis.n_spatial))
        kx = np.array([0.05, 0.10, 0.15])
        ky = np.array([-0.05, 0.0, 0.05])
        dose_amp = np.ones((n_frames, len(ky), len(kx)), dtype=np.float32)
        S_cross = np.full((len(ky), len(kx)), 2.0)
        W_eff = np.full((len(ky), len(kx)), 1.5)

        rho_wt = np.ones((n_tiles, n_frames), dtype=np.float64)
        # Tiny perturbation of 5e-13 on one frame of tile 1 (below old 1e-12 tolerance).
        rho_wt[1, 2] = 1.0 - 5e-13

        H_fast = build_fisher_hessian(basis, Phi_s, kx, ky, dose_amp, S_cross, W_eff, rho_wt)
        # Compute exact direct sum over tiles in fp64.
        kx2d, ky2d = kx[None, :], ky[:, None]
        bw = 8.0 * np.pi**2 * W_eff * S_cross
        a2 = (dose_amp.astype(np.float64) ** 2).reshape(n_frames, -1)
        Ks = [
            (a2 * (bw * kx2d * kx2d).ravel()[None, :]) @ a2.T,
            (a2 * (bw * kx2d * ky2d).ravel()[None, :]) @ a2.T,
            (a2 * (bw * ky2d * ky2d).ravel()[None, :]) @ a2.T,
        ]
        na, ng = basis.n_axis, basis.n_global_axis
        Q, Psi = basis.Q_global, basis.Psi
        H_blks = [np.zeros((na, na), dtype=np.float64) for _ in range(3)]
        for w in range(n_tiles):
            Aw = np.empty((n_frames, na), dtype=np.float64)
            Aw[:, :ng] = Q
            Aw[:, ng:] = (Phi_s[w][None, :, None] * Psi[:, None, :]).reshape(n_frames, -1)
            rw = rho_wt[w]
            rAw = rw[:, None] * Aw
            for K_mat, H_acc in zip(Ks, H_blks):
                d_w = rw * (K_mat @ rw)
                H_acc += (Aw.T * d_w[None, :]) @ Aw - rAw.T @ (K_mat @ rAw)
        H_ref = np.block([[H_blks[0], H_blks[1]], [H_blks[1].T, H_blks[2]]])
        H_ref = 0.5 * (H_ref + H_ref.T)

        diff = float(np.max(np.abs(H_fast - H_ref)))
        rel = diff / max(1.0, float(np.max(np.abs(H_ref))))
        # With exact equality, H_fast must match direct sum to machine precision (~1e-14).
        # Compare difference in delta specifically (H(rho) - H(1))!
        H_one = build_fisher_hessian(basis, Phi_s, kx, ky, dose_amp, S_cross, W_eff, np.ones_like(rho_wt))
        delta_fast = float(np.max(np.abs(H_fast - H_one)))
        delta_ref = float(np.max(np.abs(H_ref - H_one)))
        self.assertGreater(delta_ref, 0.0)
        self.assertGreater(delta_fast, 0.0, "Tiny 5e-13 weight perturbation was dropped!")
        self.assertLess(rel, 1e-13)

    def test_intratile_spread_affine_analytic_and_adaptive_tiles(self) -> None:
        """Diagnostic must match analytic affine spread and adaptive tiles must restore high-k transfer."""
        from research.nextgen_mc.stage3_reconstruct import (
            INTRATILE_SPREAD_WARN_PX,
            choose_adaptive_recon_tile_params,
            compute_intratile_displacement_spread,
            run_stage3_reconstruct,
        )

        ny, nx, nf = 512, 512, 5
        eps = 0.01  # 1% expansion
        basis = build_displacement_basis(nf, nx, ny, dose_per_frame=1.0)
        cx0, cy0 = nx / 2.0, ny / 2.0
        gx = np.linspace(0, nx - 1, 25)
        gy = np.linspace(0, ny - 1, 25)
        gxx, gyy = np.meshgrid(gx, gy)
        px, py = gxx.ravel(), gyy.ravel()
        s_arr = np.linspace(0.0, eps, nf)[:, None]
        u_true = np.stack([s_arr * (px - cx0)[None, :], s_arr * (py - cy0)[None, :]], axis=-1)
        Phi_s = basis.eval_spatial(px, py)
        w = basis.gauge_weights
        u_c = u_true - np.sum(w[:, None, None] * u_true, axis=0, keepdims=True)
        u_g = np.mean(u_c, axis=1)
        theta = basis.pack_global_only(u_g)
        u_loc = u_c - u_g[:, None, :]
        Cx = np.linalg.pinv(Phi_s) @ u_loc[..., 0].T @ np.linalg.pinv(basis.Psi).T
        Cy = np.linalg.pinv(Phi_s) @ u_loc[..., 1].T @ np.linalg.pinv(basis.Psi).T
        ng, na = basis.n_global_axis, basis.n_axis
        theta[ng:na] = Cx.ravel()
        theta[na + ng :] = Cy.ravel()

        # Analytic max corner spread for 320-px core under 1% isotropic expansion:
        # 0.01 * sqrt((320/2)^2 + (320/2)^2) = 2.2627 px.
        analytic = eps * 0.5 * 320.0 * np.sqrt(2.0)
        got = compute_intratile_displacement_spread(basis, theta, gauge="frame0", fft_size=384, pad=32)
        self.assertAlmostEqual(got, analytic, delta=0.01)

        # Adaptive tile selection must shrink core below threshold.
        fsz, pd, sp_new = choose_adaptive_recon_tile_params(
            basis, theta, gauge="frame0", fft_size=384, pad=32
        )
        self.assertLess(fsz - 2 * pd, 320)
        self.assertLessEqual(sp_new, INTRATILE_SPREAD_WARN_PX)

        # Amplitude transfer at k=0.35 cyc/px improves dramatically with adaptive tiles.
        yy, xx = np.mgrid[:ny, :nx].astype(np.float64)
        k0 = 0.35
        ref = np.cos(2.0 * np.pi * k0 * xx)
        frames = np.stack(
            [np.cos(2.0 * np.pi * k0 * (cx0 + (xx - cx0) / (1.0 + (t / (nf - 1)) * eps))).astype(np.float32) for t in range(nf)],
            axis=0,
        )
        sl = np.s_[64:-64, 64:-64]
        tr = ref[sl]
        s3_def = run_stage3_reconstruct(
            frames, basis, theta, None, pixel_size=1.0, do_dose_weighting=False,
            use_velocity_blur=False, use_uncertainty_envelope=False, gauge="frame0", fft_size=384, pad=32,
        )
        s3_adp = run_stage3_reconstruct(
            frames, basis, theta, None, pixel_size=1.0, do_dose_weighting=False,
            use_velocity_blur=False, use_uncertainty_envelope=False, gauge="frame0", fft_size=fsz, pad=pd,
        )
        t_def = float(np.sum((s3_def.micrograph_nodw[sl] / nf) * tr) / np.sum(tr * tr))
        t_adp = float(np.sum((s3_adp.micrograph_nodw[sl] / nf) * tr) / np.sum(tr * tr))
        self.assertLess(t_def, 0.78)
        self.assertGreater(t_adp, 0.97)

    def test_stage2_gpu_theta_and_split_eval_matches_cpu_oracle(self) -> None:
        """GPU-resident Stage 2 theta projection and split obj/grad eval must match CPU fp64 oracle."""
        from research.nextgen_mc.basis import build_displacement_basis
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage1_weights import run_stage1
        from research.nextgen_mc.stage2_solver import (
            _project_grad_to_theta,
            eval_likelihood_and_grad_cpu,
        )

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        rng = np.random.Generator(np.random.PCG64(7001))
        n_frames, ny, nx = 12, 512, 512
        base = rng.standard_normal((ny, nx)).astype(np.float32)
        frames = np.stack(
            [np.roll(base, shift=(int(t // 2), int(t % 3)), axis=(0, 1)) + 0.3 * rng.standard_normal((ny, nx)).astype(np.float32) for t in range(n_frames)],
            axis=0,
        )
        g_shifts = np.zeros((n_frames, 2), dtype=np.float64)
        s1_cpu = run_stage1(
            frames, g_shifts, pixel_size=1.0, voltage=300.0, dose_per_frame=1.0,
            tile_size=256, remove_fixed_pattern=False, cuda_backend=None,
        )
        basis = build_displacement_basis(n_frames=n_frames, nx=nx, ny=ny, bspline_grid=4)
        Phi_s = basis.eval_spatial(s1_cpu.geometry.centers_x, s1_cpu.geometry.centers_y)
        theta = 0.25 * rng.standard_normal(basis.n_params)
        rho_wt = rng.uniform(0.5, 1.0, size=(len(s1_cpu.geometry.y0s), n_frames))

        u_wt = basis.eval_field_with_phi(theta, Phi_s, gauge="centroid").transpose(1, 0, 2)
        obj_cpu, grad_u_cpu, scores_cpu = eval_likelihood_and_grad_cpu(
            s1_cpu.F_tiles, s1_cpu.kx, s1_cpu.ky, s1_cpu.dose_amp, s1_cpu.W_eff, u_wt, rho_wt
        )
        grad_th_cpu = _project_grad_to_theta(basis, Phi_s, grad_u_cpu)

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=False)
            s1_gpu = run_stage1(
                None, g_shifts, pixel_size=1.0, voltage=300.0, dose_per_frame=1.0,
                tile_size=256, remove_fixed_pattern=False, cuda_backend=sess,
            )
            sess.create_stage2_context(None, None, None, None, s1_gpu.W_eff)
            sess.stage2_set_basis(basis.Q_global, basis.Psi, Phi_s)
            sess.stage2_set_rho(rho_wt)

            # Combined eval_theta
            obj_g, grad_g, scores_g = sess.stage2_eval_theta(theta, need_scores=True)
            self.assertAlmostEqual(obj_g, obj_cpu, delta=max(1e-5 * abs(obj_cpu), 1e-6))
            np.testing.assert_allclose(grad_g, grad_th_cpu, rtol=1e-4, atol=1e-4)
            np.testing.assert_allclose(scores_g, scores_cpu, rtol=1e-4, atol=1e-4)

            # Split eval_obj_theta + finish_grad_theta (line-search fast path)
            obj_s = sess.stage2_eval_obj_theta(theta)
            self.assertAlmostEqual(obj_s, obj_g, delta=max(1e-12 * abs(obj_g), 1e-12))
            grad_s, scores_none = sess.stage2_finish_grad_theta(need_scores=False)
            self.assertIsNone(scores_none)
            np.testing.assert_allclose(grad_s, grad_g, rtol=1e-12, atol=1e-12)
            grad_s2, scores_s2 = sess.stage2_finish_grad_theta(need_scores=True)
            np.testing.assert_allclose(grad_s2, grad_g, rtol=1e-12, atol=1e-12)
            np.testing.assert_allclose(scores_s2, scores_g, rtol=1e-12, atol=1e-12)
        finally:
            sess.destroy()

    def test_stage1_separable_fixed_pattern_and_vec4_tiles_match_cpu(self) -> None:
        """Separable-phase fixed-pattern (no mean-sub copy) + vec4 tile extraction must match CPU."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage1_weights import estimate_fixed_pattern, run_stage1

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        rng = np.random.Generator(np.random.PCG64(7002))
        n_frames, ny, nx = 10, 512, 512
        b_true = 0.8 * rng.standard_normal((ny, nx)).astype(np.float32)
        b_true -= b_true.mean()
        scene = rng.standard_normal((ny, nx)).astype(np.float32)
        shifts = np.stack([np.linspace(0.0, 4.5, n_frames), np.linspace(0.0, -3.2, n_frames)], axis=-1)
        frames = np.stack(
            [scene + b_true + 0.1 * rng.standard_normal((ny, nx)).astype(np.float32) for _ in range(n_frames)],
            axis=0,
        )
        # Apply integer shifts to scene only so fixed-pattern separates cleanly
        for t in range(n_frames):
            s_roll = np.roll(scene, shift=(int(round(shifts[t, 1])), int(round(shifts[t, 0]))), axis=(0, 1))
            frames[t] = s_roll + b_true + 0.2 * rng.standard_normal((ny, nx)).astype(np.float32)

        b_cpu, _ = estimate_fixed_pattern(frames, shifts)
        s1_cpu = run_stage1(
            frames, shifts, pixel_size=1.0, voltage=300.0, dose_per_frame=1.0,
            tile_size=256, remove_fixed_pattern=True, cuda_backend=None,
        )

        sess = backend.create_resident_session()
        try:
            sess.load_frames_f32(frames, apply_gain=False, clean_hot=False)
            b_gpu, _ = sess.estimate_fixed_pattern(frames, shifts, return_host=True)
            np.testing.assert_allclose(b_gpu, b_cpu, rtol=1e-4, atol=2e-4)

            s1_gpu = run_stage1(
                None, shifts, pixel_size=1.0, voltage=300.0, dose_per_frame=1.0,
                tile_size=256, remove_fixed_pattern=True, cuda_backend=sess,
            )
            np.testing.assert_allclose(s1_gpu.W_eff, s1_cpu.W_eff, rtol=1e-4, atol=1e-6)
        finally:
            sess.destroy()

    def test_stage3_async_d2h_and_vec4_sep_matches_sync(self) -> None:
        """Stage 3 vec4 extraction + separable phase combine + async D2H + release_gpu must match sync."""
        from research.nextgen_mc.basis import build_displacement_basis
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        rng = np.random.Generator(np.random.PCG64(7003))
        n_frames, ny, nx = 8, 512, 512
        frames = rng.standard_normal((n_frames, ny, nx)).astype(np.float32) + 5.0
        basis = build_displacement_basis(n_frames=n_frames, nx=nx, ny=ny, bspline_grid=4)
        theta = 0.4 * rng.standard_normal(basis.n_params)

        sess_sync = backend.create_resident_session(use_pinned_output_ring=True, async_stage3_d2h=False)
        sess_async = backend.create_resident_session(use_pinned_output_ring=True, async_stage3_d2h=True)
        try:
            sess_sync.load_frames_f32(frames, apply_gain=False, clean_hot=False)
            res_sync = sess_sync.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0,
                dose_per_frame=1.0, do_dose_weighting=True,
                use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=256, pad=32,
            )
            st_sync = dict(sess_sync._last_stage3_stats)

            sess_async.load_frames_f32(frames, apply_gain=False, clean_hot=False)
            res_async = sess_async.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0,
                dose_per_frame=1.0, do_dose_weighting=True,
                use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=256, pad=32,
            )
            st_async = sess_async.wait_stage3_d2h()
            # release_gpu must keep host output ring intact for reading!
            sess_async.release_gpu()

            np.testing.assert_allclose(res_async.micrograph_dw, res_sync.micrograph_dw, rtol=1e-6, atol=1e-5)
            np.testing.assert_allclose(res_async.micrograph_nodw, res_sync.micrograph_nodw, rtol=1e-6, atol=1e-5)
            np.testing.assert_allclose(res_async.coverage_mask, res_sync.coverage_mask, rtol=1e-6, atol=1e-5)
            for key in ("dw", "nodw", "cov"):
                np.testing.assert_allclose(st_async[key], st_sync[key], rtol=1e-6, atol=1e-6)
        finally:
            sess_sync.destroy()
            sess_async.destroy()

    def test_id_keyed_caches_never_serve_a_reused_id(self) -> None:
        """A cache keyed on id(obj) must not serve a later object that reuses the id.

        CPython can hand a freed object's address to the next object, so id()
        is shadowed to a constant here to force that collision deterministically.
        """
        from unittest.mock import patch

        from research.nextgen_mc import stage2_solver, stage3_reconstruct

        def same_id(_obj):
            return 0

        lam = (1.0, 1e-3, 1e-2)
        with patch.object(stage2_solver, "id", same_id, create=True):
            stage2_solver._PRIOR_CACHE.clear()
            a = build_displacement_basis(n_frames=8, nx=256, ny=256, dose_per_frame=1.0)
            stage2_solver._prior_blocks(a, *lam)
            b = build_displacement_basis(n_frames=8, nx=256, ny=256, dose_per_frame=4.0)
            got = stage2_solver._prior_blocks(b, *lam)[0]
            want = b.build_prior_precision(lambda_global_accel=lam[0], alpha_local=0.0,
                                           local_ridge=lam[1], local_bend=lam[2])
            self.assertGreater(np.abs(want - a.build_prior_precision(
                lambda_global_accel=lam[0], alpha_local=0.0,
                local_ridge=lam[1], local_bend=lam[2])).max(), 1.0)
            np.testing.assert_array_equal(got, want)

            n, ky, kx = 6, 9, 5
            kxv = np.linspace(0.0, 0.5, kx)
            kyv = np.fft.fftfreq(ky)
            rng = np.random.default_rng(0)
            s_cross = rng.random((ky, kx))
            w_eff = rng.random((ky, kx))
            stage2_solver._A2_CACHE.clear()
            da = np.full((n, ky, kx), 0.5, dtype=np.float32)
            stage2_solver._compute_K_blocks(n, kxv, kyv, da, s_cross, w_eff)
            db = np.full((n, ky, kx), 0.9, dtype=np.float32)
            got = stage2_solver._compute_K_blocks(n, kxv, kyv, db, s_cross, w_eff)[0]
            stage2_solver._A2_CACHE.clear()
            want = stage2_solver._compute_K_blocks(n, kxv, kyv, db, s_cross, w_eff)[0]
            np.testing.assert_array_equal(got, want)

        with patch.object(stage3_reconstruct, "id", same_id, create=True):
            stage3_reconstruct._SPREAD_PHI_CACHE.clear()
            a = build_displacement_basis(n_frames=8, nx=512, ny=512, bspline_grid=5)
            theta_a = np.random.default_rng(1).normal(scale=0.5, size=a.n_params)
            first = stage3_reconstruct.compute_intratile_displacement_spread(a, theta_a)
            b = build_displacement_basis(n_frames=8, nx=512, ny=512, bspline_grid=4)
            theta_b = np.random.default_rng(2).normal(scale=0.5, size=b.n_params)
            got = stage3_reconstruct.compute_intratile_displacement_spread(b, theta_b)
            stage3_reconstruct._SPREAD_PHI_CACHE.clear()
            self.assertEqual(got, stage3_reconstruct.compute_intratile_displacement_spread(b, theta_b))
            self.assertEqual(first, stage3_reconstruct.compute_intratile_displacement_spread(a, theta_a))


class TestV2FastNumerics(unittest.TestCase):
    """Tests for the 2x-numeric fast defaults, opt-out flags, and CPU/CUDA parity."""

    def test_next_smooth_235_even(self) -> None:
        from research.nextgen_mc.stage0_global import next_smooth_235_even

        def _is_smooth_235_even(n: int) -> bool:
            if n <= 0 or (n & 1):
                return False
            m = n
            for p in (2, 3, 5):
                while m % p == 0:
                    m //= p
            return m == 1

        for raw, expected in [(1, 2), (2, 2), (370, 384), (382, 384), (462, 480), (512, 512), (928, 960), (960, 960), (1855, 1920), (1919, 1920)]:
            got = next_smooth_235_even(raw)
            self.assertGreaterEqual(got, raw)
            self.assertTrue(_is_smooth_235_even(got), f"next_smooth_235_even({raw})={got} not 2,3,5-smooth even")
            self.assertEqual(got, expected)

    def test_gaussian_filter_2d_nearest_matches_scipy(self) -> None:
        from scipy.ndimage import gaussian_filter
        from research.nextgen_mc.stage1_weights import _gaussian_filter_2d_nearest

        rng = np.random.Generator(np.random.PCG64(9001))
        for shape in [(33, 41), (64, 64), (17, 29)]:
            arr = rng.standard_normal(shape).astype(np.float64)
            for sigma in (0.8, 1.5, 2.5, 4.0):
                got = _gaussian_filter_2d_nearest(arr, sigma=sigma)
                want = gaussian_filter(arr, sigma=sigma, mode="nearest")
                max_diff = float(np.max(np.abs(got - want)))
                self.assertLess(max_diff, 1e-13, f"shape={shape} sigma={sigma} diff={max_diff}")

    def test_stage0_smooth_pad_and_d_s0_F_reuse_cpu_gpu_parity(self) -> None:
        """Stage 0 with prime-factor dimensions + smooth_pad=True/False must match CPU and GPU."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage0_global import run_stage0_global

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        # 370 = 2*5*37, 382 = 2*191 -> smooth_pad pads to 384x384; exercises ds=1 smooth pad
        ny, nx, nf = 370, 382, 10
        scene = _make_bandlimited_scene(ny, nx, seed=9101)
        rng = np.random.Generator(np.random.PCG64(9102))
        true_shifts = np.stack([np.linspace(0.0, 14.3, nf), np.linspace(0.0, -9.7, nf)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, true_shifts[t, 0], true_shifts[t, 1]) + 0.6 * rng.standard_normal((ny, nx)) for t in range(nf)],
            axis=0,
        ).astype(np.float32)

        with backend.open_session(frames) as sess:
            for smooth_pad in (True, False, True):
                s0_cpu = run_stage0_global(
                    frames, pixel_size=0.885, band=4, n_fine_iters=5, max_ds=8,
                    smooth_pad=smooth_pad, cuda_backend=None,
                )
                s0_gpu = run_stage0_global(
                    None, pixel_size=0.885, band=4, n_fine_iters=5, max_ds=8,
                    smooth_pad=smooth_pad, cuda_backend=sess,
                )
                self.assertLess(
                    float(np.max(np.abs(s0_cpu.coarse_shifts - s0_gpu.coarse_shifts))),
                    2e-2,
                    f"Stage 0 coarse mismatch (smooth_pad={smooth_pad})",
                )
                self.assertLess(
                    float(np.max(np.abs(s0_cpu.shifts - s0_gpu.shifts))),
                    2e-3,
                    f"Stage 0 fine mismatch (smooth_pad={smooth_pad})",
                )
                est_f0 = s0_gpu.shifts - s0_gpu.shifts[0:1]
                self.assertLess(float(np.max(np.abs(est_f0 - true_shifts))), 0.12)

    def test_stage1_ds2_aa_stride75_smooth_fp_cpu_gpu_parity(self) -> None:
        """Stage 1 2x AA halfband decimation + stride_ratio=0.75 + smooth-padded FP must match CPU/GPU,
        including odd half-width (ny=510 -> ny2=255, nx=514 -> nx2=257)."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage1_weights import decimate_2x_aa_cpu, estimate_fixed_pattern, run_stage1

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        ny, nx, nf = 510, 514, 10
        rng = np.random.Generator(np.random.PCG64(9201))
        scene = _make_bandlimited_scene(ny, nx, seed=9202)
        yy, xx = np.mgrid[:ny, :nx].astype(np.float64)
        stripes = (0.4 * np.sin(2.0 * np.pi * xx / 16.0) + 0.25 * np.cos(2.0 * np.pi * yy / 24.0)).astype(np.float32)
        shifts = np.stack([np.linspace(0.0, 9.5, nf), np.linspace(0.0, -6.2, nf)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + stripes + 0.5 * rng.standard_normal((ny, nx)) for t in range(nf)],
            axis=0,
        ).astype(np.float32)

        # Verify smooth-padded fixed pattern on decimated frames directly
        frames_ds2 = decimate_2x_aa_cpu(frames)
        self.assertEqual(frames_ds2.shape, (nf, ny // 2, nx // 2))
        b_cpu, rel_cpu = estimate_fixed_pattern(frames_ds2, shifts * 0.5, smooth_pad=True)

        s1_cpu = run_stage1(
            frames, shifts, pixel_size=0.885, voltage=300.0, dose_per_frame=1.0,
            tile_size=128, k_max=0.25, remove_fixed_pattern=True,
            stride_ratio=0.75, decimate=2, smooth_pad_fp=True, decimate_min_dim=256,
            cuda_backend=None,
        )
        # Full-res coordinates must be preserved so Stage 2 needs no rescaling
        self.assertGreater(float(s1_cpu.geometry.centers_x.max()), 350.0)
        self.assertLessEqual(float(s1_cpu.kx.max()), 0.251)

        with backend.open_session(frames) as sess:
            s1_gpu = run_stage1(
                None, shifts, pixel_size=0.885, voltage=300.0, dose_per_frame=1.0,
                tile_size=128, k_max=0.25, remove_fixed_pattern=True,
                stride_ratio=0.75, decimate=2, smooth_pad_fp=True, decimate_min_dim=256,
                cuda_backend=sess,
            )
            b_gpu, rel_gpu = sess.estimate_fixed_pattern(
                None, shifts * 0.5, return_host=True, use_ds2=True, smooth_pad=True,
            )

        np.testing.assert_allclose(b_gpu, b_cpu, rtol=2e-4, atol=5e-4)
        self.assertAlmostEqual(rel_gpu, rel_cpu, places=4)
        np.testing.assert_allclose(s1_gpu.W_eff, s1_cpu.W_eff, rtol=5e-4, atol=1e-6)
        np.testing.assert_allclose(s1_gpu.S_cross, s1_cpu.S_cross, rtol=5e-4, atol=1e-5)
        np.testing.assert_allclose(s1_gpu.N_pow, s1_cpu.N_pow, rtol=5e-4, atol=1e-5)
        self.assertAlmostEqual(s1_gpu.fixed_pattern_rms_rel, s1_cpu.fixed_pattern_rms_rel, places=4)
        np.testing.assert_allclose(s1_gpu.geometry.centers_x, s1_cpu.geometry.centers_x, atol=1e-12)
        np.testing.assert_allclose(s1_gpu.geometry.centers_y, s1_cpu.geometry.centers_y, atol=1e-12)

    def test_stage3_tukey_pou_output_mask_and_blend_cache_invalidation(self) -> None:
        """Stage 3 Tukey POU (blend=32, pad=24) must satisfy exact partition-of-unity,
        preserve Nyquist MTF, match CPU/GPU, honor compute_dw/compute_nodw mask, and
        invalidate wsum_cached when blend changes on the same MovieSession."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage3_reconstruct import _build_recon_tile_plan, reconstruct_single_pass_cpu

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        # 1. Exact POU & high-k Nyquist MTF on non-multiple dimensions
        ny, nx, nf = 320, 336, 8
        c0y_t, c0x_t, syn_t, fft_t, pad_t = _build_recon_tile_plan(ny, nx, fft_size=128, pad=16, blend=24)
        core_t = fft_t - 2 * pad_t
        wsum_t = np.zeros((ny, nx), dtype=np.float64)
        for cy, cx in zip(c0y_t, c0x_t):
            y0, y1 = max(0, int(cy)), min(ny, int(cy) + core_t)
            x0, x1 = max(0, int(cx)), min(nx, int(cx) + core_t)
            wsum_t[y0:y1, x0:x1] += syn_t[y0 - int(cy) : y1 - int(cy), x0 - int(cx) : x1 - int(cx)]
        self.assertLess(float(np.max(np.abs(wsum_t - 1.0))), 1e-6, "Tukey POU synthesis window sum != 1.0")

        yy, xx = np.mgrid[:ny, :nx].astype(np.float64)
        kx0, ky0 = 0.34, -0.23
        dx, dy = 0.42, -0.31
        frames = np.stack(
            [np.cos(2.0 * np.pi * (kx0 * (xx - t * dx) + ky0 * (yy - t * dy))) for t in range(nf)],
            axis=0,
        ).astype(np.float32)
        true_ref = np.cos(2.0 * np.pi * (kx0 * xx + ky0 * yy))

        basis = build_displacement_basis(n_frames=nf, nx=nx, ny=ny, dose_per_frame=1.2)
        shifts = np.stack([np.arange(nf) * dx, np.arange(nf) * dy], axis=-1)
        theta = basis.pack_global_only(shifts)

        s3_cpu_tukey = reconstruct_single_pass_cpu(
            frames=frames, basis=basis, theta=theta, Sigma_theta=None,
            pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
            do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
            gauge="frame0", fft_size=128, pad=16, blend=24,
        )
        s3_cpu_hann = reconstruct_single_pass_cpu(
            frames=frames, basis=basis, theta=theta, Sigma_theta=None,
            pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
            do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
            gauge="frame0", fft_size=128, pad=16, blend=0,
        )
        sl = np.s_[24:-24, 24:-24]
        # Full interior frame support coverage == 1.0
        self.assertLess(float(np.max(np.abs(s3_cpu_tukey.coverage_mask[sl] - 1.0))), 1e-5)
        est = s3_cpu_tukey.micrograph_nodw[sl] / float(nf)
        ref = true_ref[sl]
        transfer = float(np.sum(est * ref) / np.sum(ref * ref))
        self.assertGreater(transfer, 0.995, f"Tukey POU high-k MTF transfer degraded: {transfer}")

        # 2. GPU parity, output_mask combinations, and wsum_cached invalidation across blend changes
        with backend.open_session(frames) as sess:
            # First run Hann (blend=0), then Tukey (blend=24), then back to Hann (blend=0)
            g_hann1 = sess.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
                do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=128, pad=16, blend=0, compute_dw=True, compute_nodw=True,
            )
            g_tukey = sess.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
                do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=128, pad=16, blend=24, compute_dw=True, compute_nodw=True,
            )
            g_hann2 = sess.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
                do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=128, pad=16, blend=0, compute_dw=True, compute_nodw=True,
            )
            # Output mask: DW only
            g_dw_only = sess.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
                do_dose_weighting=True, use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=128, pad=16, blend=24, compute_dw=True, compute_nodw=False,
            )
            # Output mask: noDW only
            g_nodw_only = sess.reconstruct_single_pass(
                None, basis, theta, None, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2,
                do_dose_weighting=False, use_velocity_blur=False, use_uncertainty_envelope=False,
                gauge="frame0", fft_size=128, pad=16, blend=24, compute_dw=False, compute_nodw=True,
            )

        for name, a, b in [
            ("tukey_dw", g_tukey.micrograph_dw, s3_cpu_tukey.micrograph_dw),
            ("tukey_nodw", g_tukey.micrograph_nodw, s3_cpu_tukey.micrograph_nodw),
            ("hann1_dw", g_hann1.micrograph_dw, s3_cpu_hann.micrograph_dw),
            ("hann2_dw", g_hann2.micrograph_dw, s3_cpu_hann.micrograph_dw),
        ]:
            rel_rmse = float(np.sqrt(np.mean((a[sl] - b[sl]) ** 2)) / (np.std(b[sl]) + 1e-12))
            self.assertLess(rel_rmse, 2e-3, f"{name} CPU vs GPU relRMSE: {rel_rmse}")
        np.testing.assert_allclose(g_hann2.micrograph_dw, g_hann1.micrograph_dw, rtol=1e-6, atol=1e-5)
        self.assertIsNone(g_dw_only.micrograph_nodw)
        np.testing.assert_allclose(g_dw_only.micrograph_dw, g_tukey.micrograph_dw, rtol=1e-6, atol=1e-5)
        self.assertIsNone(g_nodw_only.micrograph_dw)
        np.testing.assert_allclose(g_nodw_only.micrograph_nodw, g_tukey.micrograph_nodw, rtol=1e-6, atol=1e-5)

    def test_stage2_new_caches_id_reuse_safe_and_fast_defaults_parity(self) -> None:
        """_PHI_S_CACHE and _BMOT_PHI_CACHE must resist id() reuse; fast Stage 2 defaults
        must match CPU vs GPU."""
        from unittest.mock import patch
        from research.nextgen_mc import stage2_solver
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage1_weights import run_stage1

        backend = get_cuda_backend(device_id=0)
        self.assertIsNotNone(backend, "libnextgen_mc_cuda.so must be built")

        def same_id(_obj):
            return 0

        # 1. _BMOT_PHI_CACHE under constant id()
        with patch.object(stage2_solver, "id", same_id, create=True):
            stage2_solver._BMOT_PHI_CACHE.clear()
            a = build_displacement_basis(n_frames=8, nx=256, ny=256, bspline_grid=5)
            sa = np.eye(a.n_params, dtype=np.float64) * 1e-2
            bm_a = stage2_solver.compute_b_mot_map(a, sa, pixel_size=1.0, grid_n=9)[0]
            b = build_displacement_basis(n_frames=8, nx=256, ny=256, bspline_grid=4)
            sb = np.eye(b.n_params, dtype=np.float64) * 1e-2
            bm_b_got = stage2_solver.compute_b_mot_map(b, sb, pixel_size=1.0, grid_n=9)[0]
            stage2_solver._BMOT_PHI_CACHE.clear()
            bm_b_want = stage2_solver.compute_b_mot_map(b, sb, pixel_size=1.0, grid_n=9)[0]
            np.testing.assert_array_equal(bm_b_got, bm_b_want)
            self.assertGreater(float(np.max(np.abs(bm_a - bm_b_want))), 1e-4)

            # 2. _PHI_S_CACHE under constant id()
            stage2_solver._PHI_S_CACHE.clear()
            rng = np.random.Generator(np.random.PCG64(9301))
            fr = rng.standard_normal((8, 256, 256)).astype(np.float32)
            sh = np.zeros((8, 2), dtype=np.float64)
            s1_a = run_stage1(fr, sh, tile_size=128, remove_fixed_pattern=False, decimate=1, cuda_backend=None)
            s1_b = run_stage1(fr, sh, tile_size=128, stride_ratio=0.75, remove_fixed_pattern=False, decimate=1, cuda_backend=None)
            res_a = stage2_solver.run_stage2_solver(s1_a, a, sh, max_iters=3, eb_outer_rounds=1)
            res_b_got = stage2_solver.run_stage2_solver(s1_b, b, sh, max_iters=3, eb_outer_rounds=1)
            stage2_solver._PHI_S_CACHE.clear()
            res_b_want = stage2_solver.run_stage2_solver(s1_b, b, sh, max_iters=3, eb_outer_rounds=1)
            np.testing.assert_allclose(res_b_got.theta, res_b_want.theta, atol=1e-12)
            self.assertEqual(res_a.theta.shape[0], a.n_params)

        # 3. Full pipeline CPU vs CUDA parity under new fast defaults
        ny, nx, nf = 384, 384, 10
        scene = _make_bandlimited_scene(ny, nx, seed=9302)
        rng = np.random.Generator(np.random.PCG64(9303))
        shifts = np.stack([np.linspace(0.0, 6.1, nf), np.linspace(0.0, -4.4, nf)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + 0.6 * rng.standard_normal((ny, nx)) for t in range(nf)],
            axis=0,
        ).astype(np.float32)
        movie = MovieData(frames=frames, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2)
        cfg_cpu = MotionCorrConfig(use_cuda=False, tile_size=128, recon_fft_size=128, recon_pad=16, recon_blend=24)
        cfg_gpu = MotionCorrConfig(use_cuda=True, tile_size=128, recon_fft_size=128, recon_pad=16, recon_blend=24)
        res_cpu = run_motion_correction(movie, cfg_cpu)
        res_gpu = run_motion_correction(movie, cfg_gpu, cuda_backend=backend)
        xs = np.linspace(16, nx - 17, 13)
        ys = np.linspace(16, ny - 17, 13)
        xx, yy = np.meshgrid(xs, ys)
        u_cpu = res_cpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        u_gpu = res_gpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        self.assertLess(float(np.max(np.abs(u_cpu - u_gpu))), 2e-3)
        self.assertAlmostEqual(res_cpu.stage2.b_mot_mean, res_gpu.stage2.b_mot_mean, delta=5e-3)

    def test_legacy_numerics_and_cli_opt_out_flags(self) -> None:
        """--legacy_numerics and individual opt-out flags must restore pre-2x-numeric defaults;
        PEP 562 lazy package exports must work."""
        import research.nextgen_mc as ngmc
        from research.nextgen_mc.cli import build_parser

        # PEP 562 lazy exports
        self.assertIs(ngmc.MotionCorrConfig, MotionCorrConfig)
        self.assertIs(ngmc.run_motion_correction, run_motion_correction)
        with self.assertRaises(AttributeError):
            _ = ngmc.nonexistent_symbol_xyz

        # apply_legacy_numerics restores all 13 fields
        cfg = MotionCorrConfig()
        self.assertEqual(cfg.stage0_max_ds, 8)
        self.assertEqual(cfg.stage0_band, 4)
        self.assertEqual(cfg.stage0_fine_iters, 5)
        self.assertTrue(cfg.stage0_smooth_pad)
        self.assertEqual(cfg.stage1_stride_ratio, 0.75)
        self.assertEqual(cfg.stage1_decimate, 2)
        self.assertTrue(cfg.stage1_smooth_pad_fp)
        self.assertEqual(cfg.max_iters, 40)
        self.assertEqual(cfg.tol_step_px, 1e-3)
        self.assertEqual(cfg.tol_rel_obj, 1e-5)
        self.assertEqual(cfg.eb_outer_rounds, 2)
        self.assertEqual(cfg.recon_pad, 24)
        self.assertEqual(cfg.recon_blend, 32)

        cfg.apply_legacy_numerics()
        self.assertEqual(cfg.stage0_max_ds, 4)
        self.assertEqual(cfg.stage0_band, 6)
        self.assertEqual(cfg.stage0_fine_iters, 8)
        self.assertFalse(cfg.stage0_smooth_pad)
        self.assertEqual(cfg.stage1_stride_ratio, 0.5)
        self.assertEqual(cfg.stage1_decimate, 1)
        self.assertFalse(cfg.stage1_smooth_pad_fp)
        self.assertEqual(cfg.max_iters, 80)
        self.assertEqual(cfg.tol_step_px, 1e-4)
        self.assertEqual(cfg.tol_rel_obj, 1e-7)
        self.assertEqual(cfg.eb_outer_rounds, 3)
        self.assertEqual(cfg.recon_pad, 32)
        self.assertEqual(cfg.recon_blend, 0)

        # CLI flags parse cleanly
        parser = build_parser()
        args = parser.parse_args([
            "--i", "in.star", "--o", "out",
            "--legacy_numerics", "--stage0_exact", "--stage1_fullres",
            "--stage1_stride_ratio", "0.5", "--stage1_no_smooth_pad",
            "--stage2_exact", "--stage3_exact_hann",
            "--recon_pad", "32", "--recon_blend", "0",
        ])
        self.assertTrue(args.legacy_numerics)
        self.assertTrue(args.stage0_exact)
        self.assertTrue(args.stage1_fullres)
        self.assertEqual(args.stage1_stride_ratio, 0.5)
        self.assertTrue(args.stage1_no_smooth_pad)
        self.assertTrue(args.stage2_exact)
        self.assertTrue(args.stage3_exact_hann)
        self.assertEqual(args.recon_pad, 32)
        self.assertEqual(args.recon_blend, 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
