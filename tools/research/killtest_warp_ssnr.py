#!/usr/bin/env python3
"""Kill test #9: does replacing MotionCorr's bilinear local warp with a Fourier-exact (tiled
phase-ramp) or cubic-spline warp raise SSNR on real movies?

Data: 3-way binomial thinning (A, B, C) of each tutorial movie. rc2 is run on A; its motion
field theta_A is applied to B and to C with each interpolator (``render_aligned.py``; global
shift always exact), as six 4-frame group sums. The K2 counts are not exactly Poisson
(thin_movie.py audit), so B and C of the *same* frame share a small correlated noise term
(FRC ~ +0.005 near Nyquist, -0.03 near 10 A), comparable to the specimen FRC at <= 3 A. The
score therefore pairs different frames only: FRC(B_odd groups, C_even groups) pooled with
FRC(B_even, C_odd). Different frames have independent counts, so neither detector correlation
nor interpolator smoothing of noise can enter. The same-frame FRC(B_all, C_all) is reported as a
diagnostic. Ring sums are pooled over movies; uncertainties are leave-one-movie-out jackknife.

Prediction for bilinear relative to an exact shift, from the field actually applied: a pixel
whose source coordinate has fractional part (fx, fy) passes signal with phase-referenced
response h~ = prod_axes [(1 - f) + f e^{2 pi i k}] e^{-2 pi i k f} and noise power
|h|^2 = prod_axes [(1 - f)^2 + f^2 + 2 f (1 - f) cos 2 pi k]. Summing F frames,
SSNR_bilinear / SSNR_exact = < |mean_f h~|^2 >_x / < mean_f |h|^2 >_x, ring-averaged. With f
uniform this tends to the textbook sinc^4(k) / (2/3 + 1/3 cos 2 pi k) per axis, which is also
reported.

Pre-declared verdict: PASS if the better alternative raises pooled SSNR by >= 3% at 3 A or at
2.5 A with the 2-sigma jackknife interval above zero; KILL otherwise.

Amendment (after a 4-movie partial run, before the 24-movie result): micrograph-level
cross-frame SSNR at 3 and 2.5 A is consistent with zero, so the ratio there has no meaningful
precision. The verdict is UNRESOLVED when the jackknife SE of every alternative's ratio exceeds
0.05 at both 3 and 2.5 A; KILL then requires a resolved ratio. 4 and 6 A are reported as the
measurable bands and compared with the prediction.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motion_field as mf  # noqa: E402
from score_thinned_frc import (band_mask, edge_taper, prepare, ring_sums,  # noqa: E402
                               ssnr_from_frc)
from render_aligned import local_field_image  # noqa: E402

RES = (8.0, 6.0, 4.0, 3.0, 2.5, 2.0)


def load_groups(p: Path) -> np.ndarray:
    return np.load(p)["groups"].astype(np.float64)


def movie_sums(b: Path, c: Path, border: int, nbins: int, same_frame: bool = False):
    """Cross-frame ring sums: (B odd groups x C even groups) + (B even x C odd).
    same_frame=True gives the naive FRC(sum B, sum C) instead (diagnostic)."""
    B, C = load_groups(b), load_groups(c)
    t = edge_taper(prepare(B[0], border=border).shape)

    def rs(x, y):
        return ring_sums(prepare(x, border=border) * t, prepare(y, border=border) * t, nbins)
    if same_frame:
        return rs(B.sum(0), C.sum(0))
    if len(B) < 2:
        raise ValueError(f"{b}: cross-frame pairing needs frame groups")
    s1 = rs(B[0::2].sum(0), C[1::2].sum(0))
    s2 = rs(B[1::2].sum(0), C[0::2].sum(0))
    return {k: (s1[k] + s2[k] if k != "k" else s1[k]) for k in s1}


def band_ssnr(sums, apix, res):
    m = band_mask(sums["k"], apix, res)
    frc = sums["x"][m].sum() / np.sqrt(sums["pa"][m].sum() * sums["pb"][m].sum())
    return float(ssnr_from_frc(frc))


def pooled(sums_list):
    return {k: (np.sum([s[k] for s in sums_list], axis=0) if k != "k" else sums_list[0]["k"])
            for k in sums_list[0]}


def jack(stat, items):
    n = len(items)
    full = stat(items)
    loo = np.array([stat(items[:i] + items[i + 1:]) for i in range(n)])
    return float(full), float(np.sqrt((n - 1) / n * ((loo - loo.mean()) ** 2).sum()))


def bilinear_prediction(star_path: Path, apix: float, step: int = 64, n_theta: int = 36):
    """SSNR_bilinear / SSNR_exact predicted from the applied local field, per resolution."""
    st = mf.read_motion_star(star_path)
    fr = []
    for f in range(1, st.n_frames + 1):
        lx, ly = local_field_image(st, f - st.first_frame, st.ny, st.nx, step=step)
        iy, ix = np.mgrid[0:st.ny:step, 0:st.nx:step]
        fr.append(np.stack([np.mod(ix - lx, 1.0), np.mod(iy - ly, 1.0)], axis=-1))
    fr = np.array(fr).reshape(st.n_frames, -1, 2)                     # (F, X, 2)
    out = {}
    th = (np.arange(n_theta) + 0.5) * np.pi / n_theta
    for res in RES:
        k = apix / res
        num = den = uni_num = uni_den = 0.0
        for t in th:
            kx, ky = k * np.cos(t), k * np.sin(t)
            h = 1.0 + 0j
            p = 1.0
            for kk, f in ((kx, fr[..., 0]), (ky, fr[..., 1])):
                e = np.exp(2j * np.pi * kk)
                h = h * ((1 - f) + f * e) * np.exp(-2j * np.pi * kk * f)
                p = p * ((1 - f) ** 2 + f ** 2 + 2 * f * (1 - f) * np.cos(2 * np.pi * kk))
            num += float((np.abs(h.mean(axis=0)) ** 2).mean())
            den += float(p.mean())
            s4 = np.sinc(kx) ** 4 * np.sinc(ky) ** 4
            nn = (2 / 3 + np.cos(2 * np.pi * kx) / 3) * (2 / 3 + np.cos(2 * np.pi * ky) / 3)
            uni_num += s4
            uni_den += nn
        out[str(res)] = dict(applied_field=num / den, uniform_fraction=uni_num / uni_den)
    lmax = float(np.abs(fr - 0).max())
    return out, lmax


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--render-dir", type=Path, required=True,
                    help="contains B_<method>/ and C_<method>/ .npz trees")
    ap.add_argument("--stars", type=Path, required=True, help="theta_A motion STAR dir")
    ap.add_argument("--methods", nargs="+", default=["bilinear", "fourier_tiled", "spline3"])
    ap.add_argument("--apix", type=float, default=0.885)
    ap.add_argument("--border", type=int, default=48)
    ap.add_argument("--nbins", type=int, default=200)
    ap.add_argument("--json", type=Path, required=True)
    args = ap.parse_args(argv)

    names = None
    for m in args.methods:
        have = {p.stem for p in (args.render_dir / f"B_{m}").glob("*.npz")} & \
               {p.stem for p in (args.render_dir / f"C_{m}").glob("*.npz")}
        names = have if names is None else names & have
    names = sorted(names)
    sums = {m: [movie_sums(args.render_dir / f"B_{m}" / f"{n}.npz",
                           args.render_dir / f"C_{m}" / f"{n}.npz", args.border, args.nbins)
                for n in names] for m in args.methods}
    same = [movie_sums(args.render_dir / "B_bilinear" / f"{n}.npz",
                       args.render_dir / "C_bilinear" / f"{n}.npz", args.border, args.nbins,
                       same_frame=True) for n in names]
    diag = {}
    for res in RES:
        ps, pc = pooled(same), pooled(sums["bilinear"])
        m = band_mask(ps["k"], args.apix, res)
        diag[str(res)] = dict(
            frc_same_frame=float(ps["x"][m].sum() / np.sqrt(ps["pa"][m].sum() * ps["pb"][m].sum())),
            frc_cross_frame=float(pc["x"][m].sum() / np.sqrt(pc["pa"][m].sum() * pc["pb"][m].sum())))

    res_out = {}
    for res in RES:
        row = {}
        for m in args.methods:
            v, se = jack(lambda it: band_ssnr(pooled(it), args.apix, res), sums[m])
            row[m] = dict(ssnr=v, se=se)
        for m in args.methods:
            if m == "bilinear":
                continue
            pairs = list(zip(sums[m], sums["bilinear"]))

            def ratio(it):
                return band_ssnr(pooled([a for a, _ in it]), args.apix, res) / \
                    band_ssnr(pooled([b for _, b in it]), args.apix, res)
            v, se = jack(ratio, pairs)
            row[f"gain_{m}_over_bilinear"] = dict(ratio=v, se=se)
        res_out[str(res)] = row

    preds = []
    for n in names:
        p, _ = bilinear_prediction(args.stars / f"{n}.star", args.apix)
        preds.append(p)
    pred = {str(r): dict(applied_field=float(np.mean([p[str(r)]["applied_field"] for p in preds])),
                         uniform_fraction=float(preds[0][str(r)]["uniform_fraction"]))
            for r in RES}

    best = None
    for m in args.methods:
        if m == "bilinear":
            continue
        for r in ("3.0", "2.5"):
            g = res_out[r][f"gain_{m}_over_bilinear"]
            ok = (g["ratio"] - 1 >= 0.03) and (g["ratio"] - 2 * g["se"] > 1.0)
            if ok:
                best = (m, r)
    pooled_frc = {m: (lambda s: (s["x"] / np.sqrt(s["pa"] * s["pb"])).tolist())(pooled(sums[m]))
                  for m in args.methods}
    resolved = any(res_out[r][f"gain_{m}_over_bilinear"]["se"] <= 0.05
                   for m in args.methods if m != "bilinear" for r in ("3.0", "2.5"))
    verdict = "PASS" if best else ("KILL" if resolved else "UNRESOLVED")
    out = dict(schema="killtest-warp/1", n_movies=len(names), movies=names,
               bands=res_out, predicted_bilinear_over_exact=pred,
               same_vs_cross_frame_frc_bilinear=diag,
               k_cyc_px=sums[args.methods[0]][0]["k"].tolist(), pooled_frc=pooled_frc,
               verdict=dict(verdict=verdict, passing=best, resolved_at_3_or_2p5=resolved,
                            rule=">= 3% SSNR gain at 3 A or 2.5 A, 2-sigma above zero; "
                                 "UNRESOLVED if ratio SE > 0.05 at both"))
    args.json.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(dict(bands=res_out, predicted=pred, diag=diag, verdict=out["verdict"]), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
