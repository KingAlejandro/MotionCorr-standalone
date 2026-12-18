#!/usr/bin/env python3
"""Cramer-Rao efficiency audit of MotionCorr's motion-field estimate on known-motion fixtures,
plus the real-data first-frame velocity distribution and the SSNR gain it implies for
blur-aware frame weighting (#2).

Model-matched CRB
    The bound is computed for the estimator class MotionCorr uses: a free global shift per
    frame (frame 1 pinned to 0) plus the third-order polynomial local model
    {u, u^2, v, v^2, uv} x {z, z^2, z^3} (the spatially constant polynomial terms are absorbed
    by the free global shifts). The specimen template is an unknown nuisance. Linearising
    y_f(x) = T(x - d_f(x)) + n, with Fisher density G(x) = grad T grad T^T / var(x) (Gaussian
    noise: var = sigma^2; Poisson counts: var = lambda(x)), and writing d_{f,a}(x) = S(x)^T B_f theta_a
    with S = [1, u, u^2, v, v^2, uv]:

        I_ab = sum_f B_f^T M_ab B_f - (1/N) (sum_f B_f)^T M_ab (sum_f B_f),
        M_ab[s, s'] = sum_x G_ab(x) S_s(x) S_s'(x).

    The second term is the cost of not knowing the template. The moments make the pixel sum
    exact. The CRB of the field at (x, f) is S(x)^T B_f I^-1 B_f^T S(x) per axis; it is averaged
    over the same evaluation points and frames as the measured MSE (gauge: frame 1).

Efficiency eta = CRB / MSE (MSE over noise replicates, so it includes bias); eta_var uses the
replicate variance only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motion_field as mf  # noqa: E402
from score_thinned_frc import gg_weight  # noqa: E402

FD8 = np.array([1 / 280, -4 / 105, 1 / 5, -4 / 5, 0.0, 4 / 5, -1 / 5, 4 / 105, -1 / 280])


# ------------------------------------------------------------------------- Fisher ----------

def spatial_S(x, y, nx, ny):
    u = np.asarray(x, dtype=np.float64) / nx - 0.5
    v = np.asarray(y, dtype=np.float64) / ny - 0.5
    return np.stack([np.ones_like(u), u, u * u, v, v * v, u * v], axis=0)  # (6, ...)


def fisher_moments(gxx, gxy, gyy, nx, ny, block: int = 256):
    """M[a, b, s, s'] = sum_x G_ab(x) S_s(x) S_s'(x) over the pixel grid."""
    M = np.zeros((2, 2, 6, 6))
    G = {(0, 0): gxx, (0, 1): gxy, (1, 0): gxy, (1, 1): gyy}
    for y0 in range(0, ny, block):
        iy, ix = np.mgrid[y0:min(y0 + block, ny), 0:nx]
        S = spatial_S(ix, iy, nx, ny).reshape(6, -1)
        for (a, b), g in G.items():
            w = g[y0:y0 + block].ravel()
            M[a, b] += (S * w) @ S.T
    return M


def frame_B(n_frames: int):
    """B_f (6 x n_theta_axis): theta_axis = [g_2..g_N, c_{s=1..5, t=1..3}]."""
    nth = (n_frames - 1) + 15
    Bs = []
    for f in range(1, n_frames + 1):
        z = f - 1.0
        B = np.zeros((6, nth))
        if f >= 2:
            B[0, f - 2] = 1.0
        T = np.array([z, z * z, z ** 3])
        for s in range(1, 6):
            B[s, (n_frames - 1) + 3 * (s - 1):(n_frames - 1) + 3 * s] = T
        Bs.append(B)
    return np.array(Bs)


def model_fisher(M, n_frames: int, template_known: bool = False):
    Bs = frame_B(n_frames)
    nth = Bs.shape[2]
    I = np.zeros((2 * nth, 2 * nth))
    Bsum = Bs.sum(axis=0)
    for a in range(2):
        for b in range(2):
            blk = np.einsum("fsi,st,ftj->ij", Bs, M[a, b], Bs)
            if not template_known:
                blk -= Bsum.T @ M[a, b] @ Bsum / n_frames
            I[a * nth:(a + 1) * nth, b * nth:(b + 1) * nth] = blk
    return I, Bs


def field_crb(I, Bs, x, y, nx, ny):
    """Mean over points and frames 2..N of the CRB of |d_f(x)|^2 (both axes), px^2.
    Also returns per-frame values."""
    cov = np.linalg.inv(I)
    nth = Bs.shape[2]
    S = spatial_S(x, y, nx, ny)                         # (6, P)
    per_frame = []
    for B in Bs[1:]:
        J = S.T @ B                                     # (P, nth)
        vx = np.einsum("pi,ij,pj->p", J, cov[:nth, :nth], J)
        vy = np.einsum("pi,ij,pj->p", J, cov[nth:, nth:], J)
        per_frame.append(float((vx + vy).mean()))
    return float(np.mean(per_frame)), per_frame


def global_crb_simple(M, n_frames):
    """CRB of a rigid per-frame shift relative to frame 1 with unknown template: 2 G^-1 per
    frame, G = whole-image Fisher (2x2). Reported for orientation."""
    G = M[:, :, 0, 0]
    return float(np.trace(2 * np.linalg.inv(G)))


def grad_fd8(img):
    """8th-order central differences (exact to <0.1% below 0.16 cycles/px), edges via np.gradient."""
    from scipy.ndimage import correlate1d
    gx = correlate1d(img, FD8, axis=1, mode="nearest")
    gy = correlate1d(img, FD8, axis=0, mode="nearest")
    gx[:, :4] = np.gradient(img, axis=1)[:, :4]
    gx[:, -4:] = np.gradient(img, axis=1)[:, -4:]
    gy[:4] = np.gradient(img, axis=0)[:4]
    gy[-4:] = np.gradient(img, axis=0)[-4:]
    return gx, gy


# ------------------------------------------------------------------- measured MSE ----------

def measured_errors(star_paths, truth_fn, x, y):
    """err[r, f, p, 2] for each replicate STAR, gauge frame 1, frames 2..N."""
    errs = []
    for sp in star_paths:
        st = mf.read_motion_star(sp)
        frames = np.arange(1, st.n_frames + 1)
        rec = st.field(frames, x, y)
        rec = rec - rec[0][None]
        tru = truth_fn(st.n_frames)
        tru = tru - tru[0][None]
        errs.append((rec - tru)[1:])
    return np.array(errs)


def efficiency(crb, errs):
    mse = float((errs ** 2).sum(axis=-1).mean())
    out = dict(crb_px2=crb, mse_px2=mse, rmse_px=float(np.sqrt(mse)),
               crb_rmse_px=float(np.sqrt(crb)), eta=crb / mse, n_replicates=int(errs.shape[0]))
    if errs.shape[0] >= 2:
        mean = errs.mean(axis=0)
        var = float(((errs - mean) ** 2).sum(axis=-1).mean() * errs.shape[0] / (errs.shape[0] - 1))
        out.update(var_px2=var, bias2_px2=float((mean ** 2).sum(axis=-1).mean()), eta_var=crb / var)
    return out


# ------------------------------------------------------- estimator diagnosis (refit) -------

def refit_star(st: mf.MotionStar, offset: bool):
    """Refit MotionCorr's 18-term polynomial to the STAR's own patch shifts (z = f - 0.5, the
    group centre MotionCorr uses). offset=True adds a per-patch constant nuisance (the error
    that frame-1 anchoring puts on every frame of a patch) and drops it from the model."""
    rows = st.local_shifts
    f = np.array([r["rlnMicrographFrameNumber"] for r in rows])
    x = np.array([r["rlnCoordinateX"] for r in rows])
    y = np.array([r["rlnCoordinateY"] for r in rows])
    obs = np.stack([[r["rlnMicrographShiftX"] for r in rows],
                    [r["rlnMicrographShiftY"] for r in rows]], axis=1)
    z = f - 0.5
    S = spatial_S(x, y, st.nx, st.ny)                         # (6, n)
    T = np.stack([z, z * z, z ** 3])                          # (3, n)
    X = np.einsum("sn,tn->nst", S, T).reshape(len(z), 18)
    if offset:
        keys = sorted(set(zip(x.tolist(), y.tolist())))
        lut = {k: i for i, k in enumerate(keys)}
        O = np.zeros((len(z), len(keys)))
        O[np.arange(len(z)), [lut[k] for k in zip(x.tolist(), y.tolist())]] = 1.0
        X = np.concatenate([X, O], axis=1)
    out = st.copy()
    cx, *_ = np.linalg.lstsq(X, obs[:, 0], rcond=None)
    cy, *_ = np.linalg.lstsq(X, obs[:, 1], rcond=None)
    out.coeff_x, out.coeff_y = cx[:18], cy[:18]
    return out


def refit_errors(star_paths, truth_fn, x, y):
    """Field errors of MotionCorr's STAR, of a plain refit (must reproduce it) and of the
    offset-nuisance refit, all with MotionCorr's own global shifts."""
    res = {}
    for lab, fn in (("motioncorr", lambda st: st),
                    ("refit", lambda st: refit_star(st, False)),
                    ("refit_patch_offset", lambda st: refit_star(st, True))):
        errs = []
        for sp in star_paths:
            st = fn(mf.read_motion_star(sp))
            frames = np.arange(1, st.n_frames + 1)
            rec = st.field(frames, x, y)
            rec = rec - rec[0][None]
            tru = truth_fn(st.n_frames)
            tru = tru - tru[0][None]
            errs.append((rec - tru)[1:])
        errs = np.array(errs)
        res[lab] = dict(mse_px2=float((errs ** 2).sum(-1).mean()))
    return res


# ------------------------------------------------------------------------ fixtures ---------

def km_case(km_dir: Path, case: str, star_paths, gen_dir: Path):
    sys.path.insert(0, str(gen_dir))
    import hashlib
    import generate_known_motion_fixture as gk
    gt = json.loads((km_dir / f"{case}_ground_truth.json").read_text())
    geo = gt["geometry"]
    nx, ny, F = geo["nx"], geo["ny"], geo["n_frames"]
    seed = gk.BASE_SEED + int(hashlib.sha256(case.encode()).hexdigest()[:8], 16) % 100000
    rng = np.random.default_rng(seed)
    cx, cy, sig, amp = gk.make_particles(rng, nx, ny)
    iy, ix = np.mgrid[0:ny, 0:nx].astype(np.float64)
    boxes = gk.particle_boxes(cx, cy, sig, (0.0, 0.0), nx, ny, slack=4.0)
    h = 1e-3
    gx = (gk.render(cx, cy, sig, amp, ix + h, iy, nx, ny, boxes=boxes)
          - gk.render(cx, cy, sig, amp, ix - h, iy, nx, ny, boxes=boxes)) / (2 * h)
    gy = (gk.render(cx, cy, sig, amp, ix, iy + h, nx, ny, boxes=boxes)
          - gk.render(cx, cy, sig, amp, ix, iy - h, nx, ny, boxes=boxes)) / (2 * h)
    # The fixture image is base(x - M): the gradient of the clean frame is minus the gradient
    # of base at the source point; the sign drops out of G.
    s2 = gt["noise"]["absolute_sigma"] ** 2
    M = fisher_moments(gx * gx / s2, gx * gy / s2, gy * gy / s2, nx, ny)
    I, Bs = model_fisher(M, F)
    Ik, _ = model_fisher(M, F, template_known=True)
    x = np.asarray(gt["grid"]["x"], float)
    y = np.asarray(gt["grid"]["y"], float)
    crb, per_frame = field_crb(I, Bs, x, y, nx, ny)
    crb_known, _ = field_crb(Ik, Bs, x, y, nx, ny)
    truth = np.asarray(gt["expected_applied_field"], float)
    errs = measured_errors(star_paths, lambda n: truth, x, y)
    out = efficiency(crb, errs)
    out["refit_diagnosis"] = refit_errors(star_paths, lambda n: truth, x, y)
    out.update(case=case, geometry=geo, noise_sigma=gt["noise"]["absolute_sigma"],
               crb_template_known_px2=crb_known, crb_per_frame_px2=per_frame,
               rigid_shift_crb_px2=global_crb_simple(M, F),
               measured_per_frame_mse_px2=(errs ** 2).sum(axis=-1).mean(axis=(0, 2)).tolist(),
               stars=[str(p) for p in star_paths])
    return out


def census_case(expectation: Path, receipts, star_paths, gen_dir: Path):
    sys.path.insert(0, str(gen_dir))
    import generate_realistic_motion as gen
    r = json.loads(Path(receipts[0]).read_text())["recipe"]
    e = np.load(expectation, mmap_mode="r")[0].astype(np.float64)   # unit-dose expectation
    gx, gy = grad_fd8(e)
    lam = e * r["dose"]
    w = r["dose"] ** 2 / lam
    M = fisher_moments(w * gx * gx, w * gx * gy, w * gy * gy, r["nx"], r["ny"])
    F = r["frames"]
    I, Bs = model_fisher(M, F)
    x, y = np.meshgrid(np.linspace(32, r["nx"] - 33, 33), np.linspace(32, r["ny"] - 33, 33))
    x, y = x.ravel(), y.ravel()
    crb, per_frame = field_crb(I, Bs, x, y, r["nx"], r["ny"])

    def truth_fn(n):
        return -np.stack([gen.displacement(r, f, x, y) for f in range(n)])
    errs = measured_errors(star_paths, truth_fn, x, y)
    out = efficiency(crb, errs)
    out["refit_diagnosis"] = refit_errors(star_paths, truth_fn, x, y)
    out.update(case=f"census_{r['condition']}", recipe=r, crb_per_frame_px2=per_frame,
               rigid_shift_crb_px2=global_crb_simple(M, F),
               measured_per_frame_mse_px2=(errs ** 2).sum(axis=-1).mean(axis=(0, 2)).tolist(),
               stars=[str(p) for p in star_paths])
    return out


# ------------------------------------------------------------------ velocities / #2 --------

def intra_frame_motion(d):
    """Per-frame motion vector during exposure from frame-average positions d (F, 2)."""
    v = np.empty_like(d)
    v[1:-1] = 0.5 * (d[2:] - d[:-2])
    v[0] = d[1] - d[0]
    v[-1] = d[-1] - d[-2]
    return v


def blur_gain(v, k_cyc_px, apix, dose_per_frame, voltage, n_theta=72, use_dw=True):
    """Ring SSNR gain of weights a_f H_f over the current a_f, with H_f = sinc(k . v_f).

    v: (..., F, 2) motion vectors (px); leading dims are pooled (signal and noise power summed).
    """
    v = np.asarray(v, dtype=np.float64).reshape(-1, v.shape[-2], 2)
    F = v.shape[1]
    k_a = k_cyc_px / apix
    a = gg_weight(k_a, dose_per_frame * np.arange(1, F + 1), voltage) if use_dw else np.ones(F)
    th = (np.arange(n_theta) + 0.5) * np.pi / n_theta
    kv = k_cyc_px * (np.cos(th)[None, None, :] * v[:, :, 0, None]
                     + np.sin(th)[None, None, :] * v[:, :, 1, None])      # (L, F, T)
    H = np.sinc(kv)
    aa = a[None, :, None]
    s_cur = (aa * aa * H).sum(axis=1) ** 2                                 # (L, T)
    n_cur = (a * a).sum()
    s_opt = (aa * aa * H * H).sum(axis=1)
    ssnr_cur = s_cur.mean() / n_cur
    ssnr_opt = s_opt.mean()                                                # signal = noise power
    return float(ssnr_opt / ssnr_cur), float(H[:, 0, :].mean())


def velocity_report(star_paths, apix=0.885, dose=1.277, voltage=200.0, nloc=5):
    glob, loc = [], []
    for sp in star_paths:
        st = mf.read_motion_star(sp)
        frames = np.arange(1, st.n_frames + 1)
        g = np.stack([st.global_shift_x, st.global_shift_y], axis=1)
        glob.append(intra_frame_motion(g))
        xs = (np.arange(nloc) + 0.5) * st.nx / nloc
        ys = (np.arange(nloc) + 0.5) * st.ny / nloc
        X, Y = np.meshgrid(xs, ys)
        fld = st.field(frames, X.ravel(), Y.ravel())                       # (F, P, 2)
        loc.append(np.stack([intra_frame_motion(fld[:, p]) for p in range(fld.shape[1])]))
    glob = np.array(glob)                                                  # (M, F, 2)
    loc = np.concatenate(loc)                                              # (M*P, F, 2)
    sp_g = np.linalg.norm(glob, axis=-1)
    sp_l = np.linalg.norm(loc, axis=-1)
    out = dict(n_movies=len(star_paths), apix=apix, dose_per_frame=dose, voltage=voltage,
               definition="v_1 = d_2 - d_1; v_f = (d_{f+1} - d_{f-1})/2; d = MotionCorr field "
                          "(global, or global + local at a 5x5 grid of positions)")
    for lab, s in (("global", sp_g), ("local", sp_l)):
        out[f"speed_{lab}_px_per_frame"] = {
            f"frame{f + 1}": dict(median=float(np.median(s[:, f])), p10=float(np.percentile(s[:, f], 10)),
                                  p90=float(np.percentile(s[:, f], 90)), max=float(s[:, f].max()),
                                  mean=float(s[:, f].mean()))
            for f in range(3)}
        out[f"speed_{lab}_median_frames4_24_px"] = float(np.median(s[:, 3:]))
    gains = {}
    for res in (8.0, 4.0, 3.0, 2.5, 2.0):
        k = apix / res
        g_dw, h1 = blur_gain(glob, k, apix, dose, voltage)
        l_dw, _ = blur_gain(loc, k, apix, dose, voltage)
        g_nodw, _ = blur_gain(glob, k, apix, dose, voltage, use_dw=False)
        per_movie = [blur_gain(glob[m:m + 1], k, apix, dose, voltage)[0] for m in range(len(glob))]
        gains[str(res)] = dict(global_dw=g_dw, local_dw=l_dw, global_no_dw=g_nodw,
                               frame1_mean_H_global=h1,
                               per_movie_global_dw=dict(median=float(np.median(per_movie)),
                                                        max=float(np.max(per_movie)),
                                                        min=float(np.min(per_movie))))
    out["predicted_ssnr_gain"] = gains
    out["note"] = ("calculated, not measured: assumes uniform velocity within a frame, the "
                   "Grant-Grigorieff curve as the true damage, and white noise equal per frame")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("km")
    k.add_argument("--km-dir", type=Path, required=True)
    k.add_argument("--case", required=True)
    k.add_argument("--stars", type=Path, nargs="+", required=True)
    k.add_argument("--gen-dir", type=Path, required=True)
    k.add_argument("--json", type=Path, required=True)
    c = sub.add_parser("census")
    c.add_argument("--expectation", type=Path, required=True)
    c.add_argument("--receipts", type=Path, nargs="+", required=True)
    c.add_argument("--stars", type=Path, nargs="+", required=True)
    c.add_argument("--gen-dir", type=Path, required=True)
    c.add_argument("--json", type=Path, required=True)
    v = sub.add_parser("velocity")
    v.add_argument("--stars", type=Path, nargs="+", required=True)
    v.add_argument("--json", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.cmd == "km":
        out = km_case(args.km_dir, args.case, args.stars, args.gen_dir)
    elif args.cmd == "census":
        out = census_case(args.expectation, args.receipts, args.stars, args.gen_dir)
    else:
        out = velocity_report(args.stars)
    args.json.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({kk: vv for kk, vv in out.items()
                      if not isinstance(vv, list) or len(vv) < 8}, indent=1)[:3000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
