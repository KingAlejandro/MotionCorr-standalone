#!/usr/bin/env python3
"""Kill test #4: is the real local motion field low-rank, relaxation-shaped, and better
predicted by a rank-k exponential relaxation than by MotionCorr's cubic polynomial?

Input: MotionCorr motion STARs for the full movies and for two independent binomial halves
(A, B) of the same movies. The ``data_local_shift`` table gives P patches x F frames x 2
observed residual shifts (after global alignment). The deformation D is that table with the
patch mean removed per frame and axis (a pure translation belongs to the global trajectory).
MotionCorr records patch shifts at z = f - 0.5 (group centre, default --group_frames 1) and
fits the polynomial at those z; the same z is used here.

Measurements per movie
  * SVD of the full-dose deformation matrix X (P x 2F, columns x_1..x_F, y_1..y_F):
    raw energy fractions of rank 1..3, and the noise share estimated from the halves,
    noise_full = ||D_A - D_B||^2 / 4 (half-dose noise variance taken as twice the full-dose
    variance).
  * Noise-unbiased signal spectrum: eigenvalues of the symmetrised half cross-covariance
    C = (X_A^T X_B + X_B^T X_A) / 2, whose expectation contains no noise. Rank-k signal
    fraction = sum_{i<=k} lambda_i / trace(C). A cross-validated version takes the modes from
    half A's own SVD and measures the energy they capture in C.
  * Temporal shape of the dominant mode (from C): monotone index |q_T - q_0| / sum |dq| of its
    projection on the end-to-end direction (1 = monotone), the number of velocity sign
    reversals, and the fraction of the end-to-end excursion reached by frame 5.
  * Out-of-sample prediction: each model is fitted to one half and scored against the other
    (both directions, averaged). Models: MotionCorr's own fitted polynomial (from the STAR),
    a refit of the same cubic model, rank-k relaxation sum_j a_j(p) (1 - exp(-z / tau_j))
    with free per-patch maps or quadratic spatial maps, and a nonparametric rank-k SVD.

Pre-declared verdict (written before the data were seen)
  PASS if some relaxation model of rank <= 2 has lower held-out MSE than the cubic polynomial
  with the paired mean difference across movies below zero by more than 2 standard errors,
  and rank <= 2 carries >= 90% of the noise-unbiased signal energy. KILL otherwise.

Amendment after the first run (operationalisation only, the rule is unchanged): the summed top
eigenvalues of the cross-covariance exceed its trace (rank-2 "fraction" 1.09) because noise
gives it negative eigenvalues, so the rank criterion uses the cross-validated fraction
(median over movies). The first run also showed that the half-difference noise is dominated
by a per-patch constant offset (frame-1 anchoring), so cubic and relaxation fits with a
per-patch offset nuisance are reported as well; they do not enter the verdict.
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motion_field as mf  # noqa: E402

TAU_GRID = np.r_[np.geomspace(0.3, 300.0, 36), np.inf]
TAU_GRID_RANK3 = np.r_[np.geomspace(0.3, 300.0, 15), np.inf]      # 560 combinations


# ------------------------------------------------------------------------------ data -------

def patch_table(star: mf.MotionStar):
    """Return (coords (P,2), M (P,F,2)) from data_local_shift; patches missing frames dropped."""
    rows = star.local_shifts
    if not rows:
        raise ValueError(f"{star.path}: no data_local_shift table")
    f = np.array([r["rlnMicrographFrameNumber"] for r in rows]).astype(int)
    x = np.array([r["rlnCoordinateX"] for r in rows])
    y = np.array([r["rlnCoordinateY"] for r in rows])
    sx = np.array([r["rlnMicrographShiftX"] for r in rows])
    sy = np.array([r["rlnMicrographShiftY"] for r in rows])
    keys = sorted(set(zip(x.tolist(), y.tolist())))
    F = star.n_frames
    M = np.full((len(keys), F, 2), np.nan)
    lut = {k: i for i, k in enumerate(keys)}
    for fi, xi, yi, a, b in zip(f, x, y, sx, sy):
        M[lut[(xi, yi)], fi - 1] = (a, b)
    return np.array(keys), M


def common_patches(tables):
    sets = [set(map(tuple, c.tolist())) for c, M in tables]
    keep = sorted(set.intersection(*sets))
    out = []
    for c, M in tables:
        lut = {tuple(k): i for i, k in enumerate(c.tolist())}
        idx = [lut[k] for k in keep]
        out.append(M[idx])
    good = np.all([np.isfinite(M).all(axis=(1, 2)) for M in out], axis=0)
    return np.array(keep)[good], [M[good] for M in out]


def deform(M: np.ndarray) -> np.ndarray:
    return M - M.mean(axis=0, keepdims=True)


def to_matrix(D: np.ndarray) -> np.ndarray:
    """(P, F, 2) -> (P, 2F) with columns x_1..x_F, y_1..y_F."""
    return np.concatenate([D[:, :, 0], D[:, :, 1]], axis=1)


# ---------------------------------------------------------------------------- models -------

def spatial_basis(coords, nx, ny, centred=True):
    u = coords[:, 0] / nx - 0.5
    v = coords[:, 1] / ny - 0.5
    S = np.stack([u, u * u, v, v * v, u * v], axis=1)
    return S - S.mean(axis=0) if centred else S


def phi(z, tau):
    if np.isinf(tau):
        return z / z.max()
    out = -np.expm1(-z / tau)
    return out / out.max()


def demean_time(A, P, F):
    """Remove the per-patch temporal mean from rows ordered (p, f) (Frisch-Waugh projection
    that is equivalent to fitting a free constant per patch)."""
    A3 = A.reshape(P, F, -1)
    return (A3 - A3.mean(axis=1, keepdims=True)).reshape(P * F, -1)


def lstsq_predict(X, y, offset=False, P=None, F=None):
    """Least squares; with offset=True per-patch constants are fitted (by projection) but not
    included in the prediction."""
    if not offset:
        c, *_ = np.linalg.lstsq(X, y, rcond=None)
        return X @ c
    c, *_ = np.linalg.lstsq(demean_time(X, P, F), demean_time(y[:, None], P, F)[:, 0], rcond=None)
    return X @ c


def fit_poly(D, coords, nx, ny, z, offset=False):
    """Cubic model without the spatially constant terms (they are removed by centring)."""
    S = spatial_basis(coords, nx, ny)                     # (P, 5)
    T = np.stack([z, z * z, z ** 3], axis=1)               # (F, 3)
    X = np.einsum("ps,ft->pfst", S, T).reshape(len(S) * len(z), -1)
    pred = np.empty_like(D)
    P, F = D.shape[:2]
    for a in range(2):
        pred[:, :, a] = lstsq_predict(X, D[:, :, a].ravel(), offset, P, F).reshape(P, F)
    return pred


def mc_poly(star: mf.MotionStar, coords, z):
    """MotionCorr's own fitted polynomial, evaluated at the patch centres at z, centred."""
    if star.coeff_x is None:
        return None
    frames = z + star.first_frame                          # local_field uses z = frame - start
    L = star.local_field(frames, coords[:, 0], coords[:, 1])  # (F, P, 2)
    L = np.transpose(L, (1, 0, 2))
    return L - L.mean(axis=0, keepdims=True)


