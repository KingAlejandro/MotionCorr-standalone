#!/usr/bin/env python3
"""Apply a MotionCorr motion STAR to a (thinned) raw TIFF movie and write aligned frame-group
sums, with a choice of local-warp interpolator.

The global shift is always applied exactly (Fourier phase ramp, ``motion_field.shift_frame_fourier``,
the program's own convention). The local polynomial residual is then applied by one of:

  bilinear       port of realSpaceInterpolation_ThirdOrderPolynomial (``motion_field.apply_local_model``)
  spline3        interpolating cubic B-spline (scipy.ndimage.map_coordinates, order 3, prefiltered)
  fourier_tiled  overlapping sin^2-blended tiles (partition of unity, hop = tile/2); each tile is
                 shifted exactly by the field at its centre with a Fourier phase ramp

Orientation: MotionCorr flips TIFF rows on read (src/rwTIFF.h), so frames are flipped here and
the gain MRC is used as stored. Hot pixels listed in the STAR are replaced by the mean of their
eight neighbours (MotionCorr draws a random neighbour value instead). No dose weighting.

Output: an .npz with ``groups`` (G, ny, nx) float32 and the group frame ranges.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motion_field as mf  # noqa: E402
from thin_movie import read_tiff_stack, read_mrc2d  # noqa: E402

METHODS = ("bilinear", "spline3", "fourier_tiled")


def local_field_image(star: mf.MotionStar, z: float, ny: int, nx: int, step: int = 1):
    """Polynomial residual (Lx, Ly) in px on the pixel grid (or a subsampled grid)."""
    iy, ix = np.mgrid[0:ny:step, 0:nx:step]
    u = ix / nx - 0.5
    v = iy / ny - 0.5
    t = np.array([z, z * z, z * z * z])

    def poly(c):
        g = [c[3 * k:3 * k + 3] @ t for k in range(6)]
        return g[0] + g[1] * u + g[2] * u * u + g[3] * v + g[4] * v * v + g[5] * u * v

    if star.coeff_x is None:
        return np.zeros(iy.shape), np.zeros(iy.shape)
    return poly(star.coeff_x), poly(star.coeff_y)


def warp_spline3(frame: np.ndarray, star: mf.MotionStar, z: float) -> np.ndarray:
    from scipy.ndimage import map_coordinates, spline_filter
    ny, nx = frame.shape
    if star.coeff_x is None:
        return frame.copy()
    lx, ly = local_field_image(star, z, ny, nx)
    iy, ix = np.mgrid[0:ny, 0:nx]
    coeffs = spline_filter(frame, order=3, mode="mirror")
    return map_coordinates(coeffs, [iy - ly, ix - lx], order=3, prefilter=False, mode="mirror")


def warp_fourier_tiled(frame: np.ndarray, star: mf.MotionStar, z: float, tile: int = 128) -> np.ndarray:
    ny, nx = frame.shape
    if star.coeff_x is None:
        return frame.copy()
    hop = tile // 2
    lx_c, ly_c = local_field_image(star, z, ny, nx, step=8)
    margin = int(np.ceil(max(np.abs(lx_c).max(), np.abs(ly_c).max()))) + 32
    pad = hop + margin
    # extra `tile` on the high side: the last tile may start up to hop - 1 px before the edge
    big = np.pad(frame, ((pad, pad + tile), (pad, pad + tile)), mode="reflect")
    n = np.arange(tile)
    w1 = np.sin(np.pi * (n + 0.5) / tile) ** 2
    win = w1[:, None] * w1[None, :]
    out = np.zeros((ny + 2 * hop + tile, nx + 2 * hop + tile))
    ext = tile + 2 * margin
    fy = np.fft.fftfreq(ext)[:, None]
    fx = np.fft.rfftfreq(ext)[None, :]
    for y0 in range(-hop, ny, hop):
        for x0 in range(-hop, nx, hop):
            cy, cx = y0 + tile / 2.0, x0 + tile / 2.0
            u, v = cx / nx - 0.5, cy / ny - 0.5
            t = np.array([z, z * z, z * z * z])
            sp = np.array([1, u, u * u, v, v * v, u * v])
            sx = float(sum(sp[k] * (star.coeff_x[3 * k:3 * k + 3] @ t) for k in range(6)))
            sy = float(sum(sp[k] * (star.coeff_y[3 * k:3 * k + 3] @ t) for k in range(6)))
            yy, xx = y0 + pad - margin, x0 + pad - margin
            blk = big[yy:yy + ext, xx:xx + ext]
            F = np.fft.rfft2(blk)
            F *= np.exp(-2j * np.pi * (fx * sx + fy * sy))
            sh = np.fft.irfft2(F, s=(ext, ext))[margin:margin + tile, margin:margin + tile]
            out[y0 + hop:y0 + hop + tile, x0 + hop:x0 + hop + tile] += win * sh
    return out[hop:hop + ny, hop:hop + nx]


def fill_hot_pixels(frame: np.ndarray, hot) -> None:
    ny, nx = frame.shape
    for x, y in hot:
        ix, iy = int(round(x)), int(round(y))
        if 0 < ix < nx - 1 and 0 < iy < ny - 1:
            nb = frame[iy - 1:iy + 2, ix - 1:ix + 2]
            frame[iy, ix] = (nb.sum() - nb[1, 1]) / 8.0


def load_frames(movie_path: Path, gain_path: Path | None):
    raw, _ = read_tiff_stack(movie_path)
    frames = raw[:, ::-1, :].astype(np.float64)          # RELION row order
    if gain_path is not None:
        g = read_mrc2d(gain_path).astype(np.float64)
        if g.shape != frames.shape[1:]:
            raise ValueError(f"gain {g.shape} does not match movie {frames.shape[1:]}")
        frames *= g[None]
    return frames


def render(movie_path, star_path, gain_path, groups, method="bilinear", hot_star=None):
    star = mf.read_motion_star(star_path)
    frames = load_frames(Path(movie_path), Path(gain_path) if gain_path else None)
    nf, ny, nx = frames.shape
    if (star.nx, star.ny, star.n_frames) != (nx, ny, nf):
        raise ValueError("STAR geometry does not match movie")
    hot = mf.read_motion_star(hot_star).hot_pixels if hot_star else star.hot_pixels
    out = np.zeros((len(groups), ny, nx), dtype=np.float64)
    for gi, (f0, f1) in enumerate(groups):          # 1-based inclusive
        for f in range(f0, f1 + 1):
            fr = frames[f - 1].copy()
            fill_hot_pixels(fr, hot)
            g = mf.shift_frame_fourier(fr, star.global_shift_x[f - 1], star.global_shift_y[f - 1])
            z = f - star.first_frame
            if method == "bilinear":
                w = mf.apply_local_model(g, star, z)
            elif method == "spline3":
                w = warp_spline3(g, star, z)
            elif method == "fourier_tiled":
                w = warp_fourier_tiled(g, star, z)
            else:
                raise ValueError(method)
            out[gi] += w
    return out.astype(np.float32)


def parse_groups(text: str, n_frames: int):
    if text == "all":
        return [(1, n_frames)]
    if text.startswith("every"):
        k = int(text[5:])
        return [(s, min(s + k - 1, n_frames)) for s in range(1, n_frames + 1, k)]
    out = []
    for part in text.split(","):
        a, b = part.split("-")
        out.append((int(a), int(b)))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--movie", type=Path, required=True)
    ap.add_argument("--star", type=Path, required=True, help="motion STAR whose field is applied")
    ap.add_argument("--gain", type=Path)
    ap.add_argument("--groups", default="all", help="'all', 'everyK' or '1-5,6-10,...' (1-based)")
    ap.add_argument("--method", choices=METHODS, default="bilinear")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    t0 = time.time()
    star = mf.read_motion_star(args.star)
    groups = parse_groups(args.groups, star.n_frames)
    imgs = render(args.movie, args.star, args.gain, groups, args.method)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(args.out, groups=imgs, ranges=np.array(groups),
             meta=json.dumps(dict(movie=str(args.movie), star=str(args.star), method=args.method,
                                  gain=str(args.gain), seconds=time.time() - t0)))
    print(f"{args.out.name}: {len(groups)} groups, {args.method}, {time.time() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
