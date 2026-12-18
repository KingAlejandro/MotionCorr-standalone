#!/usr/bin/env python3
"""Wave 2B analysis: CTFFIND, gold-standard FSC / B-factor with delete-one-movie
jackknife (methodology of mc-issue61/scripts/i61_analyse_B.py), fitted
empirical weights and GPU wall time. Writes results.json.

Endpoints per arm, paired against `baseline` (rc2 defaults):
  rho      median over 8-3 A shells (baseline corrected FSC >= 0.143) of
           SSNR_arm / SSNR_baseline, SSNR = 2 FSC / (1 - FSC)   [i61 B1]
  d143     RELION _rlnFinalResolution                            [i61 B2]
  B        _rlnBfactorUsedForSharpening                          [i61 B3]
  FSC@d    corrected FSC interpolated (in 1/d) at 4.0, 3.5, 3.2, 3.0 A
Uncertainty: delete-one-movie jackknife over the 22 held-out movies (00021 and
00046 are excluded as in Issue 61); held22 is the primary set.
"""
import glob, json, math, os, re, sys
import numpy as np

W = "/mnt/clathrin/alex-research-20261218/wave2B/exp"
ARMS = ["baseline", "cubic", "emp", "emp_pool", "cubic_emp", "cubic_emp_pool"]
ALL24 = ["00021", "00022", "00023", "00024", "00025", "00026", "00027", "00028",
         "00029", "00030", "00031", "00035", "00036", "00037", "00039", "00040",
         "00042", "00043", "00044", "00045", "00046", "00047", "00048", "00049"]
DEV = ["00021", "00046"]
HELD = [m for m in ALL24 if m not in DEV]
BAND = (8.0, 3.0)
FSC_FLOOR = 0.143
PROBES = [4.0, 3.5, 3.2, 3.0]
COL = "_rlnFourierShellCorrelationCorrected"
T975_21 = 2.0796  # t_{0.975, 21}


def parse_pp(path):
    lines = open(path).read().splitlines()
    out = {"general": {}, "fsc": {}}
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s == "data_general":
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("data_"):
                f = lines[i].split()
                if len(f) == 2 and f[0].startswith("_rln"):
                    out["general"][f[0]] = f[1]
                i += 1
            continue
        if s == "data_fsc":
            j = i
            while not lines[j].strip().startswith("loop_"):
                j += 1
            k = j + 1
            cols = []
            while lines[k].strip().startswith("_rln"):
                cols.append(lines[k].strip().split()[0])
                k += 1
            rows = []
            while k < len(lines) and lines[k].strip() and not lines[k].strip().startswith("data_"):
                rows.append([float(x) for x in lines[k].split()])
                k += 1
            arr = np.array(rows)
            out["fsc"] = {c: arr[:, n] for n, c in enumerate(cols)}
            i = k
            continue
        i += 1
    return out


def ssnr(f):
    f = np.clip(f, -0.999, 0.999)
    return 2.0 * f / (1.0 - f)


def rho(pa, pb):
    d = pb["fsc"]["_rlnAngstromResolution"]
    fb, fa = pb["fsc"][COL], pa["fsc"][COL]
    q = (d <= BAND[0]) & (d >= BAND[1]) & (fb >= FSC_FLOOR)
    if q.sum() < 20:
        return None
    return float(np.median(ssnr(fa[q]) / ssnr(fb[q])))


def fsc_at(p, d0):
    d = p["fsc"]["_rlnAngstromResolution"]
    f = p["fsc"][COL]
    s = 1.0 / d
    order = np.argsort(s)
    return float(np.interp(1.0 / d0, s[order], f[order]))


def endpoints(p):
    e = {"d143_A": float(p["general"]["_rlnFinalResolution"]),
         "bfactor_A2": float(p["general"]["_rlnBfactorUsedForSharpening"])}
    for d0 in PROBES:
        e[f"fsc_{d0:.1f}A"] = fsc_at(p, d0)
    return e


def jk(full, reps):
    r = np.asarray(reps, float)
    n = len(r)
    se = math.sqrt((n - 1) / n * np.sum((r - r.mean()) ** 2))
    return {"value": full, "jackknife_se": se, "n": n,
            "ci95": [full - T975_21 * se, full + T975_21 * se],
            "z": (full / se if se > 0 else None)}


def load(arm, name):
    p = f"{W}/pp/{arm}/{name}/postprocess.star"
    return parse_pp(p) if os.path.exists(p) else None


def read_loop(path, block):
    lines = open(path).read().splitlines()
    i = lines.index(block)
    while not lines[i].startswith("loop_"):
        i += 1
    i += 1
    cols = []
    while i < len(lines) and lines[i].strip().startswith("_"):
        cols.append(lines[i].split()[0])
        i += 1
    rows = []
    while i < len(lines) and lines[i].strip() and not lines[i].startswith("data_"):
        rows.append(lines[i].split())
        i += 1
    return cols, rows


