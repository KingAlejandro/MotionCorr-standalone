#!/usr/bin/env python3
"""Fourier ring correlation and SSNR between independent thinned sums, and reference-free
per-frame-group transfer estimated from thinned parts.

FRC / SSNR
    For two images whose noise is independent (thinned parts B and C rendered with the motion
    field estimated from a third part A), FRC(k) = Re sum B C* / sqrt(sum |B|^2 sum |C|^2) per
    ring, and SSNR(k) = FRC / (1 - FRC) is the SSNR of one part. Ring sums are returned so
    that several micrographs can be pooled before the ratio is formed (pooled FRC), which is
    what the kill tests report. ``frc_2d`` returns FRC in (radius, angle) cells.

Per-frame-group transfer
    X_g(k) = < Re F[B_g] F[C_sum]^* >_ring for frame groups g of part B. Because B_g and C share
    the specimen but not the noise, X_g(k) = T_g(k) S(k) sum_h T_h(k), so the ratio
    X_g / X_ref cancels the specimen power S(k) (CTF and envelope included) and the common
    factor, leaving the relative transfer T_g / T_ref, where T_g = a_g H_g is radiation-damage
    attenuation times any residual blur. It is compared against the Grant-Grigorieff (2015)
    exposure filter as implemented in MotionCorr (src/motioncorr_runner.cpp doseWeighting:
    Nc = 0.245 k^-1.665 + 2.81, k in 1/A, exposure divided by 0.8 at 200 kV, weight
    exp(-N / (2 Nc)) at the exposure *after* the frame).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

GG_A, GG_B, GG_C = 0.245, -1.665, 2.81


def gg_weight(k_inv_angstrom, exposure_after_frame, voltage_kv: float = 300.0):
    """MotionCorr's per-frame dose weight (before the sqrt(sum w^2) normalisation)."""
    k = np.asarray(k_inv_angstrom, dtype=np.float64)
    n = np.asarray(exposure_after_frame, dtype=np.float64)
    if abs(voltage_kv - 200) <= 2:
        n = n / 0.8
    elif abs(voltage_kv - 100) <= 2:
        n = n / 0.64
    with np.errstate(divide="ignore"):
        nc = GG_A * np.power(k, GG_B) + GG_C
    return np.exp(-n / (2.0 * nc))


def edge_taper(shape, width: int = 64) -> np.ndarray:
    """Separable raised-cosine taper to zero over ``width`` pixels at each edge."""
    def one(n):
        w = np.ones(n)
        r = 0.5 * (1 - np.cos(np.pi * (np.arange(width) + 0.5) / width))
        w[:width] = r
        w[-width:] = r[::-1]
        return w
    return one(shape[0])[:, None] * one(shape[1])[None, :]


def prepare(img: np.ndarray, taper: np.ndarray | None = None, border: int = 0) -> np.ndarray:
    a = np.asarray(img, dtype=np.float64)
    if border:
        a = a[border:-border, border:-border]
    a = a - a.mean()
    if taper is not None:
        a = a * taper
    return a


def ring_index(shape, nbins: int):
    ny, nx = shape
    fy = np.fft.fftfreq(ny)[:, None]
    fx = np.fft.rfftfreq(nx)[None, :]
    r = np.sqrt(fx * fx + fy * fy)
    idx = np.floor(r / 0.5 * nbins).astype(np.int64)
    # rfft half-plane: interior columns stand for two Fourier coefficients
    wt = np.full(r.shape, 2.0)
    wt[:, 0] = 1.0
    if nx % 2 == 0:
        wt[:, -1] = 1.0
    return idx, wt, (np.arange(nbins) + 0.5) * 0.5 / nbins


def ring_sums(a: np.ndarray, b: np.ndarray, nbins: int = 200):
    """Per-ring sums of Re(A B*), |A|^2, |B|^2 and coefficient count (k in cycles/pixel)."""
    if a.shape != b.shape:
        raise ValueError("images differ in shape")
    A = np.fft.rfft2(a)
    B = np.fft.rfft2(b)
    idx, wt, k = ring_index(a.shape, nbins)
    ok = idx < nbins
    i = idx[ok]
    w = wt[ok]
    x = np.bincount(i, weights=(w * (A * np.conj(B)).real[ok]), minlength=nbins)
    pa = np.bincount(i, weights=(w * np.abs(A[ok]) ** 2), minlength=nbins)
    pb = np.bincount(i, weights=(w * np.abs(B[ok]) ** 2), minlength=nbins)
    n = np.bincount(i, weights=w, minlength=nbins)
    return dict(k=k, x=x, pa=pa, pb=pb, n=n)


def frc_from_sums(s) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        return s["x"] / np.sqrt(s["pa"] * s["pb"])


def ssnr_from_frc(frc):
    frc = np.asarray(frc, dtype=np.float64)
    with np.errstate(invalid="ignore", divide="ignore"):
        return frc / (1.0 - frc)


