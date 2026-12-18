#!/usr/bin/env python3
"""Is the non-decaying cross-frame power particle signal or detector pattern?

For one tutorial movie, compute the per-frame cross power
C_f(band) = sum Re[F_f conj(R - F_f)] in three geometries:
  detector : raw gain-corrected frames, no shifts (fixed pattern coherent,
             moving specimen partly incoherent)
  aligned  : frames shifted by MotionCorr's global shifts (specimen coherent)
  scrambled: frames shifted by large random whole-pixel offsets (neither
             coherent: noise floor)
Gain orientation is chosen as the one that minimises the variance of the
frame sum (a correct gain flattens it); the shift sign as the one that
maximises 20-10 A aligned power. usage: fixed_pattern_diag.py <movie id> <out.json>
"""
import sys, json, struct, numpy as np, tifffile

APIX = 0.885
T = "/home/alex/MotionCorr-standalone/relion30_tutorial/Movies"
RUN = "/mnt/clathrin/alex-research-20261218/wave2B/exp/runs/baseline/MotionCorr/Movies"
BANDS = [(20.0, 10.0), (8.0, 5.0), (5.0, 4.0), (4.0, 3.5), (3.5, 3.0)]


def read_mrc(p):
    with open(p, "rb") as fh:
        h = fh.read(1024)
        nx, ny, nz, mode = struct.unpack("<4i", h[:16])
        ext = struct.unpack("<i", h[92:96])[0]
        fh.seek(1024 + ext)
        return np.frombuffer(fh.read(nx * ny * 4), "<f4").reshape(ny, nx).astype(np.float32)


def shifts(mid):
    rows, on = [], False
    for l in open(f"{RUN}/20170629_{mid}_frameImage.star"):
        if l.startswith("data_global_shift"):
            on = True
            continue
        if on and l.strip() and l.split()[0].isdigit():
            rows.append([float(x) for x in l.split()[1:3]])
        elif on and l.startswith("data_") and rows:
            break
    return np.array(rows)


def band_power(F, kk):
    R = F.sum(0)
    out = []
    for f in range(F.shape[0]):
        c = (F[f] * np.conj(R - F[f])).real
        out.append([float(c[(kk >= 1 / lo) & (kk < 1 / hi)].sum()) for lo, hi in BANDS])
    return np.array(out)


mid = sys.argv[1]
frames = tifffile.imread(f"{T}/20170629_{mid}_frameImage.tiff").astype(np.float32)
gain = read_mrc(f"{T}/gain.mrc")
cands = {"as_is": gain, "flip_y": gain[::-1], "flip_x": gain[:, ::-1], "rot180": gain[::-1, ::-1]}
var = {k: float((frames.sum(0) * g).var()) for k, g in cands.items() if g.shape == frames.shape[1:]}
best = min(var, key=var.get)
frames *= cands[best]
nf, ny, nx = frames.shape
F = np.fft.rfft2(frames - frames.mean(axis=(1, 2), keepdims=True))
ky = np.fft.fftfreq(ny)[:, None]
kx = np.fft.rfftfreq(nx)[None, :]
kk = np.sqrt(kx ** 2 + ky ** 2) / APIX
w = np.where((np.arange(F.shape[2]) == 0) | (np.arange(F.shape[2]) == F.shape[2] - 1), 1.0, 2.0)[None, :]
F *= np.sqrt(w)  # half-plane multiplicity in the power sums
s = shifts(mid)
res = {"movie": mid, "gain_orientation": best, "gain_sum_variance": var, "bands_A": BANDS}
res["detector"] = band_power(F, kk).tolist()
best_sign, best_p = None, -np.inf
for sign in (1, -1):
    ph = np.exp(-2j * np.pi * sign * (kx[None] * s[:, 0, None, None] + ky[None] * s[:, 1, None, None]))
    p = band_power(F * ph, kk)
    if p[:, 0].sum() > best_p:
        best_p, best_sign, best = p[:, 0].sum(), sign, p
res["shift_sign"] = best_sign
res["aligned"] = best.tolist()
rng = np.random.default_rng(int(mid))
off = rng.integers(40, 400, size=(nf, 2)) * rng.choice([-1, 1], size=(nf, 2))
ph = np.exp(-2j * np.pi * (kx[None] * off[:, 0, None, None] + ky[None] * off[:, 1, None, None]))
res["scrambled"] = band_power(F * ph, kk).tolist()
json.dump(res, open(sys.argv[2], "w"), indent=1)
A, D, S = (np.array(res[k]) for k in ("aligned", "detector", "scrambled"))
print(mid, "gain", best if False else res["gain_orientation"], "sign", best_sign)
for b, (lo, hi) in enumerate(BANDS):
    print(f"  {lo:4.1f}-{hi:4.1f} A  sum C: aligned {A[:, b].sum():.3e} detector {D[:, b].sum():.3e} scrambled {S[:, b].sum():.3e}"
          f" | aligned frames 1-4/5-8/21-24: {A[0:4, b].sum():.2e} {A[4:8, b].sum():.2e} {A[20:24, b].sum():.2e}"
          f" | detector: {D[0:4, b].sum():.2e} {D[4:8, b].sum():.2e} {D[20:24, b].sum():.2e}")