res = {"arms": ARMS, "held_out_movies": HELD, "band_A": BAND, "fsc_column": COL,
       "probes_A": PROBES, "point": {}, "paired_vs_baseline": {}, "ctffind": {}, "empirical_fits": {},
       "timing": {}}

# --- reconstruction endpoints ------------------------------------------------
pp = {a: {n: load(a, n) for n in ["all24", "held22"] + [f"jk_{m}" for m in HELD]} for a in ARMS}
missing = {a: [n for n, v in pp[a].items() if v is None] for a in ARMS}
res["missing_postprocess"] = {a: m for a, m in missing.items() if m}
for a in ARMS:
    res["point"][a] = {}
    for s in ("all24", "held22"):
        if pp[a][s] is not None:
            res["point"][a][s] = endpoints(pp[a][s])
    if not missing[a]:
        reps = [endpoints(pp[a][f"jk_{m}"]) for m in HELD]
        res["point"][a]["held22_jackknife_se"] = {
            k: jk(res["point"][a]["held22"][k], [r[k] for r in reps])["jackknife_se"] for k in reps[0]}
for a in ARMS:
    if a == "baseline" or missing[a] or missing["baseline"]:
        continue
    e = {}
    for s in ("all24", "held22"):
        pa, pb = res["point"][a][s], res["point"]["baseline"][s]
        e[s] = {k: pa[k] - pb[k] for k in pa}
        e[s]["rho"] = rho(pp[a][s], pp["baseline"][s])
    reps = []
    for m in HELD:
        A, B = endpoints(pp[a][f"jk_{m}"]), endpoints(pp["baseline"][f"jk_{m}"])
        r = {k: A[k] - B[k] for k in A}
        r["rho"] = rho(pp[a][f"jk_{m}"], pp["baseline"][f"jk_{m}"])
        reps.append(r)
    e["held22_jackknife"] = {k: jk(e["held22"][k], [r[k] for r in reps]) for k in reps[0]}
    res["paired_vs_baseline"][a] = e

# --- CTFFIND -----------------------------------------------------------------
ctf = {}
for a in ARMS:
    p = f"{W}/proj/{a}/CtfFind61/micrographs_ctf.star"
    if not os.path.exists(p):
        continue
    cols, rows = read_loop(p, "data_micrographs")
    im, ir, ifom = cols.index("_rlnMicrographName"), cols.index("_rlnCtfMaxResolution"), cols.index("_rlnCtfFigureOfMerit")
    ctf[a] = {re.search(r"_(\d{5})_", r[im]).group(1): (float(r[ir]), float(r[ifom])) for r in rows}
for a in ctf:
    mids = sorted(ctf[a])
    mr = np.array([ctf[a][m][0] for m in mids])
    fo = np.array([ctf[a][m][1] for m in mids])
    entry = {"n": len(mids), "maxres_mean_A": float(mr.mean()), "maxres_median_A": float(np.median(mr)),
             "fom_mean": float(fo.mean()), "fom_median": float(np.median(fo))}
    if a != "baseline" and "baseline" in ctf:
        dm = np.array([ctf[a][m][0] - ctf["baseline"][m][0] for m in mids])
        df = np.array([ctf[a][m][1] - ctf["baseline"][m][1] for m in mids])
        n = len(mids)
        entry["paired_delta_maxres_A"] = {"mean": float(dm.mean()), "median": float(np.median(dm)),
                                          "se": float(dm.std(ddof=1) / math.sqrt(n)), "n_better": int((dm < 0).sum())}
        entry["paired_delta_fom"] = {"mean": float(df.mean()), "median": float(np.median(df)),
                                     "se": float(df.std(ddof=1) / math.sqrt(n)), "n_better": int((df > 0).sum())}
    res["ctffind"][a] = entry

# --- fitted empirical weights -------------------------------------------------
def frames_table(path):
    cols, rows = read_loop(path, "data_frames")
    return cols, np.array([[float(x) for x in r] for r in rows])

