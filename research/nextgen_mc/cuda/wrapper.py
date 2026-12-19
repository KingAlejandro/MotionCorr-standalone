"""ctypes wrapper for libnextgen_mc_cuda.so."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Literal, Optional, Tuple

import numpy as np

from ..basis import DisplacementBasis
from ..stage1_weights import TileGeometry, equivalent_300kv_doses, grant_grigorieff_amp
from ..stage3_reconstruct import Stage3Result, _build_recon_tile_plan, compute_coverage_mask

_c_float_p = ctypes.POINTER(ctypes.c_float)
_c_double_p = ctypes.POINTER(ctypes.c_double)
_c_int_p = ctypes.POINTER(ctypes.c_int)


class CudaBackend:
    """Thin ctypes interface to libnextgen_mc_cuda.so."""

    def __init__(self, lib_path: Path, device_id: int = 0) -> None:
        self.lib_path = Path(lib_path)
        self.lib = ctypes.CDLL(str(self.lib_path))
        self._configure_signatures()
        rc = self.lib.ngmc_set_device(int(device_id))
        if rc != 0:
            raise RuntimeError(f"ngmc_set_device({device_id}) failed with rc={rc}")
        self.device_id = int(device_id)

    def _configure_signatures(self) -> None:
        self.lib.ngmc_set_device.argtypes = [ctypes.c_int]
        self.lib.ngmc_set_device.restype = ctypes.c_int

        self.lib.ngmc_stage0_pairwise_cuda.argtypes = [
            _c_float_p, _c_float_p, _c_double_p, _c_int_p, _c_int_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_float, ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_stage0_pairwise_cuda.restype = ctypes.c_int

        self.lib.ngmc_fixed_pattern_cuda.argtypes = [
            _c_float_p, _c_double_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_float, _c_float_p,
        ]
        self.lib.ngmc_fixed_pattern_cuda.restype = ctypes.c_int

        self.lib.ngmc_extract_tile_spectra_cuda.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_int_p, _c_int_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p,
        ]
        self.lib.ngmc_extract_tile_spectra_cuda.restype = ctypes.c_int

        self.lib.ngmc_stage2_create.argtypes = [
            _c_float_p, _c_float_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_stage2_create.restype = ctypes.c_void_p

        self.lib.ngmc_stage2_eval.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_stage2_eval.restype = ctypes.c_int

        self.lib.ngmc_stage2_destroy.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_stage2_destroy.restype = None

        self.lib.ngmc_stage3_reconstruct_cuda.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_stage3_reconstruct_cuda.restype = ctypes.c_int

        # GPU-resident MovieGPUSession API
        self.lib.ngmc_session_create.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_create.restype = ctypes.c_void_p

        self.lib.ngmc_session_destroy.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_session_destroy.restype = None

        self.lib.ngmc_session_downsample.argtypes = [
            ctypes.c_void_p, ctypes.c_int, _c_float_p,
        ]
        self.lib.ngmc_session_downsample.restype = ctypes.c_int

        self.lib.ngmc_session_fixed_pattern.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_float_p, ctypes.c_float, _c_float_p,
        ]
        self.lib.ngmc_session_fixed_pattern.restype = ctypes.c_int

        self.lib.ngmc_session_stage1_tiles_and_power.argtypes = [
            ctypes.c_void_p, _c_float_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, _c_float_p,
            _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_float_p, _c_double_p,
            _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage1_tiles_and_power.restype = ctypes.c_int

        self.lib.ngmc_session_set_weights.argtypes = [ctypes.c_void_p, _c_float_p]
        self.lib.ngmc_session_set_weights.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_eval.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_eval.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_reconstruct.argtypes = [
            ctypes.c_void_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_reconstruct.restype = ctypes.c_int

    def stage0_pairwise(
        self,
        win_frames: np.ndarray,
        bp: np.ndarray,
        pair_i: np.ndarray,
        pair_j: np.ndarray,
        ds: float,
        eps_white: float,
        init_shifts: Optional[np.ndarray] = None,
        r_search: int = 0,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        wf = np.ascontiguousarray(win_frames, dtype=np.float32)
        bp_c = np.ascontiguousarray(bp, dtype=np.float32)
        pi = np.ascontiguousarray(pair_i, dtype=np.int32)
        pj = np.ascontiguousarray(pair_j, dtype=np.int32)
        n_frames, ny, nx = wf.shape
        n_pairs = len(pi)
        dx = np.empty(n_pairs, dtype=np.float64)
        dy = np.empty(n_pairs, dtype=np.float64)
        psr = np.empty(n_pairs, dtype=np.float64)

        sh_ptr = _c_double_p()
        sh_arr = None
        if init_shifts is not None:
            sh_arr = np.ascontiguousarray(init_shifts, dtype=np.float64)
            sh_ptr = sh_arr.ctypes.data_as(_c_double_p)

        rc = self.lib.ngmc_stage0_pairwise_cuda(
            wf.ctypes.data_as(_c_float_p),
            bp_c.ctypes.data_as(_c_float_p),
            sh_ptr,
            pi.ctypes.data_as(_c_int_p),
            pj.ctypes.data_as(_c_int_p),
            n_frames, ny, nx, n_pairs,
            float(ds), float(eps_white), int(r_search),
            dx.ctypes.data_as(_c_double_p),
            dy.ctypes.data_as(_c_double_p),
            psr.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage0_pairwise_cuda failed with rc={rc}")
        return dx, dy, psr

    def estimate_fixed_pattern(
        self,
        frames: np.ndarray,
        global_shifts: np.ndarray,
        wiener_thresh: float = 2.5,
    ) -> Tuple[np.ndarray, float]:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, ny, nx = fr.shape
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)
        shift_span = float(max(np.ptp(sh[:, 0]), np.ptp(sh[:, 1])))
        if shift_span < 0.25 or n_frames < 3:
            return np.zeros((ny, nx), dtype=np.float32), 0.0
        means = np.ascontiguousarray(
            fr.mean(axis=(1, 2), dtype=np.float64), dtype=np.float32
        )
        b_map = np.empty((ny, nx), dtype=np.float32)
        rc = self.lib.ngmc_fixed_pattern_cuda(
            fr.ctypes.data_as(_c_float_p),
            sh.ctypes.data_as(_c_double_p),
            means.ctypes.data_as(_c_float_p),
            n_frames, ny, nx,
            float(wiener_thresh),
            b_map.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_fixed_pattern_cuda failed with rc={rc}")
        frame_std = float(np.std(fr[0], dtype=np.float64)) + 1e-12
        rel_rms = float(np.sqrt(np.mean(b_map.astype(np.float64) ** 2))) / frame_std
        return b_map, rel_rms

    def extract_tile_spectra(
        self,
        frames: np.ndarray,
        geom: TileGeometry,
        k_max: float,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, H, W = fr.shape
        th, tw = geom.tile_h, geom.tile_w
        ky_full = np.fft.fftfreq(th)
        kx_full = np.fft.rfftfreq(tw)
        ky_idx = np.ascontiguousarray(np.nonzero(np.abs(ky_full) <= k_max)[0], dtype=np.int32)
        kx_idx = np.ascontiguousarray(np.nonzero(kx_full <= k_max)[0], dtype=np.int32)
        nky, nkx = len(ky_idx), len(kx_idx)
        n_tiles = len(geom.y0s)

        y0s = np.ascontiguousarray(geom.y0s, dtype=np.int32)
        x0s = np.ascontiguousarray(geom.x0s, dtype=np.int32)
        win = np.ascontiguousarray(geom.window, dtype=np.float32)
        out = np.empty((n_tiles, n_frames, nky, nkx), dtype=np.complex64)

        rc = self.lib.ngmc_extract_tile_spectra_cuda(
            fr.ctypes.data_as(_c_float_p),
            n_frames, H, W,
            y0s.ctypes.data_as(_c_int_p),
            x0s.ctypes.data_as(_c_int_p),
            n_tiles, th, tw,
            win.ctypes.data_as(_c_float_p),
            ky_idx.ctypes.data_as(_c_int_p), nky,
            kx_idx.ctypes.data_as(_c_int_p), nkx,
            out.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_extract_tile_spectra_cuda failed with rc={rc}")
        return out, kx_full[kx_idx], ky_full[ky_idx]

    def create_stage2_context(
        self,
        F_tiles: np.ndarray,
        kx: np.ndarray,
        ky: np.ndarray,
        dose_amp: np.ndarray,
        W_eff: np.ndarray,
    ) -> Tuple[int, int, int]:
        F_c = np.ascontiguousarray(F_tiles, dtype=np.complex64)
        n_tiles, n_frames, nky, nkx = F_c.shape
        kx2d = np.broadcast_to(kx[None, :], (nky, nkx))
        ky2d = np.broadcast_to(ky[:, None], (nky, nkx))
        kx_f = np.ascontiguousarray(kx2d.ravel(), dtype=np.float32)
        ky_f = np.ascontiguousarray(ky2d.ravel(), dtype=np.float32)
        a_f = np.ascontiguousarray(dose_amp.reshape(n_frames, -1), dtype=np.float32)
        w_f = np.ascontiguousarray(W_eff.ravel(), dtype=np.float32)

        ptr = self.lib.ngmc_stage2_create(
            F_c.ctypes.data_as(_c_float_p),
            kx_f.ctypes.data_as(_c_float_p),
            ky_f.ctypes.data_as(_c_float_p),
            a_f.ctypes.data_as(_c_float_p),
            w_f.ctypes.data_as(_c_float_p),
            n_tiles, n_frames, nky, nkx,
        )
        if not ptr:
            raise RuntimeError("ngmc_stage2_create returned NULL")
        return (ptr, n_tiles, n_frames)

    def eval_stage2(
        self,
        ctx: Tuple[int, int, int],
        u_wt: np.ndarray,
        rho_wt: np.ndarray,
    ) -> Tuple[float, np.ndarray, np.ndarray]:
        ptr, n_tiles, n_frames = ctx
        u_c = np.ascontiguousarray(u_wt, dtype=np.float64)
        r_c = np.ascontiguousarray(rho_wt, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad_u = np.empty((n_tiles, n_frames, 2), dtype=np.float64)
        scores = np.empty((n_tiles, n_frames), dtype=np.float64)
        rc = self.lib.ngmc_stage2_eval(
            ctypes.c_void_p(ptr),
            u_c.ctypes.data_as(_c_double_p),
            r_c.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
            grad_u.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage2_eval failed with rc={rc}")
        return float(obj.value), grad_u, scores

    def destroy_stage2_context(self, ctx: Tuple[int, int, int]) -> None:
        ptr, _, _ = ctx
        if ptr:
            self.lib.ngmc_stage2_destroy(ctypes.c_void_p(ptr))

    def reconstruct_single_pass(
        self,
        frames: np.ndarray,
        basis: DisplacementBasis,
        theta: np.ndarray,
        Sigma_theta: Optional[np.ndarray],
        pixel_size: float = 0.885,
        voltage: float = 300.0,
        dose_per_frame: float = 1.0,
        pre_exposure: float = 0.0,
        do_dose_weighting: bool = True,
        use_velocity_blur: bool = True,
        use_uncertainty_envelope: bool = True,
        gauge: Literal["centroid", "frame0"] = "centroid",
        fft_size: int = 256,
        pad: int = 32,
    ) -> Stage3Result:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, ny, nx = fr.shape
        c0y_arr, c0x_arr, syn_win, fft_size, pad = _build_recon_tile_plan(
            ny, nx, fft_size=fft_size, pad=pad
        )
        hann_w = fft_size - 2 * pad
        stride = hann_w // 2
        n_tiles = len(c0y_arr)

        centers_x = c0x_arr.astype(np.float64) + 0.5 * hann_w
        centers_y = c0y_arr.astype(np.float64) + 0.5 * hann_w

        # (N, W, 2) -> transpose to (W, N, 2)
        u_wn = basis.eval_field(theta, centers_x, centers_y, gauge=gauge).transpose(1, 0, 2)
        v_wn = basis.eval_velocities(theta, centers_x, centers_y).transpose(1, 0, 2)
        u_int = np.ascontiguousarray(np.rint(u_wn), dtype=np.int32)
        u_frac = np.ascontiguousarray(u_wn - u_int.astype(np.float64), dtype=np.float32)
        vel = np.ascontiguousarray(v_wn, dtype=np.float32)

        if use_uncertainty_envelope and Sigma_theta is not None:
            cov_nw = basis.point_displacement_covariance(
                Sigma_theta, centers_x, centers_y, gauge=gauge
            )  # (N, W, 2, 2)
            cov3 = np.stack(
                [cov_nw[:, :, 0, 0], cov_nw[:, :, 0, 1], cov_nw[:, :, 1, 1]], axis=-1
            ).transpose(1, 0, 2)
            cov3 = np.ascontiguousarray(cov3, dtype=np.float32)
            use_unc_flag = 1
        else:
            cov3 = np.zeros((n_tiles, n_frames, 3), dtype=np.float32)
            use_unc_flag = 0

        ky = np.fft.fftfreq(fft_size)[:, None]
        kx = np.fft.rfftfreq(fft_size)[None, :]
        k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
        if do_dose_weighting and dose_per_frame > 0.0:
            doses_300 = equivalent_300kv_doses(
                n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
            )
            H_dose = np.ascontiguousarray(
                grant_grigorieff_amp(k_inv_ang, doses_300), dtype=np.float32
            )
        else:
            H_dose = np.ones((n_frames, fft_size, fft_size // 2 + 1), dtype=np.float32)

        out_nodw = np.empty((ny, nx), dtype=np.float32)
        out_dw = np.empty((ny, nx), dtype=np.float32)

        rc = self.lib.ngmc_stage3_reconstruct_cuda(
            fr.ctypes.data_as(_c_float_p),
            n_frames, ny, nx,
            np.ascontiguousarray(c0y_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            np.ascontiguousarray(c0x_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            n_tiles,
            np.ascontiguousarray(syn_win, dtype=np.float32).ctypes.data_as(_c_float_p),
            H_dose.ctypes.data_as(_c_float_p),
            u_int.ctypes.data_as(_c_int_p),
            u_frac.ctypes.data_as(_c_float_p),
            vel.ctypes.data_as(_c_float_p),
            cov3.ctypes.data_as(_c_float_p),
            fft_size, pad, 1 if use_velocity_blur else 0, use_unc_flag,
            out_nodw.ctypes.data_as(_c_float_p),
            out_dw.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage3_reconstruct_cuda failed with rc={rc}")

        cov_mask = compute_coverage_mask(basis, theta, gauge=gauge)
        return Stage3Result(
            micrograph_dw=out_dw,
            micrograph_nodw=out_nodw,
            coverage_mask=cov_mask,
            tile_fft_size=fft_size,
            tile_stride=stride,
            n_tiles=n_tiles,
        )

    # ------------------------------------------------------------------
    # GPU-resident MovieSession: single H2D upload across Stages 0..3
    # ------------------------------------------------------------------
    def open_session(self, frames: np.ndarray) -> "MovieSession":
        return MovieSession(self, frames)


class MovieSession:
    """GPU-resident movie session avoiding redundant PCIe H2D/D2H transfers."""

    def __init__(self, backend: CudaBackend, frames: np.ndarray) -> None:
        self.backend = backend
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        self.n_frames, self.ny, self.nx = fr.shape
        self.frame_means = np.ascontiguousarray(
            fr.mean(axis=(1, 2), dtype=np.float64), dtype=np.float32
        )
        self.frame0_std = float(np.std(fr[0], dtype=np.float64)) + 1e-12
        self.ptr = backend.lib.ngmc_session_create(
            fr.ctypes.data_as(_c_float_p), self.n_frames, self.ny, self.nx
        )
        if not self.ptr:
            raise RuntimeError("ngmc_session_create failed")
        self.n_tiles = 0

    def close(self) -> None:
        if self.ptr:
            self.backend.lib.ngmc_session_destroy(ctypes.c_void_p(self.ptr))
            self.ptr = 0

    def __enter__(self) -> "MovieSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def stage0_pairwise(self, *args, **kwargs):
        return self.backend.stage0_pairwise(*args, **kwargs)

    def downsample_frames(self, frames: np.ndarray, ds: int) -> np.ndarray:
        ny_d = (self.ny // ds) & ~1
        nx_d = (self.nx // ds) & ~1
        if ny_d < 2:
            ny_d = self.ny // ds
        if nx_d < 2:
            nx_d = self.nx // ds
        out = np.empty((self.n_frames, ny_d, nx_d), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_downsample(
            ctypes.c_void_p(self.ptr), int(ds), out.ctypes.data_as(_c_float_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_downsample failed: rc={rc}")
        return out

    def estimate_fixed_pattern(
        self, frames: np.ndarray, global_shifts: np.ndarray, wiener_thresh: float = 2.5
    ) -> Tuple[np.ndarray, float]:
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)
        shift_span = float(max(np.ptp(sh[:, 0]), np.ptp(sh[:, 1])))
        if shift_span < 0.25 or self.n_frames < 3:
            return np.zeros((self.ny, self.nx), dtype=np.float32), 0.0
        b_map = np.empty((self.ny, self.nx), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_fixed_pattern(
            ctypes.c_void_p(self.ptr),
            sh.ctypes.data_as(_c_double_p),
            self.frame_means.ctypes.data_as(_c_float_p),
            float(wiener_thresh),
            b_map.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_fixed_pattern failed: rc={rc}")
        rel_rms = float(np.sqrt(np.mean(b_map.astype(np.float64) ** 2))) / self.frame0_std
        return b_map, rel_rms

    def stage1_tiles_and_power(
        self,
        geom: TileGeometry,
        k_max: float,
        dose_amp_fn,
        global_shifts: np.ndarray,
        b_map: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        th, tw = geom.tile_h, geom.tile_w
        ky_full = np.fft.fftfreq(th)
        kx_full = np.fft.rfftfreq(tw)
        ky_idx = np.ascontiguousarray(np.nonzero(np.abs(ky_full) <= k_max)[0], dtype=np.int32)
        kx_idx = np.ascontiguousarray(np.nonzero(kx_full <= k_max)[0], dtype=np.int32)
        kx = kx_full[kx_idx]
        ky = ky_full[ky_idx]
        nky, nkx = len(ky), len(kx)
        n_tiles = len(geom.y0s)
        self.n_tiles = n_tiles

        dose_amp = np.ascontiguousarray(dose_amp_fn(kx, ky), dtype=np.float32)
        kx2d = np.ascontiguousarray(np.broadcast_to(kx[None, :], (nky, nkx)).ravel(), dtype=np.float32)
        ky2d = np.ascontiguousarray(np.broadcast_to(ky[:, None], (nky, nkx)).ravel(), dtype=np.float32)
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)

        b_ptr = _c_float_p()
        b_arr = None
        if b_map is not None:
            b_arr = np.ascontiguousarray(b_map, dtype=np.float32)
            b_ptr = b_arr.ctypes.data_as(_c_float_p)

        S_raw = np.empty((nky, nkx), dtype=np.float64)
        P_raw = np.empty((nky, nkx), dtype=np.float64)

        rc = self.backend.lib.ngmc_session_stage1_tiles_and_power(
            ctypes.c_void_p(self.ptr),
            b_ptr,
            np.ascontiguousarray(geom.y0s, dtype=np.int32).ctypes.data_as(_c_int_p),
            np.ascontiguousarray(geom.x0s, dtype=np.int32).ctypes.data_as(_c_int_p),
            n_tiles, th, tw,
            np.ascontiguousarray(geom.window, dtype=np.float32).ctypes.data_as(_c_float_p),
            ky_idx.ctypes.data_as(_c_int_p), nky,
            kx_idx.ctypes.data_as(_c_int_p), nkx,
            kx2d.ctypes.data_as(_c_float_p),
            ky2d.ctypes.data_as(_c_float_p),
            dose_amp.reshape(self.n_frames, -1).ctypes.data_as(_c_float_p),
            sh.ctypes.data_as(_c_double_p),
            S_raw.ctypes.data_as(_c_double_p),
            P_raw.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage1_tiles_and_power failed: rc={rc}")
        return kx, ky, dose_amp, S_raw, P_raw

    def create_stage2_context(self, F_tiles, kx, ky, dose_amp, W_eff):
        w_f = np.ascontiguousarray(W_eff.ravel(), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_set_weights(
            ctypes.c_void_p(self.ptr), w_f.ctypes.data_as(_c_float_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_set_weights failed: rc={rc}")
        return ("session", self.n_tiles, self.n_frames)

    def eval_stage2(self, ctx, u_wt: np.ndarray, rho_wt: np.ndarray):
        _, n_tiles, n_frames = ctx
        u_c = np.ascontiguousarray(u_wt, dtype=np.float64)
        r_c = np.ascontiguousarray(rho_wt, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad_u = np.empty((n_tiles, n_frames, 2), dtype=np.float64)
        scores = np.empty((n_tiles, n_frames), dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage2_eval(
            ctypes.c_void_p(self.ptr),
            u_c.ctypes.data_as(_c_double_p),
            r_c.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
            grad_u.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_eval failed: rc={rc}")
        return float(obj.value), grad_u, scores

    def destroy_stage2_context(self, ctx) -> None:
        pass  # Freed when MovieSession closes

    def reconstruct_single_pass(
        self,
        frames: np.ndarray,
        basis: DisplacementBasis,
        theta: np.ndarray,
        Sigma_theta: Optional[np.ndarray],
        pixel_size: float = 0.885,
        voltage: float = 300.0,
        dose_per_frame: float = 1.0,
        pre_exposure: float = 0.0,
        do_dose_weighting: bool = True,
        use_velocity_blur: bool = True,
        use_uncertainty_envelope: bool = True,
        gauge: Literal["centroid", "frame0"] = "centroid",
        fft_size: int = 256,
        pad: int = 32,
    ) -> Stage3Result:
        c0y_arr, c0x_arr, syn_win, fft_size, pad = _build_recon_tile_plan(
            self.ny, self.nx, fft_size=fft_size, pad=pad
        )
        hann_w = fft_size - 2 * pad
        stride = hann_w // 2
        n_tiles = len(c0y_arr)
        centers_x = c0x_arr.astype(np.float64) + 0.5 * hann_w
        centers_y = c0y_arr.astype(np.float64) + 0.5 * hann_w

        u_wn = basis.eval_field(theta, centers_x, centers_y, gauge=gauge).transpose(1, 0, 2)
        v_wn = basis.eval_velocities(theta, centers_x, centers_y).transpose(1, 0, 2)
        u_int = np.ascontiguousarray(np.rint(u_wn), dtype=np.int32)
        u_frac = np.ascontiguousarray(u_wn - u_int.astype(np.float64), dtype=np.float32)
        vel = np.ascontiguousarray(v_wn, dtype=np.float32)

        if use_uncertainty_envelope and Sigma_theta is not None:
            cov_nw = basis.point_displacement_covariance(
                Sigma_theta, centers_x, centers_y, gauge=gauge
            )
            cov3 = np.stack(
                [cov_nw[:, :, 0, 0], cov_nw[:, :, 0, 1], cov_nw[:, :, 1, 1]], axis=-1
            ).transpose(1, 0, 2)
            cov3 = np.ascontiguousarray(cov3, dtype=np.float32)
            use_unc_flag = 1
        else:
            cov3 = np.zeros((n_tiles, self.n_frames, 3), dtype=np.float32)
            use_unc_flag = 0

        ky = np.fft.fftfreq(fft_size)[:, None]
        kx = np.fft.rfftfreq(fft_size)[None, :]
        k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
        if do_dose_weighting and dose_per_frame > 0.0:
            doses_300 = equivalent_300kv_doses(
                self.n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
            )
            H_dose = np.ascontiguousarray(
                grant_grigorieff_amp(k_inv_ang, doses_300), dtype=np.float32
            )
        else:
            H_dose = np.ones((self.n_frames, fft_size, fft_size // 2 + 1), dtype=np.float32)

        out_nodw = np.empty((self.ny, self.nx), dtype=np.float32)
        out_dw = np.empty((self.ny, self.nx), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_stage3_reconstruct(
            ctypes.c_void_p(self.ptr),
            np.ascontiguousarray(c0y_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            np.ascontiguousarray(c0x_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            n_tiles,
            np.ascontiguousarray(syn_win, dtype=np.float32).ctypes.data_as(_c_float_p),
            H_dose.ctypes.data_as(_c_float_p),
            u_int.ctypes.data_as(_c_int_p),
            u_frac.ctypes.data_as(_c_float_p),
            vel.ctypes.data_as(_c_float_p),
            cov3.ctypes.data_as(_c_float_p),
            fft_size, pad, 1 if use_velocity_blur else 0, use_unc_flag,
            out_nodw.ctypes.data_as(_c_float_p),
            out_dw.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage3_reconstruct failed: rc={rc}")
        cov_mask = compute_coverage_mask(basis, theta, gauge=gauge)
        return Stage3Result(
            micrograph_dw=out_dw,
            micrograph_nodw=out_nodw,
            coverage_mask=cov_mask,
            tile_fft_size=fft_size,
            tile_stride=stride,
            n_tiles=n_tiles,
        )


_CACHED_BACKENDS: dict[Tuple[str, int], CudaBackend] = {}


def get_cuda_backend(device_id: int = 0) -> Optional[CudaBackend]:
    """Load and cache the CUDA backend if libnextgen_mc_cuda.so exists."""
    env_lib = os.environ.get("NEXTGEN_MC_CUDA_LIB")
    candidates = []
    if env_lib:
        candidates.append(Path(env_lib))
    candidates.append(Path(__file__).resolve().parent / "libnextgen_mc_cuda.so")

    for p in candidates:
        if p.exists():
            key = (str(p.resolve()), int(device_id))
            if key not in _CACHED_BACKENDS:
                _CACHED_BACKENDS[key] = CudaBackend(p, device_id=device_id)
            return _CACHED_BACKENDS[key]
    return None
