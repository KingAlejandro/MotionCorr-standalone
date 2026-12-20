"""Unit tests for nextgen_mc: analytic gradients, sign conventions, large drift,
zero-motion control, fixed-pattern removal, Nyquist MTF, and CPU-vs-CUDA parity.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

import numpy as np

# Allow running directly as a script or via pytest/unittest
REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.nextgen_mc.basis import build_displacement_basis
from research.nextgen_mc.io import MovieData
from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction
from research.nextgen_mc.stage0_global import run_stage0_global
from research.nextgen_mc.stage1_weights import estimate_fixed_pattern, run_stage1
from research.nextgen_mc.stage2_solver import (
    _project_grad_to_theta,
    eval_likelihood_and_grad_cpu,
)
from research.nextgen_mc.stage3_reconstruct import reconstruct_single_pass_cpu


def _make_bandlimited_scene(ny: int, nx: int, seed: int = 42, k_lo: float = 0.015, k_hi: float = 0.16) -> np.ndarray:
    rng = np.random.Generator(np.random.PCG64(seed))
    a = rng.standard_normal((ny, nx))
    F = np.fft.rfft2(a)
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    k = np.hypot(kx, ky)
    env = np.exp(-k * k / (2 * 0.06**2)) * (1.0 - np.exp(-k * k / (2 * k_lo**2)))
    env[k > k_hi] = 0.0
    s = np.fft.irfft2(F * env, s=(ny, nx))
    s = (s - s.mean()) / (s.std() + 1e-12)
    return s


def _shift_fourier(img: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Shift content by (+dx, +dy): output(x) = img(x - d)."""
    ny, nx = img.shape
    F = np.fft.rfft2(img)
    ky = np.fft.fftfreq(ny)[:, None]
    kx = np.fft.rfftfreq(nx)[None, :]
    return np.fft.irfft2(F * np.exp(-2j * np.pi * (kx * dx + ky * dy)), s=(ny, nx))