per_movie = sorted(glob.glob(f"{W}/runs/emp/MotionCorr/Movies/*_empdw.star"))
if per_movie:
    tabs = [frames_table(p)[1] for p in per_movie]
    cols = frames_table(per_movie[0])[0]
    T = np.stack(tabs)  # movie, frame, column
    c = {n: cols.index(n) for n in cols}
    res["empirical_fits"]["per_movie"] = {
        "n_movies": len(per_movie),
        "delta_B_mean_A2": T[:, :, c["_mcEmpDwDeltaB"]].mean(0).round(2).tolist(),
        "delta_B_sd_across_movies_A2": T[:, :, c["_mcEmpDwDeltaB"]].std(0, ddof=1).round(2).tolist(),
        "log_scale_mean": T[:, :, c["_mcEmpDwLogScale"]].mean(0).round(4).tolist(),
        "weight4A_mean": T[:, :, c["_mcEmpDwWeight4A"]].mean(0).round(4).tolist(),
        "weightGG4A": T[0, :, c["_mcEmpDwWeightGG4A"]].round(4).tolist(),
        "weight3A_mean": T[:, :, c["_mcEmpDwWeight3A"]].mean(0).round(4).tolist(),
        "weightGG3A": T[0, :, c["_mcEmpDwWeightGG3A"]].round(4).tolist(),
    }
    chi = []
    for p in per_movie:
        g = {l.split()[0]: l.split()[1] for l in open(p) if l.startswith("_mcEmpDw") and len(l.split()) == 2}
        chi.append((float(g["_mcEmpDwChi2GG"]), float(g["_mcEmpDwChi2Fit"]), int(g["_mcEmpDwDof"]),
                    float(g["_mcEmpDwTauDeltaB"])))
    chi = np.array(chi)
    res["empirical_fits"]["per_movie"].update({
        "chi2_per_dof_gg_median": float(np.median(chi[:, 0] / chi[:, 2])),
        "chi2_per_dof_fit_median": float(np.median(chi[:, 1] / chi[:, 2])),
        "tau_dB_median_A2": float(np.median(chi[:, 3]))})
pooled = sorted(glob.glob(f"{W}/runs/emp_pool/MotionCorr/Movies/*_empdw.star"))
if pooled:
    cols, P = frames_table(pooled[0])
    c = {n: cols.index(n) for n in cols}
    g = {l.split()[0]: l.split()[1] for l in open(pooled[0]) if l.startswith("_mcEmpDw") and len(l.split()) == 2}
    res["empirical_fits"]["pooled"] = {
        "fit_movies": int(g["_mcEmpDwFitMovies"]), "tau_dB_A2": float(g["_mcEmpDwTauDeltaB"]),
        "tau_log_scale": float(g["_mcEmpDwTauLogScale"]),
        "delta_B_A2": P[:, c["_mcEmpDwDeltaB"]].round(2).tolist(),
        "delta_B_se_A2": P[:, c["_mcEmpDwDeltaBSE"]].round(2).tolist(),
        "log_scale": P[:, c["_mcEmpDwLogScale"]].round(4).tolist(),
        "weight4A": P[:, c["_mcEmpDwWeight4A"]].round(4).tolist(),
        "weight3A": P[:, c["_mcEmpDwWeight3A"]].round(4).tolist()}

# --- GPU wall time -------------------------------------------------------------
def walls(run):
    out = {}
    for p in glob.glob(f"{W}/runs/{run}/MotionCorr/Movies/*_frameImage.log"):
        m = re.search(r"_(\d{5})_", p).group(1)
        t = re.findall(r"Full movie wall time: ([0-9.]+) s", open(p).read())
        if t:
            out[m] = float(t[-1])
    return out

for prefix in sorted({os.path.basename(p).rsplit("_r", 1)[0] for p in glob.glob(f"{W}/runs/timingF_*_r*")}):
    arm = prefix.replace("timingF_", "")
    reps = sorted(glob.glob(f"{W}/runs/{prefix}_r*"))
    per = [walls(os.path.basename(r)) for r in reps]
    tot = [float(open(f"{r}/RUN_RC.txt").read().split("wall_s=")[1].split()[0]) for r in reps]
    res["timing"][arm] = {"reps": len(reps), "process_wall_s": tot,
                          "per_movie_median_s": float(np.median([v for d in per for v in d.values()]))}
if "baseline" in res["timing"]:
    base = [walls(os.path.basename(r)) for r in sorted(glob.glob(f"{W}/runs/timingF_baseline_r*"))]
    for arm in res["timing"]:
        if arm == "baseline":
            continue
        cur = [walls(os.path.basename(r)) for r in sorted(glob.glob(f"{W}/runs/timingF_{arm}_r*"))]
        d = [cur[i][m] - base[i][m] for i in range(min(len(cur), len(base))) for m in cur[i] if m in base[i]]
        res["timing"][arm]["paired_per_movie_delta_s"] = {"median": float(np.median(d)), "mean": float(np.mean(d)), "n": len(d)}

json.dump(res, open(sys.argv[1] if len(sys.argv) > 1 else "results.json", "w"), indent=1, sort_keys=True)
print(json.dumps({a: res["paired_vs_baseline"].get(a, {}).get("held22_jackknife", {}) for a in ARMS}, indent=1)[:4000])