def fit_relax(D, z, k, coords=None, nx=None, ny=None, spatial="free", offset=False):
    """Best rank-k relaxation over the tau grid (least squares). Returns (pred, taus, sse)."""
    P, F, _ = D.shape
    Y = to_matrix(D)                                       # (P, 2F)
    basis = {t: phi(z, t) for t in np.r_[TAU_GRID, TAU_GRID_RANK3]}
    best = (None, None, np.inf)
    S = spatial_basis(coords, nx, ny) if spatial == "quad" else None
    grid = TAU_GRID if k < 3 else TAU_GRID_RANK3
    for taus in itertools.combinations(grid, k):
        Phi = np.stack([basis[t] for t in taus], axis=1)   # (F, k)
        if np.linalg.matrix_rank(Phi) < k:
            continue
        if spatial == "free":
            # per patch, per axis: D[p,:,a] ~ Phi a_pa
            G = np.linalg.pinv(Phi)                        # (k, F)
            A = np.einsum("kf,pfa->pka", G, D)
            pred = np.einsum("fk,pka->pfa", Phi, A)
        else:
            X = np.einsum("ps,fk->pfsk", S, Phi).reshape(P * F, -1)
            pred = np.empty_like(D)
            Xf = demean_time(X, P, F) if offset else X
            pinv = np.linalg.pinv(Xf)
            sse = 0.0
            for a in range(2):
                y = D[:, :, a].ravel()
                yf = demean_time(y[:, None], P, F)[:, 0] if offset else y
                c = pinv @ yf
                pred[:, :, a] = (X @ c).reshape(P, F)
                # tau is chosen by the fit that includes the offsets
                sse += float(((Xf @ c - yf) ** 2).sum())
        if spatial == "free":
            sse = float(((pred - D) ** 2).sum())
        if sse < best[2]:
            best = (pred, taus, sse)
    return best


