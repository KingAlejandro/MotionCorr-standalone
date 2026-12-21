"""Command-line interface and overlapped multi-movie driver for nextgen_mc."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Tuple

# Prevent OpenBLAS/MKL/OMP thread-pool futex thrashing on tiny 300x300 solves
# when running alongside the C++ ingest pool under tight CPU affinity caps.
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

if TYPE_CHECKING:
    import numpy as np
    from .pipeline import MotionCorrConfig

# Lazily populated so `python -m research.nextgen_mc.cli` can overlap CUDA
# context initialization (~250 ms) with numpy/scipy/pipeline imports, while
# keeping `patch.object(cli_mod, "run_motion_correction_on_session", ...)` working.
run_motion_correction_on_session = None


def __getattr__(name: str):
    if name in ("load_movie", "parse_movies_star", "read_mrc", "transform_gain", "unique_output_stems", "write_mrc_2d"):
        from . import io as _io

        return getattr(_io, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _preinit_cuda_device(device_id: int) -> None:
    """Warm up CUDA primary context in a background thread before numpy/scipy imports."""
    try:
        env_lib = os.environ.get("NEXTGEN_MC_CUDA_LIB")
        candidates = [Path(env_lib)] if env_lib else []
        candidates.append(Path(__file__).resolve().parent / "cuda" / "libnextgen_mc_cuda.so")
        for p in candidates:
            if p.exists():
                lib = ctypes.CDLL(str(p))
                lib.ngmc_set_device.argtypes = [ctypes.c_int]
                lib.ngmc_set_device.restype = ctypes.c_int
                lib.ngmc_set_device(int(device_id))
                return
    except Exception:
        pass


def _record_capture_failure(outdir, stem, movie, error):
    """Publish an explicit exclusion, preserving stale outputs in quarantine."""
    quarantined = []
    paths = [outdir / (stem + suffix) for suffix in
             ('.mrc', '_DW.mrc', '_noDW.mrc', '_coverage.mrc', '_Bmot.mrc', '.star')]
    paths.append(outdir / 'corrected_micrographs.star')
    for path in paths:
        if path.exists() and path.resolve() != Path(movie).resolve():
            target = outdir / 'failed_outputs' / f'{stem}_{time.time_ns()}' / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            path.rename(target)
            quarantined.append(str(target))
    record = dict(movie=str(movie), status='failed', stage0_capture='incoherent',
                  stage0_diagnostics=error.diagnostics, error=str(error),
                  quarantined_outputs=quarantined)
    (outdir / f'{stem}_nextgen.json').write_text(json.dumps(record, indent=2) + '\n')
    print(f'[nextgen_mc:WARNING] {movie}: {error}; no corrected output; see failed_movies.json',
          file=sys.stderr, flush=True)
    return record


def _write_run_records(outdir, records):
    (outdir / 'run_summary.json').write_text(json.dumps(records, indent=2) + '\n')
    failed = [r for r in records if r.get('status') == 'failed']
    (outdir / 'failed_movies.json').write_text(json.dumps(failed, indent=2) + '\n')
    star = outdir / 'corrected_micrographs.star'
    if failed and star.exists():
        with star.open('a') as handle:
            handle.write('\n# Excluded movies and residual diagnostics: failed_movies.json\n')


def _exit_if_all_failed(records):
    if records and all(r.get('status') == 'failed' for r in records):
        raise SystemExit(1)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Next-Gen Direct Fourier-Domain Likelihood Motion Correction"
    )
    ap.add_argument("--i", dest="input_path", type=Path, required=True, help="Movie (.mrc/.mrcs/.tiff) or movies.star")
    ap.add_argument("--o", dest="outdir", type=Path, required=True, help="Output directory")
    ap.add_argument("--gainref", type=Path, default=None)
    ap.add_argument("--gain_rot", type=int, default=0)
    ap.add_argument("--gain_flip", type=int, default=0)
    ap.add_argument("--angpix", type=float, default=-1.0)
    ap.add_argument("--voltage", type=float, default=300.0)
    ap.add_argument("--dose_per_frame", type=float, default=1.0)
    ap.add_argument("--preexposure", type=float, default=0.0)
    ap.add_argument("--dose_weighting", action="store_true")
    ap.add_argument("--save_noDW", action="store_true")
    ap.add_argument("--skip_defect", action="store_true")
    ap.add_argument("--spatial_basis", choices=["bspline", "poly3_radial"], default="bspline")
    ap.add_argument("--temporal_basis", choices=["relaxation", "bspline", "poly3"], default="relaxation")
    ap.add_argument("--bspline_grid", type=int, default=5)
    ap.add_argument("--gauge", choices=["centroid", "frame0"], default="frame0")
    ap.add_argument("--no_cuda", action="store_true")
    ap.add_argument("--gpu", type=int, default=0)
    ap.add_argument("--no_fixed_pattern", action="store_true")
    ap.add_argument("--no_zero_stripe_axes", action="store_true")
    ap.add_argument("--radial_gate", choices=["auto", "on", "off"], default="auto")
    ap.add_argument("--use_velocity_blur", action="store_true", help="Enable Stage 3 sinc(k.v) velocity-blur factor")
    ap.add_argument("--use_uncertainty_envelope", action="store_true", help="Enable Stage 3 Laplace Sigma_u envelope")
    ap.add_argument("--no_velocity_blur", action="store_true", help="Deprecated no-op (off by default)")
    ap.add_argument("--stage3_adaptive_tiles", action="store_true", help="Shrink Stage 3 tile cores when intra-tile displacement spread exceeds 0.55 px")
    ap.add_argument("--refine_gain", action="store_true", help="Opt-in LOO empirical-Bayes gain refinement (off by default; hurt 3D SSNR on K2)")
    ap.add_argument("--write_relion_star", action="store_true", help="Write per-movie RELION motion STAR and corrected_micrographs.star")
    ap.add_argument("--ingest_threads", type=int, default=0, help="C++ native ingest worker threads (0=auto)")
    ap.add_argument("--no_prefetch", action="store_true", help="Disable 1-movie background ingest prefetch")
    ap.add_argument("--legacy_numerics", action="store_true", help="Restore all pre-2x-numeric defaults (matching v2 90c72fdb)")
    ap.add_argument("--stage0_exact", action="store_true", help="Restore legacy Stage 0 defaults (max_ds=4, band=6, fine_iters=8, unpadded FFT)")
    ap.add_argument("--stage1_fullres", action="store_true", help="Disable Stage 1 2x anti-aliased decimation (use full-res frames)")
    ap.add_argument("--stage1_stride_ratio", type=float, default=None, help="Override Stage 1 tile stride ratio (default 0.75; legacy 0.5)")
    ap.add_argument("--stage1_no_smooth_pad", action="store_true", help="Disable 2,3,5-smooth FFT padding in Stage 1 fixed-pattern estimation")
    ap.add_argument("--stage2_exact", action="store_true", help="Restore legacy Stage 2 defaults (max_iters=80, tol_step=1e-4, tol_rel_obj=1e-7, eb_outer_rounds=3)")
    ap.add_argument("--stage3_exact_hann", action="store_true", help="Restore legacy Stage 3 50%-overlap Hann tiling (pad=32, blend=0)")
    ap.add_argument("--recon_pad", type=int, default=None, help="Override Stage 3 cyclic tile halo pad in px (default 24; legacy 32)")
    ap.add_argument("--recon_blend", type=int, default=None, help="Override Stage 3 Tukey POU blend ramp in px (0=legacy Hann; default 32)")
    return ap


def _write_movie_outputs(
    outdir: Path,
    stem: str,
    pixel_size: float,
    dose_weighting: bool,
    save_noDW: bool,
    micrograph_dw: Optional["np.ndarray"],
    micrograph_nodw: Optional["np.ndarray"],
    coverage_mask: Optional["np.ndarray"],
    b_mot_grid: "np.ndarray",
    rec: Dict[str, object],
    stats: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    backend=None,
    write_relion_star: bool = False,
) -> None:
    """Write per-movie MRC outputs and JSON metadata (runs on async writer thread)."""
    from .io import write_mrc_2d

    writer = backend.write_mrc_2d_fast if (backend is not None and hasattr(backend, "write_mrc_2d_fast")) else write_mrc_2d
    st = stats or {}
    if micrograph_dw is not None and dose_weighting:
        writer(outdir / (f"{stem}.mrc" if write_relion_star else f"{stem}_DW.mrc"), micrograph_dw, pixel_size=pixel_size, stats=st.get("dw"))
    if micrograph_nodw is not None and (save_noDW or not dose_weighting):
        writer(outdir / (f"{stem}_noDW.mrc" if write_relion_star and dose_weighting else f"{stem}.mrc"), micrograph_nodw, pixel_size=pixel_size, stats=st.get("nodw"))
    if coverage_mask is not None:
        writer(outdir / f"{stem}_coverage.mrc", coverage_mask, pixel_size=pixel_size, stats=st.get("cov"))
    writer(outdir / f"{stem}_Bmot.mrc", b_mot_grid, pixel_size=pixel_size, stats=None)
    (outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")


def _write_relion_metadata(
    outdir: Path, stem: str, movie_path: Path, basis, theta: np.ndarray,
    pixel_size: float, voltage: float, dose_per_frame: float,
    pre_exposure: float, gain_path: Optional[Path], gauge: str,
    save_noDW: bool, rec: Dict[str, object],
) -> Dict[str, object]:
    """Share motion STAR conventions between resident and per-movie paths."""
    from .relion_io import compute_accum_motion_angstrom, write_relion_motion_star

    motion_star_path = outdir / f"{stem}.star"
    fit = write_relion_motion_star(
        out_path=motion_star_path, movie_path=movie_path.resolve(), basis=basis,
        theta=theta, pixel_size=pixel_size, voltage=voltage,
        dose_per_frame=dose_per_frame, pre_exposure=pre_exposure,
        gain_path=gain_path.resolve() if gain_path is not None else None, gauge=gauge,
    )
    total, early, late = compute_accum_motion_angstrom(
        fit.global_shift_x, fit.global_shift_y, pixel_size, dose_per_frame,
    )
    rec.update(poly_fit_rms_px=fit.rms_residual_px, poly_fit_rms_A=fit.rms_residual_A,
               poly_fit_max_px=fit.max_residual_px)
    return {
        "micrograph_nodw": str((outdir / (f"{stem}_noDW.mrc" if save_noDW else f"{stem}.mrc")).resolve()),
        "micrograph_dw": str((outdir / f"{stem}.mrc").resolve()),
        "metadata_star": str(motion_star_path.resolve()),
        "accum_total_A": total, "accum_early_A": early, "accum_late_A": late,
    }


def _write_movie_outputs_parallel(
    io_pool: ThreadPoolExecutor,
    outdir: Path,
    stem: str,
    pixel_size: float,
    dose_weighting: bool,
    save_noDW: bool,
    micrograph_dw: Optional["np.ndarray"],
    micrograph_nodw: Optional["np.ndarray"],
    coverage_mask: Optional["np.ndarray"],
    b_mot_grid: "np.ndarray",
    rec: Dict[str, object],
    stats: Dict[str, Tuple[float, float, float, float]],
    backend,
    write_relion_star: bool = False,
) -> List[Future]:
    """Submit per-movie MRC & JSON writes in parallel so the last movie drains ~3x faster."""
    from .io import write_mrc_2d

    writer = backend.write_mrc_2d_fast if (backend is not None and hasattr(backend, "write_mrc_2d_fast")) else write_mrc_2d
    futs: List[Future] = []
    if micrograph_dw is not None and dose_weighting:
        futs.append(io_pool.submit(writer, outdir / (f"{stem}.mrc" if write_relion_star else f"{stem}_DW.mrc"), micrograph_dw, pixel_size, stats.get("dw")))
    if micrograph_nodw is not None and (save_noDW or not dose_weighting):
        futs.append(io_pool.submit(writer, outdir / (f"{stem}_noDW.mrc" if write_relion_star and dose_weighting else f"{stem}.mrc"), micrograph_nodw, pixel_size, stats.get("nodw")))
    if coverage_mask is not None:
        futs.append(io_pool.submit(writer, outdir / f"{stem}_coverage.mrc", coverage_mask, pixel_size, stats.get("cov")))

    def _write_small() -> None:
        writer(outdir / f"{stem}_Bmot.mrc", b_mot_grid, pixel_size=pixel_size, stats=None)
        (outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")

    futs.append(io_pool.submit(_write_small))
    return futs


def _output_stems(movie_paths: List[Path]) -> List[str]:
    """Alias to shared `io.unique_output_stems`."""
    from .io import unique_output_stems

    return unique_output_stems(movie_paths)


def run_movie_batch_cuda(
    movie_paths: Sequence[Path],
    outdir: Path,
    cfg: MotionCorrConfig,
    apix: float,
    voltage: float,
    dose_per_frame: float,
    pre_exposure: float = 0.0,
    gain_path: Optional[Path] = None,
    gain_rot: int = 0,
    gain_flip: int = 0,
    skip_defect: bool = False,
    save_noDW: bool = False,
    ingest_threads: int = 0,
    enable_prefetch: bool = True,
    quiet: bool = False,
    write_relion_star: bool = False,
) -> List[Dict[str, object]]:
    """Overlapped multi-movie CUDA driver:
    - C++ 2-slot pinned host prefetcher (Movie n+1)
    - Resident MovieSession with cached cuFFT plans, gain, H_dose & buffers (Movie n)
    - Bounded async output writer for MRCs & JSON (Movie n-1)
    """
    from .cuda.wrapper import get_cuda_backend
    from .io import load_movie, read_mrc, transform_gain
    from .stage0_global import Stage0CaptureError

    global run_motion_correction_on_session
    if run_motion_correction_on_session is None:
        from .pipeline import run_motion_correction_on_session as _default_run_on_sess

        run_motion_correction_on_session = _default_run_on_sess

    backend = get_cuda_backend(device_id=cfg.device_id)
    if backend is None:
        raise RuntimeError("CUDA backend libnextgen_mc_cuda.so not available")

    outdir.mkdir(parents=True, exist_ok=True)
    n_movies = len(movie_paths)
    if n_movies == 0:
        return []
    out_stems = _output_stems(movie_paths)

    gain_2d = None
    if gain_path is not None:
        gain_arr, _ = read_mrc(Path(gain_path))
        gain_2d = transform_gain(gain_arr, gain_rot=gain_rot, gain_flip=gain_flip)

    ingest_pool = backend.create_ingest_pool(n_threads=ingest_threads)
    ingest_pool.set_direct_mrc(True)
    use_async_d2h = bool(n_movies > 1)
    session = backend.create_resident_session(
        use_pinned_output_ring=True, async_stage3_d2h=use_async_d2h
    )
    writer_pool = ThreadPoolExecutor(max_workers=3 if n_movies == 1 else 6)
    coord_pool = ThreadPoolExecutor(max_workers=1) if use_async_d2h else None
    pending_writes: deque[Future] = deque()
    prev_d2h_fut: Optional[Future] = None
    ingest_close_fut: Optional[Future] = None
    records: List[Dict[str, object]] = []
    star_models = []
    use_prefetch = bool(enable_prefetch and n_movies > 1)
    prefetch_in_flight = False
    async_h2d_in_flight = False
    next_prefetched_apix: float = float(apix)
    next_io_wait_sec: float = 0.0
    compute_nodw = bool(save_noDW or not cfg.do_dose_weighting)
    compute_dw = bool(cfg.do_dose_weighting)

    def _maybe_pin_slot(hm_obj) -> None:
        # Unpinned multi-threaded bounce H2D runs at ~16.5 GB/s, while cudaHostRegister+Unregister
        # costs ~160 ms per 680 MiB slot; pinning only pays off on large batches (>=40 movies).
        if (
            n_movies >= 40
            and int(hm_obj.direct_fd) < 0
            and int(hm_obj.is_pinned) == 0
            and int(hm_obj.n_bytes) <= (1 << 30)
        ):
            if ingest_pool.pin_slot(int(hm_obj.slot_idx)):
                hm_obj.is_pinned = 1

    try:
        if gain_2d is not None:
            session.set_gain(gain_2d)

        # Kick off Movie 0 immediately
        if use_prefetch:
            ingest_pool.prefetch_start(movie_paths[0], first_frame=1, last_frame=-1, slot_idx=0)
            prefetch_in_flight = True

        for idx, mpath in enumerate(movie_paths):
            t_movie_start = time.perf_counter()
            slot_cur = idx & 1
            movie_apix = float(apix)
            n_hot = 0

            # 1 & 2. Obtain decoded host movie & load onto GPU (either finish overlapped H2D
            #        that ran concurrently with previous movie's Stage 3, or synchronous load)
            if async_h2d_in_flight:
                t_io = next_io_wait_sec
                movie_apix = next_prefetched_apix
                t_up0 = time.perf_counter()
                n_hot = session.finish_async_load_host_movie(clean_hot=(not skip_defect))
                async_h2d_in_flight = False
                t_upload = time.perf_counter() - t_up0
            else:
                t_io0 = time.perf_counter()
                hm = None
                fallback_movie = None
                try:
                    if prefetch_in_flight:
                        hm = ingest_pool.prefetch_wait()
                        prefetch_in_flight = False
                    else:
                        hm = ingest_pool.read_sync(mpath, first_frame=1, last_frame=-1, slot_idx=slot_cur)
                    if movie_apix <= 0 and hm.pixel_size > 0:
                        movie_apix = float(hm.pixel_size)
                except Exception:
                    prefetch_in_flight = False
                    hm = None
                    fallback_movie = load_movie(
                        mpath,
                        gain_path=gain_path,
                        gain_rot=gain_rot,
                        gain_flip=gain_flip,
                        pixel_size=apix,
                        voltage=voltage,
                        dose_per_frame=dose_per_frame,
                        pre_exposure=pre_exposure,
                        skip_defect=skip_defect,
                        use_native=False,
                    )
                    movie_apix = fallback_movie.pixel_size
                    n_hot = fallback_movie.hot_pixel_count
                t_io = time.perf_counter() - t_io0

                t_up0 = time.perf_counter()
                if hm is not None:
                    if gain_2d is not None and (hm.ny, hm.nx) != gain_2d.shape:
                        raise ValueError(
                            f"Gain shape {gain_2d.shape} does not match movie frame shape {(hm.ny, hm.nx)}"
                        )
                    _maybe_pin_slot(hm)
                    n_hot = session.load_host_movie(
                        hm,
                        apply_gain=(gain_2d is not None),
                        clean_hot=(not skip_defect),
                    )
                else:
                    session.load_frames_f32(fallback_movie.frames, apply_gain=False, clean_hot=False)
                t_upload = time.perf_counter() - t_up0

            # 3. Current host slot is now free: launch Movie n+1 C++ decode into alternate slot
            #    while GPU executes Stages 0..2 for Movie n!
            #    If this is the last movie, close ingest_pool in the background during compute.
            if use_prefetch and (idx + 1) < n_movies:
                slot_next = (idx + 1) & 1
                ingest_pool.prefetch_start(
                    movie_paths[idx + 1], first_frame=1, last_frame=-1, slot_idx=slot_next
                )
                prefetch_in_flight = True
            elif (idx + 1) == n_movies and ingest_close_fut is None:
                ingest_close_fut = writer_pool.submit(ingest_pool.close)

            # Hook invoked right before Stage 2 of Movie n (Stage 2 only uses Stage 1's
            # cropped tile spectra and never reads d_frames): start Movie n+1's async H2D
            # + unpack + gain onto the alternate GPU frame bank concurrently with Stage 2!
            def _kick_next_async_h2d() -> None:
                nonlocal prefetch_in_flight, async_h2d_in_flight, next_prefetched_apix, next_io_wait_sec
                if not prefetch_in_flight:
                    return
                t_w0 = time.perf_counter()
                try:
                    hm_next = ingest_pool.prefetch_wait()
                    prefetch_in_flight = False
                    next_io_wait_sec = time.perf_counter() - t_w0
                    next_prefetched_apix = float(apix)
                    if next_prefetched_apix <= 0 and hm_next.pixel_size > 0:
                        next_prefetched_apix = float(hm_next.pixel_size)
                    if gain_2d is not None and (hm_next.ny, hm_next.nx) != gain_2d.shape:
                        raise ValueError(
                            f"Gain shape {gain_2d.shape} does not match movie frame shape {(hm_next.ny, hm_next.nx)}"
                        )
                    _maybe_pin_slot(hm_next)
                    session.begin_async_load_host_movie(hm_next, apply_gain=(gain_2d is not None))
                    async_h2d_in_flight = True
                except Exception:
                    # Leave fallback to the top of iteration idx+1
                    prefetch_in_flight = False
                    async_h2d_in_flight = False

            # Ensure at most 3 pending writes so the 4-slot output ring never collides
            while len(pending_writes) >= 4:
                for wf in pending_writes.popleft().result():
                    wf.result()

            # 4. Run Stages 0..3 on resident GPU session.
            # Overlap scheduling: uncompressed MRC has ~0 ms host decode and ~150 ms H2D, so
            # start Movie n+1 H2D immediately before Stage 0 (alternate d_frames_bank is free
            # across Stages 0..2, guaranteeing H2D finishes before Stage 3 D2H begins!).
            # Compressed TIFF has ~100 ms host decode and ~18 ms uint16 H2D, so let decode
            # finish across Stages 0..2 and start H2D before Stage 3.
            _next_is_mrc = (
                use_prefetch
                and (idx + 1) < n_movies
                and movie_paths[idx + 1].suffix.lower() in (".mrc", ".mrcs")
            )
            _next_is_other = (
                use_prefetch
                and (idx + 1) < n_movies
                and not _next_is_mrc
            )
            if _next_is_mrc:
                _kick_next_async_h2d()

            def _before_stage3() -> None:
                nonlocal prev_d2h_fut
                if prev_d2h_fut is not None:
                    # Wait for Movie n-1's async D2H + stats capture before Movie n
                    # enters Stage 3 and overwrites d_s3_out_*.
                    prev_d2h_fut.result()
                    prev_d2h_fut = None
                # For compressed TIFF/non-MRC batches, Movie n+1 decode (~67 ms) has
                # already completed across Stages 0..2, so kick Movie n+1 async H2D right
                # before Stage 3 so H2D overlaps Stage 3 GPU compute!
                if _next_is_other and prefetch_in_flight:
                    _kick_next_async_h2d()

            defect_mask = None
            defect_stats = None
            if not skip_defect:
                defect_stats = session.get_defect_stats()
                if defect_stats["n_total"] > 0:
                    defect_mask = session.get_defect_coords()
            try:
                res = run_motion_correction_on_session(
                    session=session,
                    pixel_size=movie_apix,
                    voltage=voltage,
                    dose_per_frame=dose_per_frame,
                    pre_exposure=pre_exposure,
                    config=cfg,
                    upload_sec=t_upload,
                    frames=None,
                    defect_mask=defect_mask,
                    on_before_stage2=None,
                    on_before_stage3=_before_stage3,
                    compute_nodw=compute_nodw,
                    compute_dw=compute_dw,
                )
            except Stage0CaptureError as error:
                record = _record_capture_failure(outdir, out_stems[idx], mpath, error)
                records.append(record)
                _write_run_records(outdir, records)
                continue

            # 5. Enqueue bounded async output writes (parallel MRC writes per movie)
            rec = res.summary_dict()
            rec["movie"] = str(mpath)
            rec["hot_pixel_count"] = int(n_hot)
            if defect_stats is not None:
                rec["defect_stats"] = defect_stats
            rec["io_sec"] = float(t_io)
            rec["wall_sec"] = float(time.perf_counter() - t_movie_start)
            records.append(rec)

            stem = out_stems[idx]
            if write_relion_star:
                # Keep only the small motion model, never resident output-ring views.
                # Fit STAR polynomials after the batch so emission leaves GPU overlap alone.
                star_models.append((stem, mpath, res.basis, res.stage2.theta.copy(), movie_apix, rec))
            if res.stage3 is not None:
                if use_async_d2h:
                    def _wait_and_submit_writes(
                        _outdir=outdir,
                        _stem=stem,
                        _apix=movie_apix,
                        _dw=cfg.do_dose_weighting,
                        _nodw=save_noDW,
                        _m_dw=res.stage3.micrograph_dw,
                        _m_nodw=res.stage3.micrograph_nodw,
                        _cov=res.stage3.coverage_mask,
                        _bmot=res.stage2.b_mot_grid,
                        _rec=rec,
                    ) -> List[Future]:
                        st = session.wait_stage3_d2h()
                        return _write_movie_outputs_parallel(
                            writer_pool, _outdir, _stem, _apix, _dw, _nodw,
                            _m_dw, _m_nodw, _cov, _bmot, _rec, st, backend,
                            write_relion_star,
                        )
                    fut = coord_pool.submit(_wait_and_submit_writes)
                    prev_d2h_fut = fut
                    pending_writes.append(fut)
                else:
                    stats_copy = dict(session._last_stage3_stats)
                    futs = _write_movie_outputs_parallel(
                        writer_pool, outdir, stem, movie_apix,
                        cfg.do_dose_weighting, save_noDW,
                        res.stage3.micrograph_dw, res.stage3.micrograph_nodw,
                        res.stage3.coverage_mask, res.stage2.b_mot_grid,
                        rec, stats_copy, backend, write_relion_star,
                    )
                    done_f: Future = Future()
                    done_f.set_result(futs)
                    pending_writes.append(done_f)
            else:
                (outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")

            if not quiet:
                print(
                    f"[nextgen_mc:{res.backend}] {mpath.name}: "
                    f"compute={res.timings_sec['total_compute']:.3f}s io={t_io:.3f}s "
                    f"wall={rec['wall_sec']:.3f}s iters={res.stage2.n_iters} "
                    f"alpha={res.stage2.alpha_local:.2g} B_mot={res.stage2.b_mot_mean:.3f} A^2",
                    flush=True,
                )

        # Wait for last movie's async D2H to finish (~10ms), then free GPU buffers
        # concurrently while writer_pool finishes the last movie's parallel MRC writes!
        if prev_d2h_fut is not None:
            prev_d2h_fut.result()
            prev_d2h_fut = None
        session.release_gpu()

        # Drain all pending async writes before freeing host output ring
        while pending_writes:
            for wf in pending_writes.popleft().result():
                wf.result()

        if star_models:
            from .relion_io import write_corrected_micrographs_star
            star_entries = []
            for stem, mpath, basis, theta, movie_apix, rec in star_models:
                star_entries.append(_write_relion_metadata(
                    outdir, stem, mpath, basis, theta, movie_apix, voltage,
                    dose_per_frame, pre_exposure, gain_path, cfg.output_gauge,
                    save_noDW and cfg.do_dose_weighting, rec,
                ))
                (outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")
            write_corrected_micrographs_star(
                outdir / "corrected_micrographs.star", star_entries,
                pixel_size=movie_apix, voltage=voltage,
            )
        _write_run_records(outdir, records)
        return records
    finally:
        if prefetch_in_flight:
            try:
                ingest_pool.prefetch_cancel()
            except Exception:
                pass
        for fut in pending_writes:
            try:
                for wf in fut.result():
                    wf.result()
            except Exception:
                pass
        if ingest_close_fut is not None:
            try:
                ingest_close_fut.result()
            except Exception:
                pass
        else:
            ingest_pool.close()
        if coord_pool is not None:
            coord_pool.shutdown(wait=True)
        writer_pool.shutdown(wait=True)
        session.destroy()


def main() -> None:
    args = build_parser().parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)

    # Start CUDA device context init (~250 ms, releases GIL) BEFORE importing
    # numpy/scipy/io/pipeline (~210 ms) so both run concurrently!
    cuda_fut = None
    cuda_exec = None
    if not args.no_cuda and not args.refine_gain:
        cuda_exec = ThreadPoolExecutor(max_workers=1)
        cuda_fut = cuda_exec.submit(_preinit_cuda_device, args.gpu)

    from .io import load_movie, parse_movies_star, write_mrc_2d
    from .pipeline import MotionCorrConfig, run_motion_correction
    from .stage0_global import Stage0CaptureError

    if args.input_path.suffix.lower() == ".star":
        optics, movie_paths = parse_movies_star(args.input_path)
        apix = args.angpix if args.angpix > 0 else optics["pixel_size"]
        voltage = args.voltage if args.voltage > 0 else optics["voltage"]
    else:
        movie_paths = [args.input_path]
        apix = args.angpix if args.angpix > 0 else 1.0
        voltage = args.voltage

    cfg = MotionCorrConfig(
        spatial_kind=args.spatial_basis,
        temporal_kind=args.temporal_basis,
        bspline_grid=args.bspline_grid,
        do_dose_weighting=args.dose_weighting,
        use_velocity_blur=bool(args.use_velocity_blur and not args.no_velocity_blur),
        use_uncertainty_envelope=bool(args.use_uncertainty_envelope),
        remove_fixed_pattern=not args.no_fixed_pattern,
        zero_stripe_axes=not args.no_zero_stripe_axes,
        radial_gate=args.radial_gate,
        defect_mode="none" if args.skip_defect else "mask_inpaint",
        output_gauge=args.gauge,
        stage3_adaptive_tiles=bool(args.stage3_adaptive_tiles),
        use_cuda=not args.no_cuda,
        device_id=args.gpu,
    )
    if args.legacy_numerics:
        cfg.apply_legacy_numerics()
    if args.stage0_exact:
        cfg.stage0_max_ds = 4
        cfg.stage0_band = 6
        cfg.stage0_fine_iters = 8
        cfg.stage0_smooth_pad = False
    if args.stage1_fullres:
        cfg.stage1_decimate = 1
    if args.stage1_no_smooth_pad:
        cfg.stage1_smooth_pad_fp = False
    if args.stage1_stride_ratio is not None:
        cfg.stage1_stride_ratio = float(args.stage1_stride_ratio)
    if args.stage2_exact:
        cfg.max_iters = 80
        cfg.tol_step_px = 1e-4
        cfg.tol_rel_obj = 1e-7
        cfg.eb_outer_rounds = 3
    if args.stage3_exact_hann:
        cfg.recon_pad = 32
        cfg.recon_blend = 0
    if args.recon_pad is not None:
        cfg.recon_pad = int(args.recon_pad)
    if args.recon_blend is not None:
        cfg.recon_blend = int(args.recon_blend)

    if cuda_fut is not None:
        cuda_fut.result()
        cuda_exec.shutdown(wait=False)
        from .cuda.wrapper import get_cuda_backend

        backend = get_cuda_backend(device_id=args.gpu)
        if backend is not None:
            records = run_movie_batch_cuda(
                movie_paths=movie_paths,
                outdir=args.outdir,
                cfg=cfg,
                apix=apix,
                voltage=voltage,
                dose_per_frame=args.dose_per_frame,
                pre_exposure=args.preexposure,
                gain_path=args.gainref,
                gain_rot=args.gain_rot,
                gain_flip=args.gain_flip,
                skip_defect=args.skip_defect,
                save_noDW=args.save_noDW,
                ingest_threads=args.ingest_threads,
                enable_prefetch=not args.no_prefetch,
                write_relion_star=args.write_relion_star,
            )
            _exit_if_all_failed(records)
            return

    # Per-movie CPU fallback / LOO-gain path (still uses CUDA if enabled).
    loo_gain_map: Dict[str, Path] = {}
    if args.refine_gain:
        if args.gainref is None:
            raise ValueError("--refine_gain requires --gainref")
        from .gain_refinement import build_loo_refined_gains

        loo_gain_map, _ = build_loo_refined_gains(
            movie_paths=movie_paths,
            gain_path=args.gainref,
            out_dir=args.outdir / "loo_gains",
        )

    records = []
    star_entries = []
    out_stems = _output_stems(movie_paths)
    for mpath, stem in zip(movie_paths, out_stems):
        t0 = time.perf_counter()
        eff_gain = loo_gain_map.get(str(mpath.resolve()), args.gainref)
        movie = load_movie(
            mpath,
            gain_path=eff_gain,
            gain_rot=args.gain_rot,
            gain_flip=args.gain_flip,
            pixel_size=apix,
            voltage=voltage,
            dose_per_frame=args.dose_per_frame,
            pre_exposure=args.preexposure,
            skip_defect=args.skip_defect,
            use_native=False,
        )
        t_io = time.perf_counter() - t0
        try:
            res = run_motion_correction(movie, cfg)
        except Stage0CaptureError as error:
            records.append(_record_capture_failure(args.outdir, stem, mpath, error))
            _write_run_records(args.outdir, records)
            continue

        dw_path = args.outdir / (f"{stem}_DW.mrc" if not args.write_relion_star else f"{stem}.mrc")
        nodw_path = args.outdir / (f"{stem}.mrc" if not args.write_relion_star else f"{stem}_noDW.mrc")
        if res.stage3 is not None:
            if args.dose_weighting:
                write_mrc_2d(dw_path, res.stage3.micrograph_dw, pixel_size=movie.pixel_size)
            if args.save_noDW or not args.dose_weighting:
                write_mrc_2d(
                    nodw_path if args.dose_weighting else dw_path,
                    res.stage3.micrograph_nodw,
                    pixel_size=movie.pixel_size,
                )
            write_mrc_2d(args.outdir / f"{stem}_coverage.mrc", res.stage3.coverage_mask, pixel_size=movie.pixel_size)
            write_mrc_2d(args.outdir / f"{stem}_Bmot.mrc", res.stage2.b_mot_grid, pixel_size=movie.pixel_size)

        rec = res.summary_dict()
        rec["movie"] = str(mpath)
        rec["gain_used"] = str(eff_gain) if eff_gain is not None else None
        if args.write_relion_star:
            star_entries.append(_write_relion_metadata(
                args.outdir, stem, mpath, res.basis, res.stage2.theta, movie.pixel_size, movie.voltage,
                movie.dose_per_frame, movie.pre_exposure, eff_gain, args.gauge,
                args.save_noDW and args.dose_weighting, rec,
            ))

        rec["io_sec"] = t_io
        rec["wall_sec"] = time.perf_counter() - t0
        (args.outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")
        records.append(rec)
        print(
            f"[nextgen_mc:{res.backend}] {mpath.name}: "
            f"compute={res.timings_sec['total_compute']:.3f}s wall={rec['wall_sec']:.3f}s "
            f"iters={res.stage2.n_iters} conv={res.stage2.converged}({res.stage2.stop_reason}) "
            f"alpha={res.stage2.alpha_local:.2g} B_mot={res.stage2.b_mot_mean:.3f} A^2",
            flush=True,
        )

    if args.write_relion_star and star_entries:
        from .relion_io import write_corrected_micrographs_star

        write_corrected_micrographs_star(
            out_path=args.outdir / "corrected_micrographs.star",
            entries=star_entries,
            pixel_size=apix,
            voltage=voltage,
        )

    _write_run_records(args.outdir, records)
    _exit_if_all_failed(records)


if __name__ == "__main__":
    main()
