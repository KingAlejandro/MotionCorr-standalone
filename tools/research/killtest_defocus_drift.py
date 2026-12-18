#!/usr/bin/env python3
"""Kill test #6: does defocus change measurably during the exposure?

Aligned frame-group sums (``render_aligned.py`` with the full-dose rc2 motion field, no dose
weighting, groups 1-5, 6-10, 11-15, 16-20, 21-24) are written as MRC and fitted with CTFFIND
4.1.14. Per movie, dz_g = mean defocus (DF1 + DF2) / 2 of group g, and the drift is
dz_g - dz_1. Drift is pooled over movies (mean, standard error across movies, t statistic)
and a per-movie linear slope versus group-centre exposure is also reported.

Pre-declared verdict (kill threshold |dz| < 100 A at 2 sigma):
  KILL          if |mean(dz_5 - dz_1)| + 2 SE < 100 A (drift confidently below 100 A);
  PASS          if |mean(dz_5 - dz_1)| - 2 SE > 100 A;
  INCONCLUSIVE  otherwise.
Groups whose CTFFIND fit resolution is worse than ``--max-fit-res`` are reported and the
verdict is given with and without them.
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

CTFFIND_DEFAULT = "/home/alex/relion-container-tests/bin/relion-container-bin-r2/ctffind"


def write_mrc2d(path: Path, img: np.ndarray, apix: float) -> None:
    img = np.ascontiguousarray(img, dtype=np.float32)
    ny, nx = img.shape
    h = bytearray(1024)
    struct.pack_into("<4i", h, 0, nx, ny, 1, 2)
    struct.pack_into("<3i", h, 28, nx, ny, 1)
    struct.pack_into("<3f", h, 40, nx * apix, ny * apix, apix)
    struct.pack_into("<3f", h, 52, 90, 90, 90)
    struct.pack_into("<3i", h, 64, 1, 2, 3)
    struct.pack_into("<3f", h, 76, float(img.min()), float(img.max()), float(img.mean()))
    h[208:212] = b"MAP "
    h[212:216] = bytes((68, 65, 0, 0))
    struct.pack_into("<f", h, 216, float(img.std()))
    with open(path, "wb") as fh:
        fh.write(h)
        fh.write(img.tobytes())


def run_ctffind(mrc: Path, out_diag: Path, ctffind: str, apix=0.885, kv=200.0, cs=1.4, ac=0.1,
                box=512, res_lo=30.0, res_hi=5.0, df_lo=5000.0, df_hi=50000.0, step=100.0):
    answers = [str(mrc), str(out_diag), f"{apix}", f"{kv}", f"{cs}", f"{ac}", f"{box}",
               f"{res_lo}", f"{res_hi}", f"{df_lo}", f"{df_hi}", f"{step}",
               "no", "no", "no", "no", "no"]
    env = os.environ.copy()
    proc = subprocess.run([ctffind], input="\n".join(answers) + "\n", text=True,
                          capture_output=True, env=env)
    txt = out_diag.with_suffix(".txt")
    if proc.returncode != 0 or not txt.exists():
        raise RuntimeError(f"ctffind failed on {mrc}: rc={proc.returncode}\n{proc.stdout[-2000:]}"
                           f"\n{proc.stderr[-2000:]}")
    row = [ln for ln in txt.read_text().splitlines() if ln.strip() and not ln.startswith("#")][-1]
    v = [float(x) for x in row.split()]
    # columns: micrograph, DF1, DF2, angle, phase shift, CC, fit resolution (A)
    return dict(df1=v[1], df2=v[2], angle=v[3], cc=v[5], fit_res=v[6],
                df_mean=0.5 * (v[1] + v[2]))


def fit_movies(npz_dir: Path, workdir: Path, ctffind: str, apix: float, jobs: int):
    from concurrent.futures import ThreadPoolExecutor
    workdir.mkdir(parents=True, exist_ok=True)
    tasks = []
    for npz in sorted(npz_dir.glob("*.npz")):
        d = np.load(npz)
        groups, ranges = d["groups"], d["ranges"]
        stem = npz.stem
        for gi, img in enumerate(groups):
            p = workdir / f"{stem}_g{gi + 1}.mrc"
            if not p.exists():
                write_mrc2d(p, img, apix)
            tasks.append((stem, gi + 1, tuple(int(x) for x in ranges[gi]), p))
        p = workdir / f"{stem}_all.mrc"
        if not p.exists():
            write_mrc2d(p, groups.sum(axis=0), apix)
        tasks.append((stem, 0, (int(ranges[0][0]), int(ranges[-1][1])), p))

    def one(t):
        stem, g, rng, p = t
        diag = p.with_name(p.stem + "_ctf.mrc")
        txt = diag.with_suffix(".txt")
        if txt.exists():
            row = [ln for ln in txt.read_text().splitlines() if ln.strip() and not ln.startswith("#")][-1]
            v = [float(x) for x in row.split()]
            r = dict(df1=v[1], df2=v[2], angle=v[3], cc=v[5], fit_res=v[6], df_mean=0.5 * (v[1] + v[2]))
        else:
            r = run_ctffind(p, diag, ctffind, apix=apix)
        r.update(movie=stem, group=g, frames=list(rng))
        return r
    with ThreadPoolExecutor(jobs) as ex:
        return list(ex.map(one, tasks))


def analyse(rows, max_fit_res: float, dose_per_frame: float):
    movies = sorted({r["movie"] for r in rows})
    G = max(r["group"] for r in rows)
    df = np.full((len(movies), G), np.nan)
    res = np.full((len(movies), G), np.nan)
    centre = np.zeros(G)
    full = {}
    for r in rows:
        i = movies.index(r["movie"])
        if r["group"] == 0:
            full[r["movie"]] = r
            continue
        df[i, r["group"] - 1] = r["df_mean"]
        res[i, r["group"] - 1] = r["fit_res"]
        centre[r["group"] - 1] = dose_per_frame * (0.5 * (r["frames"][0] + r["frames"][1]) - 0.5)

    def pooled(mask):
        d = df[mask] - df[mask][:, :1]
        n = d.shape[0]
        mean = d.mean(axis=0)
        se = d.std(axis=0, ddof=1) / np.sqrt(n)
        slopes = np.array([np.polyfit(centre, row, 1)[0] for row in df[mask]])
        end, end_se = float(mean[-1]), float(se[-1])
        lo, hi = abs(end) - 2 * end_se, abs(end) + 2 * end_se
        verdict = "KILL" if hi < 100 else ("PASS" if lo > 100 else "INCONCLUSIVE")
        return dict(n_movies=int(n), mean_drift_A=mean.tolist(), se_A=se.tolist(),
                    t=[float(m / s) if s > 0 else None for m, s in zip(mean, se)],
                    end_minus_start_A=end, end_minus_start_se_A=end_se,
                    abs_drift_2sigma_interval_A=[float(lo), float(hi)],
                    slope_A_per_e_A2=dict(mean=float(slopes.mean()),
                                          se=float(slopes.std(ddof=1) / np.sqrt(n))),
                    per_group_scatter_sd_A=d.std(axis=0, ddof=1).tolist(),
                    verdict=verdict)
    allm = np.isfinite(df).all(axis=1)
    good = allm & (res <= max_fit_res).all(axis=1)
    return dict(movies=movies, group_centre_exposure_e_A2=centre.tolist(),
                defocus_A=df.tolist(), fit_res_A=res.tolist(),
                full_sum={m: dict(df_mean=full[m]["df_mean"], fit_res=full[m]["fit_res"],
                                  astig=abs(full[m]["df1"] - full[m]["df2"])) for m in full},
                all_movies=pooled(allm),
                fit_res_filtered=dict(max_fit_res_A=max_fit_res, **pooled(good)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--groups-dir", type=Path, required=True, help="render_aligned .npz outputs")
    ap.add_argument("--workdir", type=Path, required=True)
    ap.add_argument("--ctffind", default=CTFFIND_DEFAULT)
    ap.add_argument("--apix", type=float, default=0.885)
    ap.add_argument("--dose-per-frame", type=float, default=1.277)
    ap.add_argument("--max-fit-res", type=float, default=8.0)
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--json", type=Path, required=True)
    args = ap.parse_args(argv)
    rows = fit_movies(args.groups_dir, args.workdir, args.ctffind, args.apix, args.jobs)
    out = dict(schema="killtest-defocus/1", ctffind=dict(version="4.1.14", box=512, res=[30, 5],
               defocus_search=[5000, 50000, 100], kv=200, cs=1.4, ac=0.1),
               rows=rows, analysis=analyse(rows, args.max_fit_res, args.dose_per_frame))
    args.json.write_text(json.dumps(out, indent=1) + "\n")
    a = out["analysis"]
    print(json.dumps({k: a[k] for k in ("all_movies", "fit_res_filtered")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