def fit_svd(D, k):
    X = to_matrix(D)
    U, s, Vt = np.linalg.svd(X, full_matrices=False)
    Xk = (U[:, :k] * s[:k]) @ Vt[:k]
    F = D.shape[1]
    return np.stack([Xk[:, :F], Xk[:, F:]], axis=2)


# --------------------------------------------------------------------------- analysis ------

def temporal_shape(v: np.ndarray, F: int):
    """Shape metrics of a temporal mode v (2F,)."""
    c = np.stack([v[:F], v[F:]], axis=1)                    # (F, 2)
    end = c[-1] - c[0]
    if np.linalg.norm(end) == 0:
        return dict(monotone_index=0.0, reversals=F, frac_by_frame5=0.0)
    q = c @ (end / np.linalg.norm(end))
    dq = np.diff(q)
    mono = float(abs(q[-1] - q[0]) / np.abs(dq).sum())
    rev = int(np.sum(np.sign(dq[1:]) * np.sign(dq[:-1]) < 0))
    return dict(monotone_index=mono, reversals=rev,
                frac_by_frame5=float((q[4] - q[0]) / (q[-1] - q[0])),
                profile=q.tolist())


def analyse_movie(name, full_star, a_star, b_star):
    sf, sa, sb = (mf.read_motion_star(p) for p in (full_star, a_star, b_star))
    coords, (Mf, Ma, Mb) = common_patches([patch_table(s) for s in (sf, sa, sb)])
    nx, ny, F = sf.nx, sf.ny, sf.n_frames
    z = np.arange(F) + 0.5
    Df, Da, Db = deform(Mf), deform(Ma), deform(Mb)
    Xf, Xa, Xb = to_matrix(Df), to_matrix(Da), to_matrix(Db)
    P = len(coords)
    n_entries = (P - 1) * 2 * F

    s = np.linalg.svd(Xf, compute_uv=False)
    e_full = float((s ** 2).sum())
    noise_half_entry = float(((Xa - Xb) ** 2).sum()) / 2.0 / n_entries   # per-entry var, half dose
    noise_full = noise_half_entry / 2.0 * n_entries

    C = 0.5 * (Xa.T @ Xb + Xb.T @ Xa)
    lam, V = np.linalg.eigh(C)
    order = np.argsort(lam)[::-1]
    lam, V = lam[order], V[:, order]
    tr = float(np.trace(C))
    # Cross-validated: modes from each half's own SVD, energy measured in C.
    cv = []
    for Xsrc in (Xa, Xb):
        _, _, Vt = np.linalg.svd(Xsrc, full_matrices=False)
        cv.append([float(np.trace(Vt[:k] @ C @ Vt[:k].T)) / tr for k in (1, 2, 3)])
    cv = np.mean(cv, axis=0)

    shape = temporal_shape(V[:, 0], F)

    # Noise structure of the half difference: per-patch constant offsets show up as a
    # temporally flat, strongly correlated component.
    Nd = Xa - Xb
    Cn = Nd.T @ Nd / P
    wn = np.sort(np.linalg.eigvalsh(Cn))[::-1]
    sx = np.sqrt(np.diag(Cn)[:F])
    Rx = Cn[:F, :F] / np.outer(sx, sx)
    noise_struct = dict(eig_frac=[float(wn[:k].sum() / wn.sum()) for k in (1, 2, 3)],
                        x_corr_lag=[float(np.mean(np.diag(Rx, l))) for l in (1, 5, 20)])
    # Noise-unbiased per-frame deformation and velocity energy (cross-half products).
    e_def = (Da * Db).sum(axis=(0, 2)) / P
    va, vb = np.diff(Da, axis=1), np.diff(Db, axis=1)
    e_vel = (va * vb).sum(axis=(0, 2)) / P
    lag1 = (va[:, :-1] * vb[:, 1:] + vb[:, :-1] * va[:, 1:]).sum(axis=(0, 2)) / (2 * P)
    _, _, Vt_full = np.linalg.svd(Xf, full_matrices=False)
    shape_full = temporal_shape(Vt_full[0], F)

    # Held-out prediction, both directions.
    models = {}

    def score(pred_fn, label):
        errs = []
        for src, dst, st in ((Da, Db, sa), (Db, Da, sb)):
            pred = pred_fn(src, st)
            if pred is None:
                return
            errs.append(float(((pred - dst) ** 2).sum()) / n_entries)
        models[label] = float(np.mean(errs))

    score(lambda D, st: np.zeros_like(D), "zero")
    score(lambda D, st: mc_poly(st, coords, z), "motioncorr_poly")
    score(lambda D, st: fit_poly(D, coords, nx, ny, z), "cubic_poly_refit")
    score(lambda D, st: fit_poly(D, coords, nx, ny, z, offset=True), "cubic_poly_offset")
    taus = {}
    for k in (1, 2, 3):
        score(lambda D, st, k=k: fit_svd(D, k), f"svd_rank{k}")
        for sp, off in (("free", False), ("quad", False), ("quad", True)):
            lab = f"relax_rank{k}_{sp}" + ("_offset" if off else "")
            def fn(D, st, k=k, sp=sp, off=off, lab=lab):
                pred, t, _ = fit_relax(D, z, k, coords, nx, ny, sp, off)
                taus.setdefault(lab, []).append([float(x) for x in t])
                return pred
            score(fn, lab)

    signal_entry = float(np.trace(C)) / n_entries
    return dict(
        movie=name, patches=P, frames=F, entries=n_entries,
        full_svd=dict(energy=e_full, frac=[float((s[:k] ** 2).sum() / e_full) for k in (1, 2, 3)],
                      noise_share=noise_full / e_full,
                      above_noise_frac_naive=[float(((s[:k] ** 2).sum() - k / min(P - 1, 2 * F)
                                                     * noise_full) / (e_full - noise_full))
                                              for k in (1, 2, 3)],
                      singular_values=s.tolist()),
        noise_half_per_entry_px2=noise_half_entry,
        signal_per_entry_px2=signal_entry,
        cross_cov=dict(eigenvalues=lam.tolist(), trace=tr,
                       frac=[float(lam[:k].sum() / tr) for k in (1, 2, 3)],
                       frac_cv=cv.tolist()),
        dominant_mode_cross=shape, dominant_mode_full=shape_full,
        noise_structure=noise_struct, deformation_energy=e_def.tolist(),
        velocity_energy=e_vel.tolist(), velocity_lag1_cross=lag1.tolist(),
        heldout_mse_px2=models, relax_taus=taus,
    )


