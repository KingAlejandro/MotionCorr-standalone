"""End-to-end Next-Gen Motion Correction pipeline orchestrator."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Dict, Literal, Optional, Sequence, Tuple

import numpy as np

from .basis import DisplacementBasis, build_displacement_basis
from .io import MovieData
from .stage0_global import Stage0Result, run_stage0_global
from .stage1_weights import Stage1Data, run_stage1
from .stage2_solver import Stage2Result, run_stage2_solver
from .stage3_reconstruct import (
    INTRATILE_SPREAD_WARN_PX,
    Stage3Result,
    choose_adaptive_recon_tile_params,
    compute_intratile_displacement_spread,
    run_stage3_reconstruct,
)

logger = logging.getLogger(__name__)


@dataclass
class MotionCorrConfig:
    """Configuration for the next-gen direct Fourier likelihood motion corrector."""

    # Basis & parameterization
    spatial_kind: Literal["bspline", "poly3_radial"] = "bspline"
    temporal_kind: Literal["relaxation", "bspline", "poly3"] = "relaxation"
    bspline_grid: int = 5
    tau_scales: Tuple[float, ...] = (0.5, 2.0, 8.0, 25.0)
    dose_weighted_gauge: bool = True

    # Stage 0
    stage0_max_ds: int = 8
    stage0_band: int = 4
    stage0_fine_iters: int = 5
    stage0_smooth_pad: bool = True

    # Stage 1
    tile_size: Optional[int] = None
    k_max: float = 0.25
    remove_fixed_pattern: bool = True
    use_dose_envelope_in_align: bool = True
    zero_stripe_axes: bool = True
    radial_gate: Literal["auto", "on", "off"] = "auto"
    defect_mode: Literal["none", "mask_inpaint"] = "mask_inpaint"
    stage1_stride_ratio: float = 0.75
    stage1_decimate: int = 2
    stage1_smooth_pad_fp: bool = True

    # Stage 2
    max_iters: int = 40
    max_iters_per_outer: int = 32
    tol_step_px: float = 1e-3
    tol_rel_obj: float = 1e-5
    lambda_global_accel: float = 0.02
    alpha_local_init: float = 1.0
    alpha_local_bounds: Tuple[float, float] = (0.02, 5000.0)
    local_ridge: float = 0.15
    local_bend: float = 0.05
    use_empirical_bayes: bool = True
    use_huber_irls: bool = True
    eb_outer_rounds: int = 2
    global_only: bool = False

    # Stage 3 (v2 defaults: f0_pure GG DW only, frame0 gauge, Tukey POU blend=32)
    do_dose_weighting: bool = True
    use_velocity_blur: bool = False
    use_uncertainty_envelope: bool = False
    output_gauge: Literal["centroid", "frame0"] = "frame0"
    recon_fft_size: int = 384
    recon_pad: int = 24
    recon_blend: int = 32
    stage3_adaptive_tiles: bool = False
    stage3_spread_warn_px: float = INTRATILE_SPREAD_WARN_PX
    run_reconstruction: bool = True

    # Execution backend
    use_cuda: bool = True
    device_id: int = 0

    def apply_legacy_numerics(self) -> "MotionCorrConfig":
        """Restore all pre-2x-numeric defaults (matching v2 @ 90c72fdb)."""
        self.stage0_max_ds = 4
        self.stage0_band = 6
        self.stage0_fine_iters = 8
        self.stage0_smooth_pad = False
        self.stage1_stride_ratio = 0.5
        self.stage1_decimate = 1
        self.stage1_smooth_pad_fp = False
        self.max_iters = 80
        self.tol_step_px = 1e-4
        self.tol_rel_obj = 1e-7
        self.eb_outer_rounds = 3
        self.recon_pad = 32
        self.recon_blend = 0
        return self


@dataclass
class MotionCorrResult:
    """Complete result from running nextgen_mc on a single movie."""

    config: MotionCorrConfig
    basis: DisplacementBasis
    stage0: Stage0Result
    stage1: Stage1Data
    stage2: Stage2Result
    stage3: Optional[Stage3Result]
    timings_sec: Dict[str, float] = field(default_factory=dict)
    backend: str = "cpu"
    stage3_max_intratile_spread_px: float = 0.0
    stage3_tile_fft_size: int = 0
    stage3_tile_pad: int = 0
    stage3_tile_blend: int = 0

    def eval_field(
        self,
        x: np.ndarray,
        y: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "frame0",
        convention: Literal["forward", "applied"] = "applied",
    ) -> np.ndarray:
        """Evaluate displacement field at (x, y).

        convention='forward': material displacement u(t, p) (frame t content offset).
        convention='applied': MotionCorr convention D = -u.
        """
        u = self.basis.eval_field(self.stage2.theta, x, y, gauge=gauge)
        return -u if convention == "applied" else u

    def summary_dict(self) -> Dict[str, object]:
        """Serializable metadata summary."""
        g_traj = self.basis.eval_global(self.stage2.theta)
        g_f0 = g_traj - g_traj[0:1]
        total_drift_px = float(
            np.sum(np.hypot(np.diff(g_f0[:, 0]), np.diff(g_f0[:, 1])))
        )
        return {
            "backend": self.backend,
            "n_frames": self.basis.n_frames,
            "nx": self.basis.nx,
            "ny": self.basis.ny,
            "spatial_kind": self.config.spatial_kind,
            "temporal_kind": self.config.temporal_kind,
            "n_params": self.basis.n_params,
            "n_tiles_align": int(len(self.stage1.geometry.y0s)),
            "stage0_pyramid_factor": self.stage0.pyramid_factor,
            "stage0_fine_iters": self.stage0.n_fine_iters,
            "stage0_temporal_group_size": getattr(self.stage0, "temporal_group_size", 1),
            "stage0_pairwise_residual_px": getattr(self.stage0, "pairwise_residual_px", 0.0),
            "fixed_pattern_rms_rel": float(self.stage1.fixed_pattern_rms_rel),
            "stage2_iters": self.stage2.n_iters,
            "stage2_converged": bool(self.stage2.converged),
            "stage2_stop_reason": str(self.stage2.stop_reason),
            "stage2_final_step_px": float(self.stage2.final_step_px),
            "stage2_alpha_local": float(self.stage2.alpha_local),
            "stage2_grad_norm": float(self.stage2.grad_norm),
            "stage3_max_intratile_spread_px": float(self.stage3_max_intratile_spread_px),
            "stage3_tile_fft_size": int(self.stage3_tile_fft_size),
            "stage3_tile_pad": int(self.stage3_tile_pad),
            "stage3_tile_blend": int(self.stage3_tile_blend),
            "b_mot_mean_A2": float(self.stage2.b_mot_mean),
            "b_mot_max_A2": float(self.stage2.b_mot_max),
            "total_global_drift_px": total_drift_px,
            "global_trajectory_frame0_applied_px": (-g_f0).tolist(),
            "timings_sec": {k: float(v) for k, v in self.timings_sec.items()},
        }


_BASIS_CACHE: Dict[tuple, DisplacementBasis] = {}


def _get_cached_basis(
    n_frames: int,
    nx: int,
    ny: int,
    dose_per_frame: float,
    cfg: MotionCorrConfig,
) -> DisplacementBasis:
    key = (
        int(n_frames), int(nx), int(ny),
        round(float(dose_per_frame), 9),
        cfg.spatial_kind, cfg.temporal_kind, int(cfg.bspline_grid),
        tuple(float(x) for x in cfg.tau_scales), bool(cfg.dose_weighted_gauge),
    )
    basis = _BASIS_CACHE.get(key)
    if basis is None:
        basis = build_displacement_basis(
            n_frames=n_frames,
            nx=nx,
            ny=ny,
            dose_per_frame=dose_per_frame,
            spatial_kind=cfg.spatial_kind,
            temporal_kind=cfg.temporal_kind,
            bspline_grid=cfg.bspline_grid,
            tau_scales=cfg.tau_scales,
            dose_weighted_gauge=cfg.dose_weighted_gauge,
        )
        if len(_BASIS_CACHE) >= 32:
            _BASIS_CACHE.clear()
        _BASIS_CACHE[key] = basis
    return basis


def run_motion_correction_on_session(
    session,
    pixel_size: float,
    voltage: float,
    dose_per_frame: float,
    pre_exposure: float = 0.0,
    config: Optional[MotionCorrConfig] = None,
    upload_sec: float = 0.0,
    frames: Optional[np.ndarray] = None,
    defect_mask: Optional[np.ndarray] = None,
    on_before_stage2=None,
    on_before_stage3=None,
    compute_nodw: bool = True,
    compute_dw: bool = True,
) -> MotionCorrResult:
    """Run Stages 0..3 directly on a pre-loaded GPU-resident MovieSession."""
    cfg = config or MotionCorrConfig()
    t_total_start = time.perf_counter()
    timings: Dict[str, float] = {}
    if upload_sec > 0.0:
        timings["gpu_upload"] = float(upload_sec)

    n_frames, ny, nx = session.n_frames, session.ny, session.nx

    t0 = time.perf_counter()
    basis = _get_cached_basis(n_frames, nx, ny, dose_per_frame, cfg)
    timings["basis"] = time.perf_counter() - t0

    # Stage 0: Coarse-to-fine robust global capture
    t0 = time.perf_counter()
    stage0 = run_stage0_global(
        frames=frames,
        pixel_size=pixel_size,
        gauge_weights=basis.gauge_weights,
        do_fine_refine=True,
        cuda_backend=session,
        max_ds=cfg.stage0_max_ds,
        band=cfg.stage0_band,
        n_fine_iters=cfg.stage0_fine_iters,
        smooth_pad=cfg.stage0_smooth_pad,
    )
    timings["stage0_global"] = time.perf_counter() - t0

    # Stage 1: Fixed-pattern removal + cropped tile spectra + empirical Fisher weights
    t0 = time.perf_counter()
    stage1 = run_stage1(
        frames=frames,
        global_shifts=stage0.shifts,
        pixel_size=pixel_size,
        voltage=voltage,
        dose_per_frame=dose_per_frame,
        pre_exposure=pre_exposure,
        use_dose_envelope=cfg.use_dose_envelope_in_align,
        remove_fixed_pattern=cfg.remove_fixed_pattern,
        tile_size=cfg.tile_size,
        k_max=cfg.k_max,
        zero_stripe_axes=cfg.zero_stripe_axes,
        radial_gate=cfg.radial_gate,
        defect_mask=defect_mask,
        cuda_backend=session,
        stride_ratio=cfg.stage1_stride_ratio,
        decimate=cfg.stage1_decimate,
        smooth_pad_fp=cfg.stage1_smooth_pad_fp,
    )
    timings["stage1_weights"] = time.perf_counter() - t0

    # Stage 2: Direct coupled Fourier-domain likelihood solve + Laplace uncertainty
    if on_before_stage2 is not None:
        on_before_stage2()
    t0 = time.perf_counter()
    if cfg.global_only:
        alpha_bounds = (1e8, 1e8)
        alpha_init = 1e8
        use_eb = False
    else:
        alpha_bounds = cfg.alpha_local_bounds
        alpha_init = cfg.alpha_local_init
        use_eb = cfg.use_empirical_bayes

    stage2 = run_stage2_solver(
        stage1=stage1,
        basis=basis,
        init_global_shifts=stage0.shifts,
        pixel_size=pixel_size,
        max_iters=cfg.max_iters,
        max_iters_per_outer=cfg.max_iters_per_outer,
        tol_step_px=cfg.tol_step_px,
        tol_rel_obj=cfg.tol_rel_obj,
        lambda_global_accel=cfg.lambda_global_accel,
        alpha_local_init=alpha_init,
        alpha_local_bounds=alpha_bounds,
        local_ridge=cfg.local_ridge,
        local_bend=cfg.local_bend,
        use_empirical_bayes=use_eb,
        use_huber_irls=cfg.use_huber_irls,
        eb_outer_rounds=cfg.eb_outer_rounds,
        cuda_backend=session,
    )
    timings["stage2_solver"] = time.perf_counter() - t0

    # Within-tile displacement spread diagnostic (and optional adaptive tile shrink).
    s3_fft = int(cfg.recon_fft_size)
    s3_pad = int(cfg.recon_pad)
    s3_blend = int(cfg.recon_blend)
    if cfg.stage3_adaptive_tiles:
        s3_fft, s3_pad, spread_px = choose_adaptive_recon_tile_params(
            basis,
            stage2.theta,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            spread_thresh_px=cfg.stage3_spread_warn_px,
            blend=s3_blend,
        )
    else:
        spread_px = compute_intratile_displacement_spread(
            basis,
            stage2.theta,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            blend=s3_blend,
        )
    if spread_px > cfg.stage3_spread_warn_px:
        logger.warning(
            "Stage 3 max intra-tile displacement spread %.3f px exceeds %.2f px threshold "
            "(fft_size=%d, pad=%d, blend=%d, core=%d); high-k strain attenuation possible. "
            "Use --stage3_adaptive_tiles to shrink tile cores.",
            spread_px, cfg.stage3_spread_warn_px, s3_fft, s3_pad, s3_blend, s3_fft - 2 * s3_pad,
        )

    # Stage 3: Single-pass tiled Fourier-exact warp + blur-aware anisotropic BLUE/Wiener
    stage3 = None
    if cfg.run_reconstruction:
        if on_before_stage3 is not None:
            on_before_stage3()
        t0 = time.perf_counter()
        stage3 = run_stage3_reconstruct(
            frames=frames,
            basis=basis,
            theta=stage2.theta,
            Sigma_theta=stage2.Sigma_theta,
            pixel_size=pixel_size,
            voltage=voltage,
            dose_per_frame=dose_per_frame,
            pre_exposure=pre_exposure,
            do_dose_weighting=cfg.do_dose_weighting,
            use_velocity_blur=cfg.use_velocity_blur,
            use_uncertainty_envelope=cfg.use_uncertainty_envelope,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            blend=s3_blend,
            compute_nodw=compute_nodw,
            compute_dw=compute_dw,
            cuda_backend=session,
        )
        timings["stage3_reconstruct"] = time.perf_counter() - t0

    timings["total_compute"] = (time.perf_counter() - t_total_start) + float(upload_sec)
    return MotionCorrResult(
        config=cfg,
        basis=basis,
        stage0=stage0,
        stage1=stage1,
        stage2=stage2,
        stage3=stage3,
        timings_sec=timings,
        backend="cuda",
        stage3_max_intratile_spread_px=spread_px,
        stage3_tile_fft_size=s3_fft,
        stage3_tile_pad=s3_pad,
        stage3_tile_blend=s3_blend,
    )


def run_motion_correction(
    movie: MovieData,
    config: Optional[MotionCorrConfig] = None,
    cuda_backend=None,
) -> MotionCorrResult:
    """Run the full 4-stage next-generation motion correction pipeline."""
    cfg = config or MotionCorrConfig()
    t_total_start = time.perf_counter()
    timings: Dict[str, float] = {}

    if cuda_backend is None and cfg.use_cuda:
        try:
            from .cuda.wrapper import get_cuda_backend

            cuda_backend = get_cuda_backend(device_id=cfg.device_id)
        except Exception:
            cuda_backend = None
    backend_name = "cuda" if cuda_backend is not None else "cpu"

    n_frames, ny, nx = movie.frames.shape

    # Defect pixel detection and sparse harmonic inpainting (CPU & Python-loaded path).
    t0 = time.perf_counter()
    defect_mask = None
    work_frames = movie.frames
    if cfg.defect_mode == "mask_inpaint":
        from .defects import detect_defect_mask, inpaint_defects

        if movie.defect_mask is not None:
            defect_mask = movie.defect_mask
        else:
            defect_mask, dstats = detect_defect_mask(movie.frames, gain=movie.gain_ref)
            movie.defect_mask = defect_mask
            movie.hot_pixel_count = dstats.n_hot_cold
            movie.dead_pixel_count = dstats.n_all_zero
            movie.gain_zero_count = dstats.n_gain_zero
        if defect_mask is not None and np.any(defect_mask):
            work_frames = inpaint_defects(movie.frames, defect_mask)
    timings["defects"] = time.perf_counter() - t0

    # Open GPU-resident session (uploads frames ONCE across Stages 0..3!)
    if cuda_backend is not None and hasattr(cuda_backend, "open_session"):
        t0 = time.perf_counter()
        session = cuda_backend.open_session(work_frames)
        t_upload = time.perf_counter() - t0
        try:
            return run_motion_correction_on_session(
                session=session,
                pixel_size=movie.pixel_size,
                voltage=movie.voltage,
                dose_per_frame=movie.dose_per_frame,
                pre_exposure=movie.pre_exposure,
                config=cfg,
                upload_sec=t_upload,
                frames=work_frames,
                defect_mask=defect_mask,
            )
        finally:
            session.close()

    # Build spatio-temporal basis
    t0 = time.perf_counter()
    basis = _get_cached_basis(n_frames, nx, ny, movie.dose_per_frame, cfg)
    timings["basis"] = time.perf_counter() - t0

    active_backend = cuda_backend

    # Stage 0: Coarse-to-fine robust global capture
    t0 = time.perf_counter()
    stage0 = run_stage0_global(
        frames=work_frames,
        pixel_size=movie.pixel_size,
        gauge_weights=basis.gauge_weights,
        do_fine_refine=True,
        cuda_backend=active_backend,
        max_ds=cfg.stage0_max_ds,
        band=cfg.stage0_band,
        n_fine_iters=cfg.stage0_fine_iters,
        smooth_pad=cfg.stage0_smooth_pad,
    )
    timings["stage0_global"] = time.perf_counter() - t0

    # Stage 1: Fixed-pattern removal + cropped tile spectra + empirical Fisher weights
    t0 = time.perf_counter()
    stage1 = run_stage1(
        frames=work_frames,
        global_shifts=stage0.shifts,
        pixel_size=movie.pixel_size,
        voltage=movie.voltage,
        dose_per_frame=movie.dose_per_frame,
        pre_exposure=movie.pre_exposure,
        use_dose_envelope=cfg.use_dose_envelope_in_align,
        remove_fixed_pattern=cfg.remove_fixed_pattern,
        tile_size=cfg.tile_size,
        k_max=cfg.k_max,
        zero_stripe_axes=cfg.zero_stripe_axes,
        radial_gate=cfg.radial_gate,
        defect_mask=defect_mask,
        cuda_backend=active_backend,
        stride_ratio=cfg.stage1_stride_ratio,
        decimate=cfg.stage1_decimate,
        smooth_pad_fp=cfg.stage1_smooth_pad_fp,
    )
    timings["stage1_weights"] = time.perf_counter() - t0

    # Stage 2: Direct coupled Fourier-domain likelihood solve + Laplace uncertainty
    t0 = time.perf_counter()
    if cfg.global_only:
        alpha_bounds = (1e8, 1e8)
        alpha_init = 1e8
        use_eb = False
    else:
        alpha_bounds = cfg.alpha_local_bounds
        alpha_init = cfg.alpha_local_init
        use_eb = cfg.use_empirical_bayes

    stage2 = run_stage2_solver(
        stage1=stage1,
        basis=basis,
        init_global_shifts=stage0.shifts,
        pixel_size=movie.pixel_size,
        max_iters=cfg.max_iters,
        max_iters_per_outer=cfg.max_iters_per_outer,
        tol_step_px=cfg.tol_step_px,
        tol_rel_obj=cfg.tol_rel_obj,
        lambda_global_accel=cfg.lambda_global_accel,
        alpha_local_init=alpha_init,
        alpha_local_bounds=alpha_bounds,
        local_ridge=cfg.local_ridge,
        local_bend=cfg.local_bend,
        use_empirical_bayes=use_eb,
        use_huber_irls=cfg.use_huber_irls,
        eb_outer_rounds=cfg.eb_outer_rounds,
        cuda_backend=active_backend,
    )
    timings["stage2_solver"] = time.perf_counter() - t0

    # Within-tile displacement spread diagnostic (and optional adaptive tile shrink).
    s3_fft = int(cfg.recon_fft_size)
    s3_pad = int(cfg.recon_pad)
    s3_blend = int(cfg.recon_blend)
    if cfg.stage3_adaptive_tiles:
        s3_fft, s3_pad, spread_px = choose_adaptive_recon_tile_params(
            basis,
            stage2.theta,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            spread_thresh_px=cfg.stage3_spread_warn_px,
            blend=s3_blend,
        )
    else:
        spread_px = compute_intratile_displacement_spread(
            basis,
            stage2.theta,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            blend=s3_blend,
        )
    if spread_px > cfg.stage3_spread_warn_px:
        logger.warning(
            "Stage 3 max intra-tile displacement spread %.3f px exceeds %.2f px threshold "
            "(fft_size=%d, pad=%d, blend=%d, core=%d); high-k strain attenuation possible. "
            "Use --stage3_adaptive_tiles to shrink tile cores.",
            spread_px, cfg.stage3_spread_warn_px, s3_fft, s3_pad, s3_blend, s3_fft - 2 * s3_pad,
        )

    # Stage 3: Single-pass tiled Fourier-exact warp + blur-aware anisotropic BLUE/Wiener
    stage3 = None
    if cfg.run_reconstruction:
        t0 = time.perf_counter()
        stage3 = run_stage3_reconstruct(
            frames=work_frames,
            basis=basis,
            theta=stage2.theta,
            Sigma_theta=stage2.Sigma_theta,
            pixel_size=movie.pixel_size,
            voltage=movie.voltage,
            dose_per_frame=movie.dose_per_frame,
            pre_exposure=movie.pre_exposure,
            do_dose_weighting=cfg.do_dose_weighting,
            use_velocity_blur=cfg.use_velocity_blur,
            use_uncertainty_envelope=cfg.use_uncertainty_envelope,
            gauge=cfg.output_gauge,
            fft_size=s3_fft,
            pad=s3_pad,
            blend=s3_blend,
            cuda_backend=active_backend,
        )
        timings["stage3_reconstruct"] = time.perf_counter() - t0

    timings["total_compute"] = time.perf_counter() - t_total_start

    return MotionCorrResult(
        config=cfg,
        basis=basis,
        stage0=stage0,
        stage1=stage1,
        stage2=stage2,
        stage3=stage3,
        timings_sec=timings,
        backend=backend_name,
        stage3_max_intratile_spread_px=spread_px,
        stage3_tile_fft_size=s3_fft,
        stage3_tile_pad=s3_pad,
        stage3_tile_blend=s3_blend,
    )