def pool(sums_list):
    out = {key: np.sum([s[key] for s in sums_list], axis=0) for key in ("x", "pa", "pb", "n")}
    out["k"] = sums_list[0]["k"]
    return out


def band_mask(k_cyc_px, apix: float, resolution_a: float, rel_halfwidth: float = 0.03):
    k_a = np.asarray(k_cyc_px) / apix
    k0 = 1.0 / resolution_a
    return np.abs(k_a - k0) <= rel_halfwidth * k0


def band_frc(sums, apix, resolution_a, rel_halfwidth=0.03) -> float:
    m = band_mask(sums["k"], apix, resolution_a, rel_halfwidth)
    return float(sums["x"][m].sum() / np.sqrt(sums["pa"][m].sum() * sums["pb"][m].sum()))


def frc_2d(a: np.ndarray, b: np.ndarray, nrad: int = 50, nang: int = 18):
    """FRC in (radius, angle) cells over the half plane; angle of k in [0, pi)."""
    A = np.fft.rfft2(a)
    B = np.fft.rfft2(b)
    ny, nx = a.shape
    fy = np.fft.fftfreq(ny)[:, None] * np.ones((1, A.shape[1]))
    fx = np.fft.rfftfreq(nx)[None, :] * np.ones((ny, 1))
    r = np.sqrt(fx * fx + fy * fy)
    th = np.mod(np.arctan2(fy, fx), np.pi)
    ir = np.floor(r / 0.5 * nrad).astype(np.int64)
    it = np.minimum(np.floor(th / np.pi * nang).astype(np.int64), nang - 1)
    ok = ir < nrad
    cell = ir[ok] * nang + it[ok]
    x = np.bincount(cell, weights=(A * np.conj(B)).real[ok], minlength=nrad * nang)
    pa = np.bincount(cell, weights=np.abs(A[ok]) ** 2, minlength=nrad * nang)
    pb = np.bincount(cell, weights=np.abs(B[ok]) ** 2, minlength=nrad * nang)
    return dict(x=x.reshape(nrad, nang), pa=pa.reshape(nrad, nang), pb=pb.reshape(nrad, nang),
                k=(np.arange(nrad) + 0.5) * 0.5 / nrad,
                theta=(np.arange(nang) + 0.5) * np.pi / nang)


def group_transfer(groups_b: np.ndarray, sum_c: np.ndarray, nbins: int = 100, taper=None,
                   groups_c: np.ndarray | None = None):
    """Cross-spectra X_g(k) of each B group with the C sum. Returns dict with x (G, nbins).

    With ``groups_c`` (C split into the same frame groups), group g of B is correlated with C
    minus its own group g, so the same-frame detector noise correlation between thinned parts
    cannot enter X_g."""
    idx = wt = k = None
    xs = []
    pc = None
    Ctot = np.fft.rfft2(prepare(sum_c, taper))
    idx, wt, k = ring_index(sum_c.shape, nbins)
    ok = idx < nbins
    for i, g in enumerate(groups_b):
        C = Ctot
        if groups_c is not None:
            C = Ctot - np.fft.rfft2(prepare(groups_c[i], taper))
        G = np.fft.rfft2(prepare(g, taper))
        xs.append(np.bincount(idx[ok], weights=(wt * (G * np.conj(C)).real)[ok], minlength=nbins))
    pc = np.bincount(idx[ok], weights=(wt * np.abs(Ctot) ** 2)[ok], minlength=nbins)
    return dict(k=k, x=np.array(xs), pc=pc)


def jackknife(values_fn, items):
    """Leave-one-out jackknife standard error of a statistic of a list of items."""
    n = len(items)
    full = values_fn(items)
    loo = np.array([values_fn(items[:i] + items[i + 1:]) for i in range(n)])
    se = np.sqrt((n - 1) / n * np.sum((loo - loo.mean(axis=0)) ** 2, axis=0))
    return full, se