def summarise(recs):
    def arr(fn):
        return np.array([fn(r) for r in recs], dtype=float)
    out = {}
    for key in ("frac", "frac_cv"):
        a = arr(lambda r: r["cross_cov"][key])
        out[f"cross_cov_{key}_mean"] = a.mean(axis=0).tolist()
        out[f"cross_cov_{key}_median"] = np.median(a, axis=0).tolist()
    pooled = np.sum([np.array(r["cross_cov"]["eigenvalues"]) for r in recs], axis=0)
    out["pooled_eigen_frac"] = [float(pooled[:k].sum() / pooled.sum()) for k in (1, 2, 3)]
    out["full_svd_frac_mean"] = arr(lambda r: r["full_svd"]["frac"]).mean(axis=0).tolist()
    out["full_noise_share_median"] = float(np.median(arr(lambda r: r["full_svd"]["noise_share"])))
    out["signal_to_noise_half_median"] = float(np.median(
        arr(lambda r: r["signal_per_entry_px2"] / r["noise_half_per_entry_px2"])))
    mono = arr(lambda r: r["dominant_mode_cross"]["monotone_index"])
    out["dominant_mode_monotone_index"] = dict(median=float(np.median(mono)),
                                               min=float(mono.min()),
                                               n_ge_0p9=int((mono >= 0.9).sum()), n=len(mono))
    out["dominant_mode_frac_by_frame5_median"] = float(np.median(
        arr(lambda r: r["dominant_mode_cross"]["frac_by_frame5"])))
    ed = arr(lambda r: r["deformation_energy"])
    ev = arr(lambda r: r["velocity_energy"])
    l1 = arr(lambda r: r["velocity_lag1_cross"])
    n = len(recs)
    out["deformation_energy_px2"] = dict(mean=ed.mean(0).tolist(), se=(ed.std(0, ddof=1) / np.sqrt(n)).tolist())
    out["velocity_energy_px2"] = dict(mean=ev.mean(0).tolist(), se=(ev.std(0, ddof=1) / np.sqrt(n)).tolist())
    evm = ev.mean(0)
    out["velocity_persistence"] = dict(
        lag1_corr_pooled=float(l1.mean(0).sum() / np.sqrt((evm[:-1] * evm[1:]).clip(0)).sum()),
        note="cross-half lag-1 velocity covariance / velocity energy; +1 persistent "
             "(monotone), < 0 reversing (oscillatory)")
    out["velocity_energy_frames_1_4_share"] = float(evm[:4].sum() / evm.clip(0).sum())
    out["noise_structure_median"] = dict(
        eig_frac=np.median(arr(lambda r: r["noise_structure"]["eig_frac"]), axis=0).tolist(),
        x_corr_lag_1_5_20=np.median(arr(lambda r: r["noise_structure"]["x_corr_lag"]), axis=0).tolist())
    labels = recs[0]["heldout_mse_px2"].keys()
    base = arr(lambda r: r["heldout_mse_px2"]["cubic_poly_refit"])
    noise = arr(lambda r: r["noise_half_per_entry_px2"])
    table = {}
    for lab in labels:
        m = arr(lambda r: r["heldout_mse_px2"][lab])
        d = m - base
        table[lab] = dict(mean_mse=float(m.mean()), mean_excess_over_noise=float((m - noise).mean()),
                          paired_diff_vs_cubic=float(d.mean()),
                          paired_se=float(d.std(ddof=1) / np.sqrt(len(d))),
                          n_better_than_cubic=int((d < 0).sum()), n=len(d))
    out["heldout"] = table
    relax = [lab for lab in labels if lab.startswith("relax_rank") and lab[10] in "12"
             and not lab.endswith("_offset")]
    best = min(relax, key=lambda lab: table[lab]["paired_diff_vs_cubic"])
    t = table[best]
    beats = t["paired_diff_vs_cubic"] < -2 * t["paired_se"]
    low_rank = out["cross_cov_frac_cv_median"][1] >= 0.90
    out["verdict"] = dict(best_relaxation_model=best, beats_cubic_2se=bool(beats),
                          rank2_signal_frac_cv_median=out["cross_cov_frac_cv_median"][1],
                          rank2_ge_90pct=bool(low_rank),
                          verdict="PASS" if (beats and low_rank) else "KILL")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", type=Path, required=True, help="dir of full-dose motion STARs")
    ap.add_argument("--half-a", type=Path, required=True)
    ap.add_argument("--half-b", type=Path, required=True)
    ap.add_argument("--json", type=Path, required=True)
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args(argv)
    from multiprocessing import Pool
    tasks = [(fs.stem, fs, args.half_a / fs.name, args.half_b / fs.name)
             for fs in sorted(args.full.glob("*.star"))
             if (args.half_a / fs.name).exists() and (args.half_b / fs.name).exists()]
    with Pool(args.jobs) as pool:
        recs = pool.starmap(analyse_movie, tasks)
    out = dict(schema="killtest-lowrank/1", n_movies=len(recs), summary=summarise(recs),
               movies=recs)
    args.json.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out["summary"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
