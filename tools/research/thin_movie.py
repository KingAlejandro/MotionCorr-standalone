#!/usr/bin/env python3
"""Electron-level binomial / multinomial thinning of integer counting movies, and a Poisson
validity audit of the thinning assumption.

Thinning (``split``)
    Each raw count c (before gain correction) is split independently into k parts with
    probabilities p_1..p_k by sequential conditional binomials:
        c_1 ~ Bin(c, p_1), c_2 ~ Bin(c - c_1, p_2 / (1 - p_1)), ..., c_k = remainder.
    The parts sum exactly to c. If c ~ Poisson(lambda), the parts are independent
    Poisson(p_j lambda) movies of the same specimen. If c is not Poisson the parts are still
    exact sub-samples, but they are correlated: for a two-way split
        Cov(c_A, c_B) = p (1 - p) (Var c - E c),
    and in Fourier space the cross-spectrum of the parts is p (1 - p) (NPS_c(k) - E c).
    The audit measures exactly this term.

    Random streams are reproducible per (seed, movie basename, frame index), so re-running a
    split, or splitting one movie on another machine, gives identical bytes.

Audit (``audit``)
    For each movie, from raw counts:
      * count histogram against a Poisson pmf of the same mean (aggregate over pixels);
      * temporal Fano factor from adjacent-frame differences, <(c_t - c_t+1)^2> / (2 <c>),
        which removes the static specimen and the per-pixel gain variation;
      * nearest-neighbour correlation and radial NPS of the adjacent-frame difference,
        normalised by the mean count (Poisson = 1 at all frequencies);
      * for a seeded two-way split A, B: mean, variance and Fano of A - B and of the
        gain-normalised gA - gB, the radial NPS of A - B (flat by construction for any count
        distribution: this is an implementation check, not a Poisson test), and the measured
        A/B noise cross-spectrum against the prediction (NPS_c / E c - 1) / 4 obtained from
        the raw NPS. The implied noise-only FRC between halves is (N - mu) / (N + mu).

Pure NumPy + tifffile. Movies are processed frame by frame.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

SCHEMA = "motioncorr-thinning/1"


# ------------------------------------------------------------------------------ RNG --------

def frame_rng(seed: int, movie_key: str, frame: int) -> np.random.Generator:
    """Independent, reproducible stream per (seed, movie, frame)."""
    h = int.from_bytes(hashlib.sha256(movie_key.encode()).digest()[:8], "little")
    ss = np.random.SeedSequence(entropy=[int(seed), h], spawn_key=(int(frame),))
    return np.random.Generator(np.random.PCG64(ss))


def thin_counts(counts: np.ndarray, probs, rng: np.random.Generator) -> list[np.ndarray]:
    """Split integer counts into len(probs) parts that sum exactly to counts."""
    probs = np.asarray(probs, dtype=np.float64)
    if probs.ndim != 1 or probs.size < 2 or np.any(probs <= 0) or abs(probs.sum() - 1) > 1e-12:
        raise ValueError(f"probabilities must be positive and sum to 1, got {probs}")
    c = np.asarray(counts)
    if not np.issubdtype(c.dtype, np.integer):
        raise ValueError("thinning needs integer counts (raw movie before gain correction)")
    if c.size and c.min() < 0:
        raise ValueError("negative counts cannot be thinned")
    remaining = c.astype(np.int64)
    left = 1.0
    parts = []
    for p in probs[:-1]:
        q = min(1.0, p / left)
        part = rng.binomial(remaining, q)
        parts.append(part)
        remaining = remaining - part
        left -= p
    parts.append(remaining)
    return [x.astype(c.dtype) for x in parts]


# ------------------------------------------------------------------------------ I/O --------

def read_tiff_stack(path):
    import tifffile
    with tifffile.TiffFile(str(path)) as tf:
        arr = tf.asarray()
        page = tf.pages[0]
        info = dict(compression=int(page.compression), dtype=str(page.dtype),
                    shape=list(arr.shape))
    if arr.ndim == 2:
        arr = arr[None]
    return arr, info


def write_tiff_stack(path, frames: np.ndarray):
    """One page per frame, Deflate (code 8), stored row order unchanged."""
    import tifffile
    with tifffile.TiffWriter(str(path)) as tw:
        for f in frames:
            tw.write(np.ascontiguousarray(f), photometric="minisblack", compression="zlib",
                     metadata=None, contiguous=False)


def sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_mrc2d(path) -> np.ndarray:
    import struct
    raw = Path(path).read_bytes()
    nx, ny, nz, mode = struct.unpack_from("<4i", raw, 0)
    nsymbt = struct.unpack_from("<i", raw, 92)[0]
    dtype = {0: np.int8, 1: np.int16, 2: np.float32, 6: np.uint16, 12: np.float16}[mode]
    a = np.frombuffer(raw, dtype=dtype, count=nx * ny * nz, offset=1024 + nsymbt)
    return a.reshape(nz, ny, nx)[0].astype(np.float32)


# ------------------------------------------------------------------------- split CLI --------

def split_movie(src: Path, outdir: Path, parts: int, seed: int, names=None) -> dict:
    t0 = time.time()
    movie, info = read_tiff_stack(src)
    probs = [1.0 / parts] * parts
    names = names or [chr(ord("A") + i) for i in range(parts)]
    key = src.name
    out = [np.empty_like(movie) for _ in range(parts)]
    for f in range(movie.shape[0]):
        split = thin_counts(movie[f], probs, frame_rng(seed, key, f))
        for j in range(parts):
            out[j][f] = split[j]
    total = sum(o.astype(np.int64) for o in out)
    if not np.array_equal(total, movie):
        raise AssertionError("thinned parts do not sum to the input")
    files = {}
    for j, name in enumerate(names):
        d = outdir / name
        d.mkdir(parents=True, exist_ok=True)
        p = d / src.name
        write_tiff_stack(p, out[j])
        files[name] = dict(path=str(p), sha256=sha256(p), mean=float(out[j].mean()))
    return dict(schema=SCHEMA, source=str(src), source_sha256=sha256(src), input=info,
                parts=parts, probabilities=probs, seed=seed, rng="PCG64 SeedSequence"
                "(entropy=[seed, sha256(basename)[:8]], spawn_key=(frame,))",
                sum_check="exact", files=files, seconds=time.time() - t0)


# ------------------------------------------------------------------------- audit -----------

def radial_profile(power2d: np.ndarray, nbins: int = 64):
    """Radial mean of a full (unshifted) 2D spectrum. Frequencies in cycles/pixel (0..0.5]."""
    ny, nx = power2d.shape
    fy = np.fft.fftfreq(ny)[:, None]
    fx = np.fft.fftfreq(nx)[None, :]
    r = np.sqrt(fx * fx + fy * fy)
    edges = np.linspace(0, 0.5, nbins + 1)
    idx = np.digitize(r.ravel(), edges) - 1
    ok = (idx >= 0) & (idx < nbins)
    s = np.bincount(idx[ok], weights=power2d.ravel()[ok], minlength=nbins)
    n = np.bincount(idx[ok], minlength=nbins)
    centers = 0.5 * (edges[1:] + edges[:-1])
    with np.errstate(invalid="ignore", divide="ignore"):
        return centers, s / n, n


def _crop_even(a: np.ndarray, size: int) -> np.ndarray:
    ny, nx = a.shape
    y0, x0 = (ny - size) // 2, (nx - size) // 2
    return a[y0:y0 + size, x0:x0 + size]


def audit_movie(src: Path, seed: int, gain=None, nps_box: int = 2048, nbins: int = 64,
                hot_factor: float = 8.0) -> dict:
    """Poisson-thinning validity metrics for one raw counting movie (TIFF row order)."""
    movie, info = read_tiff_stack(src)
    nf = movie.shape[0]
    mean_img = movie.mean(axis=0, dtype=np.float64)
    med = float(np.median(mean_img))
    good = mean_img < max(hot_factor * med, med + 10.0)          # drop hot pixels / bright defects
    good &= mean_img > 0.05 * med                                  # drop dead pixels
    n_bad = int((~good).sum())

    # Aggregate histogram vs Poisson(mean) over good pixels, all frames.
    mu = float(movie[:, good].mean(dtype=np.float64))
    counts = np.bincount(movie[:, good].ravel().astype(np.int64))
    pmf_obs = counts / counts.sum()
    kk = np.arange(min(len(pmf_obs), 12))
    pmf_poi = np.exp(-mu + kk * math.log(mu) - np.array([math.lgamma(k + 1) for k in kk]))

    # Temporal Fano from adjacent-frame differences.
    num = 0.0
    den = 0.0
    rho_x = []
    rho_y = []
    nps_acc = None
    cross_acc = None
    dnps_acc = None
    dnps_g_acc = None
    ab_stats = []
    gm = None
    if gain is not None:
        gm = gain.astype(np.float64)
    for t in range(nf - 1):
        d = movie[t].astype(np.float64) - movie[t + 1].astype(np.float64)
        num += float((d[good] ** 2).sum())
        den += float((movie[t][good].astype(np.float64) + movie[t + 1][good]).sum())
        dz = np.where(good, d, 0.0)
        v = float((dz * dz).sum())
        rho_x.append(float((dz[:, 1:] * dz[:, :-1]).sum()) / v)
        rho_y.append(float((dz[1:, :] * dz[:-1, :]).sum()) / v)
        # Raw-count noise NPS from the difference image, normalised by the mean count.
        box = _crop_even(dz, nps_box)
        P = np.abs(np.fft.fft2(box)) ** 2 / box.size / 2.0
        nps_acc = P if nps_acc is None else nps_acc + P

        # Two-way split of both frames; the noise of A and of B is isolated by the same
        # adjacent-frame difference, so specimen signal does not enter the cross-spectrum.
        a0, b0 = thin_counts(movie[t], [0.5, 0.5], frame_rng(seed, src.name, t))
        a1, b1 = thin_counts(movie[t + 1], [0.5, 0.5], frame_rng(seed, src.name, t + 1))
        da = np.where(good, a0.astype(np.float64) - a1, 0.0)
        db = np.where(good, b0.astype(np.float64) - b1, 0.0)
        FA = np.fft.fft2(_crop_even(da, nps_box))
        FB = np.fft.fft2(_crop_even(db, nps_box))
        X = (FA * np.conj(FB)).real / (nps_box * nps_box) / 2.0
        cross_acc = X if cross_acc is None else cross_acc + X

        # A - B of a single frame (signal cancels exactly): flat NPS = E c for any c.
        amb = np.where(good, a0.astype(np.float64) - b0, 0.0)
        Pd = np.abs(np.fft.fft2(_crop_even(amb, nps_box))) ** 2 / (nps_box * nps_box)
        dnps_acc = Pd if dnps_acc is None else dnps_acc + Pd
        rec = dict(mean=float(amb[good].mean()), var=float(amb[good].var()),
                   mean_c=float(movie[t][good].mean()))
        if gm is not None:
            gamb = np.where(good, gm * amb, 0.0)
            gc = gm * movie[t]
            rec.update(g_mean=float(gamb[good].mean()), g_var=float(gamb[good].var()),
                       g_mean_c=float(gc[good].mean()),
                       g2_mean_c=float((gm * gm * movie[t])[good].mean()))
            Pg = np.abs(np.fft.fft2(_crop_even(gamb, nps_box))) ** 2 / (nps_box * nps_box)
            dnps_g_acc = Pg if dnps_g_acc is None else dnps_g_acc + Pg
        ab_stats.append(rec)

    npairs = nf - 1
    fano_t = num / den
    k, nps_r, _ = radial_profile(nps_acc / npairs, nbins)
    _, cross_r, _ = radial_profile(cross_acc / npairs, nbins)
    _, dnps_r, _ = radial_profile(dnps_acc / npairs, nbins)
    mu_box = mu                                                     # mean count per pixel/frame
    nps_norm = nps_r / mu_box
    cross_norm = cross_r / mu_box                                   # prediction (nps_norm-1)/4
    pred_cross = (nps_norm - 1.0) / 4.0
    noise_frc = (nps_norm - 1.0) / (nps_norm + 1.0)

    amb_mean = float(np.mean([r["mean"] for r in ab_stats]))
    amb_var = float(np.mean([r["var"] for r in ab_stats]))
    c_mean = float(np.mean([r["mean_c"] for r in ab_stats]))
    out = dict(
        movie=src.name, frames=int(nf), shape=list(movie.shape[1:]), input=info,
        excluded_pixels=n_bad, mean_count_per_pixel_frame=mu,
        histogram=dict(k=kk.tolist(), observed=pmf_obs[:len(kk)].tolist(),
                       poisson=pmf_poi.tolist()),
        aggregate_fano=float(movie[:, good].var(dtype=np.float64) / mu),
        temporal_fano=fano_t,
        neighbour_corr=dict(x=float(np.mean(rho_x)), y=float(np.mean(rho_y))),
        nps=dict(k_cycles_per_px=k.tolist(), raw_nps_over_mean=nps_norm.tolist(),
                 ab_cross_over_mean=cross_norm.tolist(),
                 ab_cross_predicted=pred_cross.tolist(),
                 noise_only_half_frc=noise_frc.tolist(),
                 a_minus_b_nps_over_mean=(dnps_r / c_mean).tolist(),
                 box=nps_box),
        a_minus_b=dict(mean=amb_mean, var=amb_var, mean_c=c_mean,
                       var_over_mean_c=amb_var / c_mean),
    )
    if gm is not None:
        g_var = float(np.mean([r["g_var"] for r in ab_stats]))
        g2c = float(np.mean([r["g2_mean_c"] for r in ab_stats]))
        gc = float(np.mean([r["g_mean_c"] for r in ab_stats]))
        _, gn_r, _ = radial_profile(dnps_g_acc / npairs, nbins)
        out["gain_normalised_a_minus_b"] = dict(
            mean=float(np.mean([r["g_mean"] for r in ab_stats])), var=g_var,
            mean_gc=gc, fano_vs_mean_gc=g_var / gc,
            var_over_expected_E_g2c=g_var / g2c,
            nps_over_E_g2c=(gn_r / g2c).tolist())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("split", help="thin movies into k parts")
    s.add_argument("movies", nargs="+", type=Path)
    s.add_argument("--outdir", type=Path, required=True)
    s.add_argument("--parts", type=int, default=2)
    s.add_argument("--seed", type=int, default=20261218)
    a = sub.add_parser("audit", help="Poisson-thinning validity audit")
    a.add_argument("movies", nargs="+", type=Path)
    a.add_argument("--gain", type=Path, help="gain MRC in RELION orientation (rows flipped "
                   "relative to TIFF storage, as MotionCorr reads TIFF)")
    a.add_argument("--seed", type=int, default=20261218)
    a.add_argument("--nps-box", type=int, default=2048)
    a.add_argument("--json", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.cmd == "split":
        recs = []
        for m in args.movies:
            r = split_movie(m, args.outdir, args.parts, args.seed)
            recs.append(r)
            print(f"{m.name}: {args.parts}-way split in {r['seconds']:.1f}s", flush=True)
        (args.outdir / f"RECEIPT_{args.movies[0].stem}.json").write_text(
            json.dumps(recs, indent=1) + "\n")
        return 0
    gain = None
    if args.gain:
        gain = read_mrc2d(args.gain)[::-1, :]   # to TIFF storage row order
    recs = [audit_movie(m, args.seed, gain, args.nps_box) for m in args.movies]
    args.json.write_text(json.dumps(recs, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
