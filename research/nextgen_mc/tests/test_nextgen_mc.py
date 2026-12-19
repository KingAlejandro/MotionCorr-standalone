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


if __name__ == "__main__":
    unittest.main(verbosity=2)
