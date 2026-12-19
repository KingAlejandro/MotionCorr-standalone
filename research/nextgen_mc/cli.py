"""Command-line interface for nextgen_mc."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .io import load_movie, parse_movies_star, write_mrc_2d
from .pipeline import MotionCorrConfig, run_motion_correction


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
    ap.add_argument("--gauge", choices=["centroid", "frame0"], default="centroid")
    ap.add_argument("--no_cuda", action="store_true")
    ap.add_argument("--gpu", type=int, default=0)
    ap.add_argument("--no_fixed_pattern", action="store_true")
    ap.add_argument("--no_velocity_blur", action="store_true")
    return ap


def main() -> None:
    args = build_parser().parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)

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
        use_velocity_blur=not args.no_velocity_blur,
        remove_fixed_pattern=not args.no_fixed_pattern,
        output_gauge=args.gauge,
        use_cuda=not args.no_cuda,
        device_id=args.gpu,
    )

    records = []
    for mpath in movie_paths:
        t0 = time.perf_counter()
        movie = load_movie(
            mpath,
            gain_path=args.gainref,
            gain_rot=args.gain_rot,
            gain_flip=args.gain_flip,
            pixel_size=apix,
            voltage=voltage,
            dose_per_frame=args.dose_per_frame,
            pre_exposure=args.preexposure,
            skip_defect=args.skip_defect,
        )
        t_io = time.perf_counter() - t0
        res = run_motion_correction(movie, cfg)

        stem = mpath.stem
        if res.stage3 is not None:
            if args.dose_weighting:
                write_mrc_2d(args.outdir / f"{stem}_DW.mrc", res.stage3.micrograph_dw, pixel_size=movie.pixel_size)
            if args.save_noDW or not args.dose_weighting:
                write_mrc_2d(args.outdir / f"{stem}.mrc", res.stage3.micrograph_nodw, pixel_size=movie.pixel_size)
            write_mrc_2d(args.outdir / f"{stem}_coverage.mrc", res.stage3.coverage_mask, pixel_size=movie.pixel_size)
            write_mrc_2d(args.outdir / f"{stem}_Bmot.mrc", res.stage2.b_mot_grid, pixel_size=movie.pixel_size)

        rec = res.summary_dict()
        rec["movie"] = str(mpath)
        rec["io_sec"] = t_io
        rec["wall_sec"] = time.perf_counter() - t0
        (args.outdir / f"{stem}_nextgen.json").write_text(json.dumps(rec, indent=2) + "\n")
        records.append(rec)
        print(
            f"[nextgen_mc:{res.backend}] {mpath.name}: "
            f"compute={res.timings_sec['total_compute']:.3f}s wall={rec['wall_sec']:.3f}s "
            f"iters={res.stage2.n_iters} alpha={res.stage2.alpha_local:.2g} "
            f"B_mot={res.stage2.b_mot_mean:.3f} A^2",
            flush=True,
        )

    (args.outdir / "run_summary.json").write_text(json.dumps(records, indent=2) + "\n")


if __name__ == "__main__":
    main()
