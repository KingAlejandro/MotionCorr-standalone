#!/usr/bin/env python3
"""End-to-end synthetic regression for --motion_engine v2 (CPU vs CUDA, batched vs batch=0, bin1 & bin2)."""
import argparse
import glob
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import numpy as np

from test_hotpixel_rng_determinism import write_movie, write_star


def parse_star_shifts(path):
    txt = Path(path).read_text().splitlines()
    def get_tbl(hdr, col):
        i = next(k for k, l in enumerate(txt) if l.strip() == hdr)
        j = i + 1
        while not txt[j].strip().startswith("loop_"):
            j += 1
        k = j + 1
        cols = []
        while txt[k].strip().startswith("_rln"):
            cols.append(txt[k].strip().split()[0])
            k += 1
        idx = cols.index(col)
        vals = []
        while k < len(txt) and txt[k].strip() and not txt[k].strip().startswith("data_"):
            vals.append(float(txt[k].split()[idx]))
            k += 1
        return np.array(vals)
    gx = get_tbl("data_global_shift", "_rlnMicrographShiftX")
    gy = get_tbl("data_global_shift", "_rlnMicrographShiftY")
    if any(l.strip() == "data_local_motion_model" for l in txt):
        c = get_tbl("data_local_motion_model", "_rlnMotionModelCoeff")
        return gx, gy, c[:18], c[18:]
    return gx, gy, np.zeros(18), np.zeros(18)


def max_lattice_diff(s1, s2):
    g1x, g1y, c1x, c1y = parse_star_shifts(s1)
    g2x, g2y, c2x, c2y = parse_star_shifts(s2)
    assert len(g1x) == len(g2x), (len(g1x), len(g2x))
    mx = 0.0
    for z in range(len(g1x)):
        tb = (z, z * z, z * z * z)
        for u in np.linspace(-0.5, 0.5, 9):
            for v in np.linspace(-0.5, 0.5, 9):
                sb = (1.0, u, u * u, v, v * v, u * v)
                x1 = g1x[z] + sum(c1x[3 * m + k] * sb[m] * tb[k] for m in range(6) for k in range(3))
                y1 = g1y[z] + sum(c1y[3 * m + k] * sb[m] * tb[k] for m in range(6) for k in range(3))
                x2 = g2x[z] + sum(c2x[3 * m + k] * sb[m] * tb[k] for m in range(6) for k in range(3))
                y2 = g2y[z] + sum(c2y[3 * m + k] * sb[m] * tb[k] for m in range(6) for k in range(3))
                mx = max(mx, math.hypot(x1 - x2, y1 - y2))
    return mx


def run_mc(binary, work, star, out, extra, env_extra=None):
    out_dir = work / out
    out_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    cmd = [
        str(binary), "--i", str(star), "--o", str(out_dir), "--use_own",
        "--j", "2", "--seed", "1", "--skip_logfile", "--bfactor", "150",
        "--dose_weighting", "--dose_per_frame", "1.0", *extra,
    ]
    res = subprocess.run(cmd, cwd=work, env=env, text=True, capture_output=True, timeout=180)
    assert res.returncode == 0, f"{out} failed:\n{res.stdout}\n{res.stderr}"
    st = sorted(p for p in glob.glob(str(out_dir / "*.star")) if not os.path.basename(p).startswith("corrected_"))
    assert st, f"no star in {out_dir}"
    return Path(st[0]), Path(st[0].replace(".star", ".mrc"))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--binary", required=True, type=Path)
    ap.add_argument("--gpu", type=int, default=0)
    args = ap.parse_args()
    binary = args.binary.resolve()

    with tempfile.TemporaryDirectory(prefix="mc-v2-e2e-") as td:
        work = Path(td)
        # 512x512? Use write_movie helper (128x128 or similar — even when binned by 2!)
        movie = work / "v2.mrc"
        write_movie(movie, 42, None, [], size=512, frames=8) if "size" in write_movie.__code__.co_varnames else write_movie(movie, 42, None, [])
        star = work / "v2.star"
        write_star(star, [movie.name])

        for bin_f in (1, 2):
            base = ["--patch_x", "3", "--patch_y", "3", "--bin_factor", str(bin_f), "--motion_engine", "v2"]
            s_cpu, _ = run_mc(binary, work, star, f"b{bin_f}_cpu", base)
            s_gpu, m_gpu = run_mc(binary, work, star, f"b{bin_f}_gpu", base + ["--gpu", str(args.gpu)])
            s_exp, m_exp = run_mc(binary, work, star, f"b{bin_f}_exp", base + ["--gpu", str(args.gpu), "--v2_fit_mode", "ols", "--local_interp", "cubic"])
            s_nb, m_nb = run_mc(binary, work, star, f"b{bin_f}_nobatch", base + ["--gpu", str(args.gpu)], env_extra={"MOTIONCORR_PATCH_BATCH": "0"})

            d_cg = max_lattice_diff(s_cpu, s_gpu)
            d_nb = max_lattice_diff(s_gpu, s_nb)
            assert d_cg < 1e-4, f"bin{bin_f} CPU vs CUDA diff {d_cg}"
            assert d_nb == 0.0, f"bin{bin_f} batched vs batch=0 diff {d_nb}"
            assert s_gpu.read_bytes() == s_exp.read_bytes(), f"bin{bin_f} default STAR != ols+cubic"
            assert m_gpu.read_bytes()[1024:] == m_exp.read_bytes()[1024:], f"bin{bin_f} default MRC != ols+cubic"
            assert s_gpu.read_bytes() == s_nb.read_bytes(), f"bin{bin_f} batched STAR != batch=0"
            assert m_gpu.read_bytes()[1024:] == m_nb.read_bytes()[1024:], f"bin{bin_f} batched MRC != batch=0"
            print(f"PASS v2_e2e bin={bin_f}: cpu_vs_cuda={d_cg:.3e} px, batch_vs_0=0 (bit-exact)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