def transfer_analysis(b_dir: Path, c_dir: Path, apix: float, dose_per_frame: float,
                      voltage: float, border: int = 48, nbins: int = 100):
    """Pooled relative per-group transfer X_g / X_1 and the GG prediction, per resolution band.

    X_g pairs B group g with C minus its group g (different frames only). Because C then lacks
    a different group for each g, the common factor sum_h T_h differs slightly between groups;
    the prediction applies exactly the same leave-one-out construction."""
    names = sorted({p.stem for p in b_dir.glob("*.npz")} & {p.stem for p in c_dir.glob("*.npz")})
    per = []
    ranges = None
    for n in names:
        b = np.load(b_dir / f"{n}.npz")
        c = np.load(c_dir / f"{n}.npz")
        ranges = b["ranges"]
        gb = b["groups"][:, border:-border, border:-border]
        gc = c["groups"][:, border:-border, border:-border]
        sc = gc.sum(axis=0)
        t = edge_taper(sc.shape)
        per.append(group_transfer(gb, sc, nbins, t, groups_c=gc))
    k = per[0]["k"] / apix                                                # 1/A
    bands = [20.0, 12.0, 8.0, 6.0, 5.0, 4.0, 3.5, 3.0]
    G = len(ranges)

    def band_x(items, res):
        m = np.abs(k - 1.0 / res) <= 0.06 / res
        return np.sum([it["x"][:, m].sum(axis=1) for it in items], axis=0)   # (G,)

    out = dict(movies=names, group_frames=ranges.tolist(), bands={})
    for res in bands:
        def rel(items):
            x = band_x(items, res)
            return x / x[0]
        val, se = jackknife(rel, per)
        kk = 1.0 / res
        a = gg_weight(kk, dose_per_frame * np.arange(1, ranges[-1][1] + 1), voltage)
        tg = np.array([a[r0 - 1:r1].sum() for r0, r1 in ranges])
        pred = tg * (tg.sum() - tg)
        pred = pred / pred[0]
        # one-parameter fit of the critical exposure Nc to the measured relative transfer,
        # once over all groups (reference group 1) and once from group 2 on (reference 2),
        # since group 1 departs from any monotone damage curve.
        def rel2(items):
            x = band_x(items, res)
            return x / x[1]
        val2, se2 = jackknife(rel2, per)
        dose = dose_per_frame * np.arange(1, ranges[-1][1] + 1) / (0.8 if abs(voltage - 200) <= 2 else 1.0)
        fits = {}
        for lab, ref, v, e, use in (("all_groups", 0, val, se, slice(1, None)),
                                    ("from_group2", 1, val2, se2, slice(2, None))):
            best = None
            for nc in np.geomspace(0.5, 200, 400):
                w = np.exp(-dose / (2 * nc))
                p = np.array([w[r0 - 1:r1].sum() for r0, r1 in ranges])
                p = p * (p.sum() - p)
                p = p / p[ref]
                chi = float((((v - p) / np.maximum(e, 1e-6)) ** 2)[use].sum())
                if best is None or chi < best[1]:
                    best = (float(nc), chi)
            fits[lab] = dict(nc_e_A2=best[0], chi2=best[1], at_grid_edge=bool(best[0] >= 199))
        best = (fits["all_groups"]["nc_e_A2"], fits["all_groups"]["chi2"])
        nc_gg = GG_A * kk ** GG_B + GG_C
        x_tot = band_x(per, res)
        out["bands"][str(res)] = dict(measured=val.tolist(), se=se.tolist(),
                                      gg_predicted=pred.tolist(),
                                      nc_fit_e_A2=best[0], chi2=best[1], nc_gg_e_A2=nc_gg,
                                      nc_fits=fits, measured_rel_group2=val2.tolist(),
                                      se_rel_group2=se2.tolist(),
                                      gg_predicted_rel_group2=(pred / pred[1]).tolist(),
                                      group1_cross_power=float(x_tot[0]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("pair", help="FRC/SSNR between two images")
    pr.add_argument("--a", type=Path, required=True, help="first image (.npz from render_aligned or .mrc)")
    pr.add_argument("--b", type=Path, required=True)
    pr.add_argument("--apix", type=float, default=0.885)
    pr.add_argument("--border", type=int, default=48)
    pr.add_argument("--nbins", type=int, default=200)
    pr.add_argument("--json", type=Path, required=True)
    tr = sub.add_parser("transfer", help="per-frame-group transfer from thinned parts B, C")
    tr.add_argument("--b-dir", type=Path, required=True, help="B part, frame groups (.npz)")
    tr.add_argument("--c-dir", type=Path, required=True, help="C part (.npz, groups summed)")
    tr.add_argument("--apix", type=float, default=0.885)
    tr.add_argument("--dose-per-frame", type=float, default=1.277)
    tr.add_argument("--voltage", type=float, default=200.0)
    tr.add_argument("--json", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.cmd == "transfer":
        out = transfer_analysis(args.b_dir, args.c_dir, args.apix, args.dose_per_frame, args.voltage)
        args.json.write_text(json.dumps(out, indent=1) + "\n")
        print(json.dumps(out["bands"], indent=1))
        return 0

    def load(p: Path):
        if p.suffix == ".npz":
            return np.load(p)["groups"].sum(axis=0)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import motion_field as mf
        return mf.read_mrc(p)[0][0]
    a, b = load(args.a), load(args.b)
    a = prepare(a, border=args.border)
    t = edge_taper(a.shape)
    s = ring_sums(a * t, prepare(b, border=args.border) * t, args.nbins)
    frc = frc_from_sums(s)
    out = dict(k_cyc_px=s["k"].tolist(), frc=frc.tolist(), ssnr=ssnr_from_frc(frc).tolist(),
               bands={str(r): band_frc(s, args.apix, r) for r in (8, 6, 4, 3, 2.5, 2)})
    args.json.write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
