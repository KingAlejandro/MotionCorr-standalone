#!/usr/bin/env python3
"""Collect the Track B result files into one compact results.json (numbers quoted in REPORT.md).

Usage: summarize_trackB.py --results <dir with result JSONs> --provenance <json> --out results.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np


def audit_summary(files):
    recs = [json.loads(Path(f).read_text())[0] for f in sorted(files)]

    def col(fn):
        return np.array([fn(r) for r in recs], dtype=float)

    def ms(a):
        return dict(mean=float(a.mean()), sd=float(a.std(ddof=1)), min=float(a.min()), max=float(a.max()))
    k = np.array(recs[0]["nps"]["k_cycles_per_px"])
    curves = {key: col(lambda r, key=key: r["nps"][key]) for key in
              ("raw_nps_over_mean", "ab_cross_over_mean", "ab_cross_predicted",
               "noise_only_half_frc", "a_minus_b_nps_over_mean")}
    apix = 0.885
    pick = {}
    for res in (20.0, 13.0, 10.0, 6.0, 4.0, 3.0, 2.5, 2.0, 1.8):
        i = int(np.argmin(np.abs(k / apix - 1 / res)))
        pick[str(res)] = {key: dict(mean=float(v[:, i].mean()), sd=float(v[:, i].std(ddof=1)))
                          for key, v in curves.items()}
        pick[str(res)]["k_cyc_px"] = float(k[i])
    imin = int(np.argmin(curves["raw_nps_over_mean"].mean(0)))
    pred = curves["ab_cross_predicted"].mean(0)
    meas = curves["ab_cross_over_mean"].mean(0)
    hist_obs = col(lambda r: r["histogram"]["observed"]).mean(0)
    hist_poi = col(lambda r: r["histogram"]["poisson"]).mean(0)
    g = [r["gain_normalised_a_minus_b"] for r in recs]
    return dict(
        n_movies=len(recs),
        mean_count_per_pixel_frame=ms(col(lambda r: r["mean_count_per_pixel_frame"])),
        temporal_fano=ms(col(lambda r: r["temporal_fano"])),
        aggregate_fano=ms(col(lambda r: r["aggregate_fano"])),
        neighbour_corr_x=ms(col(lambda r: r["neighbour_corr"]["x"])),
        neighbour_corr_y=ms(col(lambda r: r["neighbour_corr"]["y"])),
        a_minus_b_var_over_mean=ms(col(lambda r: r["a_minus_b"]["var_over_mean_c"])),
        a_minus_b_mean=ms(col(lambda r: r["a_minus_b"]["mean"])),
        gain_norm_a_minus_b_fano=ms(np.array([x["fano_vs_mean_gc"] for x in g])),
        gain_norm_a_minus_b_var_over_E_g2c=ms(np.array([x["var_over_expected_E_g2c"] for x in g])),
        histogram=dict(k=list(range(len(hist_obs))), observed=hist_obs.tolist(), poisson=hist_poi.tolist()),
        raw_nps_min=dict(value=float(curves["raw_nps_over_mean"].mean(0)[imin]),
                         k_cyc_px=float(k[imin]), resolution_A=float(apix / k[imin])),
        cross_measured_vs_predicted=dict(
            rms_difference=float(np.sqrt(np.mean((meas - pred) ** 2))),
            corr=float(np.corrcoef(meas[1:], pred[1:])[0, 1])),
        at_resolution=pick,
        k_cyc_px=k.tolist(),
        mean_curves={key: v.mean(0).tolist() for key, v in curves.items()},
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--provenance", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    R = a.results

    def load(name):
        p = R / name
        return json.loads(p.read_text()) if p.exists() else None
    out = dict(schema="trackB-kill-tests/1", provenance=json.loads(a.provenance.read_text()))
    out["poisson_audit"] = audit_summary(sorted((R / "audit").glob("*.json")))
    tr = load("transfer.json")
    if tr:
        out["per_group_transfer"] = dict(group_frames=tr["group_frames"], n_movies=len(tr["movies"]),
                                         bands=tr["bands"])
    k4 = load("killtest4_lowrank.json")
    if k4:
        out["killtest4_lowrank"] = dict(n_movies=k4["n_movies"], summary=k4["summary"])
    k6 = load("killtest6_defocus.json")
    if k6:
        an = k6["analysis"]
        out["killtest6_defocus"] = dict(ctffind=k6["ctffind"], group_centre_exposure_e_A2=an["group_centre_exposure_e_A2"],
                                        all_movies=an["all_movies"], fit_res_filtered=an["fit_res_filtered"],
                                        defocus_A=an["defocus_A"], fit_res_A=an["fit_res_A"],
                                        movies=an["movies"], full_sum=an["full_sum"])
    k9 = load("killtest9_warp.json")
    if k9:
        out["killtest9_warp"] = {k: v for k, v in k9.items() if k not in ("pooled_frc", "k_cyc_px")}
    crb = {}
    for p in sorted(R.glob("crb_*.json")):
        d = json.loads(p.read_text())
        crb[p.stem] = {k: v for k, v in d.items() if k not in ("stars",)}
    out["crb_audit"] = crb
    v = load("velocity_blur_gain.json")
    if v:
        out["velocity_blur_gain"] = v
    a.out.write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