class TestNextGenMC(unittest.TestCase):
    def test_basis_centroid_gauge_and_orthonormality(self) -> None:
        basis = build_displacement_basis(
            n_frames=20, nx=512, ny=512, dose_per_frame=1.2,
            spatial_kind="bspline", temporal_kind="relaxation", bspline_grid=5,
        )
        w = basis.gauge_weights
        self.assertAlmostEqual(float(w.sum()), 1.0, places=12)
        # Global centroid gauge
        self.assertLess(float(np.max(np.abs(w @ basis.Q_global))), 1e-12)
        # Temporal local centroid gauge
        self.assertLess(float(np.max(np.abs(w @ basis.Psi))), 1e-12)
        # Spatial zero mean on quadrature grid
        rng = np.random.Generator(np.random.PCG64(7))
        theta = rng.standard_normal(basis.n_params) * 0.5
        xs = np.linspace(0, 511, 17)
        ys = np.linspace(0, 511, 17)
        xx, yy = np.meshgrid(xs, ys)
        u = basis.eval_field(theta, xx.ravel(), yy.ravel(), gauge="centroid")
        # Weighted temporal centroid at every spatial point is 0
        centroid = np.tensordot(w, u, axes=(0, 0))
        self.assertLess(float(np.max(np.abs(centroid))), 1e-12)

    def test_analytic_gradient_matches_finite_difference(self) -> None:
        rng = np.random.Generator(np.random.PCG64(123))
        ny, nx, n_frames = 128, 128, 8
        scene = _make_bandlimited_scene(ny, nx, seed=11)
        frames = np.stack(
            [_shift_fourier(scene, 0.3 * t, -0.2 * t) + 0.5 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)

        basis = build_displacement_basis(
            n_frames=n_frames, nx=nx, ny=ny, dose_per_frame=1.0,
            spatial_kind="poly3_radial", temporal_kind="relaxation",
        )
        s0 = run_stage0_global(frames, pixel_size=1.0, gauge_weights=basis.gauge_weights)
        s1 = run_stage1(
            frames, s0.shifts, pixel_size=1.0, tile_size=64, k_max=0.25,
            remove_fixed_pattern=False, cuda_backend=None,
        )
        Phi_s = basis.eval_spatial(s1.geometry.centers_x, s1.geometry.centers_y)
        rho_wt = rng.uniform(0.5, 1.0, size=(len(s1.geometry.y0s), n_frames))
        theta = basis.pack_global_only(s0.shifts) + 0.05 * rng.standard_normal(basis.n_params)

        def eval_J(th: np.ndarray):
            u_wt = basis.eval_field(
                th, s1.geometry.centers_x, s1.geometry.centers_y, gauge="centroid"
            ).transpose(1, 0, 2)
            obj, grad_u, _ = eval_likelihood_and_grad_cpu(
                s1.F_tiles, s1.kx, s1.ky, s1.dose_amp, s1.W_eff, u_wt, rho_wt
            )
            return obj, _project_grad_to_theta(basis, Phi_s, grad_u)

        _, g_analytic = eval_J(theta)
        eps = 1e-6
        # Check 12 random directions for fast exact verification
        for _ in range(12):
            d = rng.standard_normal(basis.n_params)
            d /= np.linalg.norm(d)
            jp, _ = eval_J(theta + eps * d)
            jm, _ = eval_J(theta - eps * d)
            fd = (jp - jm) / (2.0 * eps)
            an = float(g_analytic @ d)
            rel_err = abs(fd - an) / max(1.0, abs(an))
            self.assertLess(rel_err, 1e-6, f"FD={fd} vs analytic={an}")

    def test_large_drift_capture_exceeding_search_range_50(self) -> None:
        """Stage 0 must capture >70 px drift where MotionCorr search_range=50 fails."""
        ny, nx, n_frames = 512, 512, 10
        scene = _make_bandlimited_scene(ny, nx, seed=99)
        rng = np.random.Generator(np.random.PCG64(5))
        # Total drift ~78 px in x and -63 px in y!
        true_shifts = np.stack(
            [np.linspace(0.0, 78.0, n_frames), np.linspace(0.0, -63.0, n_frames)], axis=-1
        )
        frames = np.stack(
            [_shift_fourier(scene, true_shifts[t, 0], true_shifts[t, 1]) + 0.8 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)

        s0 = run_stage0_global(frames, pixel_size=1.0)
        est_f0 = s0.shifts - s0.shifts[0:1]
        err = np.hypot(est_f0[:, 0] - true_shifts[:, 0], est_f0[:, 1] - true_shifts[:, 1])
        self.assertLess(float(np.max(err)), 0.15, f"Max shift error on 78px drift: {err.max()}")

    def test_zero_motion_negative_control(self) -> None:
        """Zero-motion noisy movie must produce ~0 motion (within CRLB) and zero fixed-pattern bias."""
        ny, nx, n_frames = 512, 512, 12
        scene = _make_bandlimited_scene(ny, nx, seed=314)
        rng = np.random.Generator(np.random.PCG64(271))
        frames = np.stack(
            [scene + 2.0 * rng.standard_normal((ny, nx)) for _ in range(n_frames)], axis=0
        ).astype(np.float32)

        movie = MovieData(frames=frames, pixel_size=1.0, voltage=300.0, dose_per_frame=1.0)
        cfg = MotionCorrConfig(use_cuda=False, run_reconstruction=False, tile_size=192)
        res = run_motion_correction(movie, cfg)

        xs = np.linspace(16, nx - 17, 17)
        ys = np.linspace(16, ny - 17, 17)
        xx, yy = np.meshgrid(xs, ys)
        u = res.eval_field(xx.ravel(), yy.ravel(), gauge="centroid", convention="forward")
        g = res.basis.eval_global(res.stage2.theta)
        loc = u - g[:, None, :]
        rms_px = float(np.sqrt(np.mean(u[..., 0] ** 2 + u[..., 1] ** 2)))
        loc_rms_px = float(np.sqrt(np.mean(loc[..., 0] ** 2 + loc[..., 1] ** 2)))
        self.assertLess(rms_px, 0.04, f"Hallucinated motion on zero-motion control: RMS={rms_px} px")
        self.assertLess(loc_rms_px, 0.02, f"Hallucinated local motion: RMS={loc_rms_px} px")
        self.assertLess(res.stage1.fixed_pattern_rms_rel, 1e-3)

    def test_fixed_pattern_removal(self) -> None:
        """Static detector stripes on a moving movie must be isolated and removed."""
        ny, nx, n_frames = 256, 256, 16
        scene = _make_bandlimited_scene(ny, nx, seed=17)
        rng = np.random.Generator(np.random.PCG64(18))
        # Inject strong static column stripes (detector gain residual)
        cols = np.arange(nx)
        stripes = (0.8 * np.sin(2.0 * np.pi * cols / 16.0))[None, :].repeat(ny, axis=0)
        shifts = np.stack([np.linspace(0.0, 12.0, n_frames), np.linspace(0.0, -8.0, n_frames)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + stripes + 0.3 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)

        b_hat, rel_rms = estimate_fixed_pattern(frames, shifts - shifts.mean(axis=0))
        corr = float(np.corrcoef(b_hat.ravel(), stripes.ravel())[0, 1])
        self.assertGreater(corr, 0.90, f"Fixed pattern correlation too low: {corr}")
        self.assertGreater(rel_rms, 0.2)

    def test_stage3_single_pass_nyquist_mtf(self) -> None:
        """Stage 3 tiled Fourier warp must preserve high-k amplitude (MTF ~ 1.0)."""
        ny, nx, n_frames = 256, 256, 6
        yy, xx = np.mgrid[:ny, :nx].astype(np.float64)
        kx0, ky0 = 0.35, -0.22  # very high frequency near Nyquist!
        dx, dy = 0.37, -0.41
        # Frame t shows cos(2pi*(kx0*(x - t*dx) + ky0*(y - t*dy)))
        frames = np.stack(
            [np.cos(2.0 * np.pi * (kx0 * (xx - t * dx) + ky0 * (yy - t * dy))) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)
        true_ref = np.cos(2.0 * np.pi * (kx0 * xx + ky0 * yy))

        basis = build_displacement_basis(n_frames=n_frames, nx=nx, ny=ny, dose_per_frame=1.0)
        shifts = np.stack([np.arange(n_frames) * dx, np.arange(n_frames) * dy], axis=-1)
        theta = basis.pack_global_only(shifts)

        s3 = reconstruct_single_pass_cpu(
            frames=frames, basis=basis, theta=theta, Sigma_theta=None,
            do_dose_weighting=False, use_velocity_blur=False, use_uncertainty_envelope=False,
            gauge="frame0", fft_size=128, pad=16,
        )
        # Check interior amplitude transfer against true_ref
        sl = np.s_[32:-32, 32:-32]
        est = s3.micrograph_nodw[sl] / float(n_frames)
        ref = true_ref[sl]
        transfer = float(np.sum(est * ref) / np.sum(ref * ref))
        self.assertGreater(transfer, 0.995, f"High-k MTF transfer degraded: {transfer}")

    def test_cuda_parity_if_available(self) -> None:
        """If libnextgen_mc_cuda.so is built, verify CPU fp64 oracle vs CUDA parity."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")

        rng = np.random.Generator(np.random.PCG64(777))
        ny, nx, n_frames = 256, 256, 10
        scene = _make_bandlimited_scene(ny, nx, seed=55)
        shifts = np.stack([np.linspace(0.0, 5.2, n_frames), np.linspace(0.0, -3.7, n_frames)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + 0.6 * rng.standard_normal((ny, nx)) for t in range(n_frames)],
            axis=0,
        ).astype(np.float32)

        movie = MovieData(frames=frames, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2)
        cfg_cpu = MotionCorrConfig(use_cuda=False, tile_size=128, recon_fft_size=128, recon_pad=16)
        cfg_gpu = MotionCorrConfig(use_cuda=True, tile_size=128, recon_fft_size=128, recon_pad=16)

        res_cpu = run_motion_correction(movie, cfg_cpu)
        res_gpu = run_motion_correction(movie, cfg_gpu, cuda_backend=backend)
        self.assertEqual(res_gpu.backend, "cuda")

        # Compare displacement fields across full 17x17 lattice
        xs = np.linspace(16, nx - 17, 17)
        ys = np.linspace(16, ny - 17, 17)
        xx, yy = np.meshgrid(xs, ys)
        u_cpu = res_cpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        u_gpu = res_gpu.eval_field(xx.ravel(), yy.ravel(), gauge="frame0")
        max_u_diff = float(np.max(np.abs(u_cpu - u_gpu)))
        self.assertLess(max_u_diff, 1e-3, f"CPU vs CUDA field mismatch: {max_u_diff} px")

        # Compare Stage 3 reconstructed micrographs (interior)
        sl = np.s_[16:-16, 16:-16]
        dw_cpu = res_cpu.stage3.micrograph_dw[sl]
        dw_gpu = res_gpu.stage3.micrograph_dw[sl]
        rel_rmse = float(np.sqrt(np.mean((dw_cpu - dw_gpu) ** 2)) / (np.std(dw_cpu) + 1e-12))
        self.assertLess(rel_rmse, 2e-3, f"CPU vs CUDA Stage 3 DW relRMSE: {rel_rmse}")

        # Verify repeated stage1_tiles_and_power on same MovieSession frees prior buffers cleanly
        from research.nextgen_mc.stage1_weights import run_stage1
        with backend.open_session(frames) as sess:
            s1_a = run_stage1(frames, res_gpu.stage0.shifts, pixel_size=0.885, tile_size=128, cuda_backend=sess)
            s1_b = run_stage1(frames, res_gpu.stage0.shifts, pixel_size=0.885, tile_size=128, cuda_backend=sess)
            self.assertLess(float(np.max(np.abs(s1_a.W_eff - s1_b.W_eff))), 1e-6)

    def test_native_ingest_tiff_and_mrc_equivalence(self) -> None:
        """Native C++ TIFF (uncompressed, deflate, LZW) & MRC (modes 0/1/2/6) ingest
        must match tifffile / read_mrc bit-for-bit, including Y-flip and frame slicing."""
        import struct
        import tempfile
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.io import read_mrc

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")

        rng = np.random.Generator(np.random.PCG64(2026))
        nf, ny, nx = 6, 96, 112

        def _write_mrc_stack(path: Path, arr: np.ndarray, mode: int, apix: float) -> None:
            hdr = bytearray(1024)
            struct.pack_into("<4i", hdr, 0, arr.shape[2], arr.shape[1], arr.shape[0], mode)
            struct.pack_into("<3i", hdr, 28, arr.shape[2], arr.shape[1], arr.shape[0])
            struct.pack_into("<3f", hdr, 40, arr.shape[2] * apix, arr.shape[1] * apix, arr.shape[0] * apix)
            struct.pack_into("<3i", hdr, 64, 1, 2, 3)
            hdr[208:212] = b"MAP "
            hdr[212:216] = bytes([0x44, 0x41, 0x00, 0x00])
            with open(path, "wb") as f:
                f.write(hdr)
                f.write(np.ascontiguousarray(arr).tobytes())

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pool = backend.create_ingest_pool(n_threads=4)
            try:
                # 1. MRC modes 0 (int8), 1 (int16), 2 (float32), 6 (uint16) + frame slice
                mrc_cases = [
                    (0, rng.integers(-60, 60, size=(nf, ny, nx), dtype=np.int8)),
                    (1, rng.integers(-5000, 5000, size=(nf, ny, nx), dtype=np.int16)),
                    (2, rng.standard_normal((nf, ny, nx)).astype(np.float32)),
                    (6, rng.integers(0, 65000, size=(nf, ny, nx), dtype=np.uint16)),
                ]
                for idx, (mode, arr) in enumerate(mrc_cases):
                    mp = tdp / f"stack_m{mode}.mrcs"
                    _write_mrc_stack(mp, arr, mode=mode, apix=0.885)
                    ref, meta = read_mrc(mp)
                    hm = pool.read_sync(mp, first_frame=1, last_frame=-1, slot_idx=idx & 1)
                    got = np.array(hm.as_numpy_view(), dtype=np.float32, copy=True)
                    np.testing.assert_array_equal(got, ref)
                    self.assertAlmostEqual(hm.pixel_size, meta["pixel_size"], places=5)

                    # Frame slice [2..5] (1-based inclusive) via async prefetch
                    pool.prefetch_start(mp, first_frame=2, last_frame=5, slot_idx=(idx + 1) & 1)
                    hm_sl = pool.prefetch_wait()
                    got_sl = np.array(hm_sl.as_numpy_view(), dtype=np.float32, copy=True)
                    np.testing.assert_array_equal(got_sl, ref[1:5])

                # 2. TIFF stacks (Uncompressed, Deflate, LZW) vs tifffile + Y-flip
                try:
                    import tifffile
                except ImportError:
                    tifffile = None

                if tifffile is not None:
                    tiff_cases = [
                        ("none_f32.tiff", rng.standard_normal((nf, ny, nx)).astype(np.float32), None),
                        ("deflate_u16.tiff", rng.integers(0, 50000, size=(nf, ny, nx), dtype=np.uint16), "zlib"),
                        ("lzw_u8.tiff", rng.integers(0, 250, size=(nf, ny, nx), dtype=np.uint8), "lzw"),
                    ]
                    for idx, (fname, arr, comp) in enumerate(tiff_cases):
                        tp = tdp / fname
                        try:
                            tifffile.imwrite(str(tp), arr, compression=comp, rowsperstrip=16)
                        except Exception:
                            # Skip codec if optional imagecodecs encoder is absent
                            continue
                        raw_ref = tifffile.imread(str(tp))
                        ref_flipped = np.ascontiguousarray(raw_ref[:, ::-1, :], dtype=np.float32)
                        hm = pool.read_sync(tp, first_frame=1, last_frame=-1, slot_idx=idx & 1)
                        got = np.array(hm.as_numpy_view(), dtype=np.float32, copy=True)
                        np.testing.assert_array_equal(got, ref_flipped)

                # 3. Missing / corrupt files must fail cleanly (raise RuntimeError)
                with self.assertRaises(RuntimeError):
                    pool.read_sync(tdp / "does_not_exist.tiff", first_frame=1, last_frame=-1, slot_idx=0)
                bad_mrc = tdp / "truncated.mrcs"
                bad_mrc.write_bytes(b"\x00" * 100)
                with self.assertRaises(RuntimeError):
                    pool.read_sync(bad_mrc, first_frame=1, last_frame=-1, slot_idx=0)
            finally:
                pool.close()

    def test_gpu_hot_pixel_clean_matches_cpu(self) -> None:
        """GPU radix-median hot-pixel cleaning must match CPU clean_hot_pixels exactly."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.io import clean_hot_pixels

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")

        rng = np.random.Generator(np.random.PCG64(31415))
        frames = (10.0 + rng.standard_normal((12, 128, 128))).astype(np.float32)
        # Inject isolated hot/dead pixels and a small 2x2 hot cluster
        frames[:, 20, 30] += 80.0
        frames[:, 50, 60] -= 95.0
        frames[:, 90:92, 90:92] += 120.0

        cpu_clean, cpu_n_hot = clean_hot_pixels(frames, sigma_thresh=6.0, max_fraction=0.01)
        self.assertGreaterEqual(cpu_n_hot, 6)

        sess = backend.create_resident_session()
        try:
            gpu_n_hot = sess.load_frames_f32(frames, apply_gain=False, clean_hot=True)
            gpu_clean = sess.get_frames_f32()
        finally:
            sess.destroy()

        self.assertEqual(gpu_n_hot, cpu_n_hot)
        self.assertLess(float(np.max(np.abs(gpu_clean - cpu_clean))), 1e-5)

    def test_output_stems_never_collide(self) -> None:
        """Distinct movies must get distinct output stems, including a/movie vs a_movie."""
        from research.nextgen_mc.cli import _output_stems

        paths = [Path("a/movie.mrcs"), Path("b/movie.mrcs"), Path("a_movie.mrcs"), Path("c/other.tiff")]
        self.assertEqual(_output_stems(paths), ["a_movie", "b_movie", "a_movie_2", "other"])

    def test_native_ingest_rejects_multisample_tiff(self) -> None:
        """An RGB (SamplesPerPixel=3) TIFF must fail, not decode channels into rows."""
        import tempfile
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")
        try:
            import tifffile
        except ImportError:
            self.skipTest("tifffile not installed")
        rng = np.random.Generator(np.random.PCG64(77))
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "rgb_u16.tiff"
            tifffile.imwrite(str(tp), rng.integers(0, 60000, size=(2, 32, 40, 3), dtype=np.uint16),
                             photometric="rgb", rowsperstrip=8)
            pool = backend.create_ingest_pool(n_threads=2)
            try:
                with self.assertRaises(RuntimeError):
                    pool.read_sync(tp, first_frame=1, last_frame=-1, slot_idx=0)
            finally:
                pool.close()

    def test_stage0_resident_odd_width_falls_back_to_host(self) -> None:
        """ds == 1 with odd width cannot use resident Stage 0; frames=None must still work."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")
        ny, nx, nf = 256, 255, 10
        scene = _make_bandlimited_scene(ny, nx, seed=606)
        rng = np.random.Generator(np.random.PCG64(607))
        true_shifts = np.stack([np.linspace(0.0, 6.5, nf), np.linspace(0.0, -4.2, nf)], axis=-1)
        frames = np.stack(
            [_shift_fourier(scene, true_shifts[t, 0], true_shifts[t, 1]) + 0.5 * rng.standard_normal((ny, nx)) for t in range(nf)],
            axis=0,
        ).astype(np.float32)
        s0_cpu = run_stage0_global(frames, pixel_size=0.885, do_fine_refine=True, cuda_backend=None)
        with backend.open_session(frames) as sess:
            s0_res = run_stage0_global(None, pixel_size=0.885, do_fine_refine=True, cuda_backend=sess)
        self.assertLess(float(np.max(np.abs(s0_cpu.shifts - s0_res.shifts))), 1e-3)

    def test_odd_height_fixed_pattern_cuda_matches_numpy(self) -> None:
        """Odd heights: the CUDA fixed-pattern separation must use NumPy's frequency signs.

        Row (ny-1)/2 of an odd-height transform is a positive frequency; treating it as
        negative corrupts the map (RMSE ~2.5e-3 at 129 rows vs ~1e-7 for the even control).
        """
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.stage1_weights import estimate_fixed_pattern

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")
        nx, nf = 128, 8
        for ny in (129, 128):
            scene = _make_bandlimited_scene(ny, nx, seed=1290)
            shifts = np.stack([np.linspace(0.0, 5.3, nf), np.linspace(0.0, -3.7, nf)], axis=-1)
            yy, xx = np.mgrid[0:ny, 0:nx]
            pattern = 0.3 * np.sin(2 * np.pi * (17 * yy / ny + 5 * xx / nx)) + 0.2 * np.cos(2 * np.pi * 64 * yy / ny)
            frames = np.stack(
                [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + pattern for t in range(nf)], axis=0
            ).astype(np.float32)
            b_cpu, _ = estimate_fixed_pattern(frames, shifts)
            b_gpu, _ = backend.estimate_fixed_pattern(frames, shifts)
            rmse = float(np.sqrt(np.mean((np.asarray(b_cpu, np.float64) - np.asarray(b_gpu, np.float64)) ** 2)))
            self.assertLess(rmse, 1e-5, f"ny={ny}: CPU vs CUDA fixed-pattern RMSE {rmse:.3e}")

    def test_stage0_cuda_matches_numpy(self) -> None:
        """Full GPU Stage 0 (pairwise + fine LOO Fourier refine) must match NumPy Stage 0."""
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")

        ny, nx, nf = 512, 512, 12
        scene = _make_bandlimited_scene(ny, nx, seed=404)
        rng = np.random.Generator(np.random.PCG64(505))
        true_shifts = np.stack(
            [np.linspace(0.0, 28.5, nf), np.linspace(0.0, -19.2, nf)], axis=-1
        )
        frames = np.stack(
            [_shift_fourier(scene, true_shifts[t, 0], true_shifts[t, 1]) + 0.7 * rng.standard_normal((ny, nx)) for t in range(nf)],
            axis=0,
        ).astype(np.float32)

        s0_cpu = run_stage0_global(frames, pixel_size=0.885, do_fine_refine=True, cuda_backend=None)
        with backend.open_session(frames) as sess:
            s0_gpu = run_stage0_global(None, pixel_size=0.885, do_fine_refine=True, cuda_backend=sess)

        max_coarse_diff = float(np.max(np.abs(s0_cpu.coarse_shifts - s0_gpu.coarse_shifts)))
        max_fine_diff = float(np.max(np.abs(s0_cpu.shifts - s0_gpu.shifts)))
        self.assertLess(max_coarse_diff, 1e-2, f"Stage 0 coarse GPU vs CPU diff: {max_coarse_diff}")
        self.assertLess(max_fine_diff, 1e-3, f"Stage 0 fine GPU vs CPU diff: {max_fine_diff}")
        est_f0 = s0_gpu.shifts - s0_gpu.shifts[0:1]
        self.assertLess(float(np.max(np.abs(est_f0 - true_shifts))), 0.1)

    def test_resident_batch_driver_overlapped_parity(self) -> None:
        """Multi-movie overlapped CUDA driver (prefetch + async H2D + fast MRC write +
        duplicate stem disambiguation) must match single-movie CPU reference."""
        import struct
        import tempfile
        from research.nextgen_mc.cli import run_movie_batch_cuda
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        from research.nextgen_mc.io import read_mrc

        backend = get_cuda_backend(device_id=0)
        if backend is None:
            self.skipTest("libnextgen_mc_cuda.so not built on this host")

        ny, nx, nf = 256, 256, 10
        scene = _make_bandlimited_scene(ny, nx, seed=808)
        rng = np.random.Generator(np.random.PCG64(909))

        def _write_f32_mrcs(path: Path, arr: np.ndarray, apix: float) -> None:
            hdr = bytearray(1024)
            struct.pack_into("<4i", hdr, 0, arr.shape[2], arr.shape[1], arr.shape[0], 2)
            struct.pack_into("<3i", hdr, 28, arr.shape[2], arr.shape[1], arr.shape[0])
            struct.pack_into("<3f", hdr, 40, arr.shape[2] * apix, arr.shape[1] * apix, arr.shape[0] * apix)
            struct.pack_into("<3i", hdr, 64, 1, 2, 3)
            hdr[208:212] = b"MAP "
            hdr[212:216] = bytes([0x44, 0x41, 0x00, 0x00])
            with open(path, "wb") as f:
                f.write(hdr)
                f.write(np.ascontiguousarray(arr, dtype=np.float32).tobytes())

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            movie_paths = []
            cpu_refs = []
            for idx, (dx, dy) in enumerate([(4.5, -3.1), (-2.8, 5.2)]):
                shifts = np.stack([np.linspace(0.0, dx, nf), np.linspace(0.0, dy, nf)], axis=-1)
                frames = np.stack(
                    [_shift_fourier(scene, shifts[t, 0], shifts[t, 1]) + 0.5 * rng.standard_normal((ny, nx)) for t in range(nf)],
                    axis=0,
                ).astype(np.float32)
                sub = tdp / f"s0{idx}"
                sub.mkdir()
                # Deliberately identical basename "movie.mrcs" to exercise stem disambiguation
                mp = sub / "movie.mrcs"
                _write_f32_mrcs(mp, frames, apix=0.885)
                movie_paths.append(mp)

                cfg_cpu = MotionCorrConfig(use_cuda=False, tile_size=128, recon_fft_size=128, recon_pad=16)
                cpu_refs.append(
                    run_motion_correction(MovieData(frames=frames, pixel_size=0.885, voltage=300.0, dose_per_frame=1.2), cfg_cpu)
                )

            outdir = tdp / "out"
            cfg_gpu = MotionCorrConfig(use_cuda=True, tile_size=128, recon_fft_size=128, recon_pad=16)
            recs = run_movie_batch_cuda(
                movie_paths=movie_paths,
                outdir=outdir,
                cfg=cfg_gpu,
                apix=0.885,
                voltage=300.0,
                dose_per_frame=1.2,
                save_noDW=True,
                enable_prefetch=True,
                quiet=True,
            )
            self.assertEqual(len(recs), 2)
            # STAR emission must leave batch pixels unchanged and describe the
            # same model as the per-movie writer, including duplicate stems.
            from research.nextgen_mc.relion_io import write_relion_motion_star
            from research.nextgen_mc.pipeline import run_motion_correction_on_session
            from unittest.mock import patch
            import research.nextgen_mc.cli as cli
            seen = []
            def capture(*args, **kwargs):
                result = run_motion_correction_on_session(*args, **kwargs)
                seen.append(result)
                return result
            star_out = tdp / "star_out"
            with patch.object(cli, "run_motion_correction_on_session", side_effect=capture):
                run_movie_batch_cuda(
                    movie_paths, star_out, cfg_gpu, .885, 300., 1.2,
                    save_noDW=True, quiet=True, write_relion_star=True,
                )
            manifest = (star_out / "corrected_micrographs.star").read_text()
            self.assertIn("data_micrographs", manifest)
            # Importing from a RELION project elsewhere must resolve all files.
            for stem in ("s00_movie", "s01_movie"):
                for suffix in (".mrc", "_noDW.mrc", ".star"):
                    path = (star_out / f"{stem}{suffix}").resolve()
                    self.assertTrue(path.is_file())
                    self.assertIn(str(path), manifest)
            for idx, result in enumerate(seen):
                stem = f"s0{idx}_movie"
                expected = tdp / f"expected{idx}.star"
                write_relion_motion_star(
                    expected, movie_paths[idx], result.basis, result.stage2.theta,
                    .885, 300., 1.2, gauge=cfg_gpu.output_gauge,
                )
                self.assertEqual(expected.read_bytes(), (star_out / f"{stem}.star").read_bytes())
                # Also fit the independently executed per-movie CUDA result.
                raw, _ = read_mrc(movie_paths[idx])
                single = run_motion_correction(
                    MovieData(frames=raw, pixel_size=.885, voltage=300., dose_per_frame=1.2),
                    cfg_gpu,
                )
                from research.nextgen_mc.relion_io import fit_third_order_poly_model
                batch_fit = fit_third_order_poly_model(result.basis, result.stage2.theta, .885)
                single_fit = fit_third_order_poly_model(single.basis, single.stage2.theta, .885)
                np.testing.assert_allclose(batch_fit.global_shift_x, single_fit.global_shift_x, atol=2e-3)
                np.testing.assert_allclose(batch_fit.global_shift_y, single_fit.global_shift_y, atol=2e-3)
                np.testing.assert_allclose(batch_fit.coeff_x, single_fit.coeff_x, atol=2e-3)
                np.testing.assert_allclose(batch_fit.coeff_y, single_fit.coeff_y, atol=2e-3)
                for original, emitted in [(f"{stem}_DW.mrc", f"{stem}.mrc"),
                                          (f"{stem}.mrc", f"{stem}_noDW.mrc")]:
                    before, _ = read_mrc(outdir / original)
                    after, _ = read_mrc(star_out / emitted)
                    np.testing.assert_allclose(after, before, rtol=3e-5, atol=3e-5)
            from dataclasses import replace
            no_dw = tdp / "no_dw"
            run_movie_batch_cuda(
                movie_paths[:1], no_dw, replace(cfg_gpu, do_dose_weighting=False),
                .885, 300., 1.2, save_noDW=True, quiet=True, write_relion_star=True,
            )
            self.assertTrue((no_dw / "movie.mrc").is_file())
            self.assertFalse((no_dw / "movie_noDW.mrc").exists())
            self.assertIn(str((no_dw / "movie.mrc").resolve()),
                          (no_dw / "corrected_micrographs.star").read_text())
            sl = np.s_[16:-16, 16:-16]
            for idx, ref in enumerate(cpu_refs):
                dw_path = outdir / f"s0{idx}_movie_DW.mrc"
                nodw_path = outdir / f"s0{idx}_movie.mrc"
                self.assertTrue(dw_path.exists())
                self.assertTrue(nodw_path.exists())
                dw_gpu, _ = read_mrc(dw_path)
                dw_cpu = ref.stage3.micrograph_dw
                rel_rmse = float(np.sqrt(np.mean((dw_gpu[0][sl] - dw_cpu[sl]) ** 2)) / (np.std(dw_cpu[sl]) + 1e-12))
                self.assertLess(rel_rmse, 2e-3, f"Batch movie {idx} DW relRMSE vs CPU: {rel_rmse}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
