#!/usr/bin/env python3
"""SSNR of corrected synthetic micrographs against the known truth.

For each micrograph O, the truth is sub-pixel registered to O (phase
correlation, parabolic peak fit), then per shell FRC(O, truth) gives
SSNR = FRC^2 / (1 - FRC^2). Reports the band-averaged SSNR ratio of each arm
to the GG arm.
usage: synth_eval.py <truth.mrc> <gg.mrc> <arm.mrc> [...]
"""
import sys, json, struct, numpy as np

APIX = 0.885


def read_mrc(p):
    with open(p, "rb") as fh:
        h = fh.read(1024)
        nx, ny, nz, mode = struct.unpack("<4i", h[:16])
        ext = struct.unpack("<i", h[92:96])[0]
        fh.seek(1024 + ext)
        return np.frombuffer(fh.read(nx * ny * 4), "<f4").reshape(ny, nx).astype(np.float64)


def register(truth, img):
    A, B = np.fft.rfft2(img), np.fft.rfft2(truth)
    c = np.fft.irfft2(A * np.conj(B) / (np.abs(A * np.conj(B)) + 1e-12), s=img.shape)
    iy, ix = np.unravel_index(np.argmax(c), c.shape)
    def sub(m, p, n):
        d = m - 2 * c[iy, ix] + p
        return 0.5 * (m - p) / d if d != 0 else 0.0
    n0, n1 = c.shape
    dy = sub(c[(iy - 1) % n0, ix], c[(iy + 1) % n0, ix], n0)
    dx = sub(c[iy, (ix - 1) % n1], c[iy, (ix + 1) % n1], n1)
    sy = (iy + dy + n0 / 2) % n0 - n0 / 2
    sx = (ix + dx + n1 / 2) % n1 - n1 / 2
    ky = np.fft.fftfreq(n0)[:, None]
    kx = np.fft.rfftfreq(n1)[None, :]
    return B * np.exp(-2j * np.pi * (kx * sx + ky * sy)), (sx, sy)


def ssnr_shells(truth, img, nbins=60):
    Bs, shift = register(truth, img)
    A = np.fft.rfft2(img)
    n0, n1 = img.shape
    ky = np.fft.fftfreq(n0, d=APIX)[:, None]
    kx = np.fft.rfftfreq(n1, d=APIX)[None, :]
    k = np.sqrt(kx * kx + ky * ky)
    kmax = 0.5 / APIX
    b = np.minimum((k / kmax * nbins).astype(int), nbins)
    w = np.where((np.arange(A.shape[1]) == 0) | (np.arange(A.shape[1]) == A.shape[1] - 1), 1.0, 2.0)[None, :] * np.ones_like(k)
    num = np.bincount(b.ravel(), (w * (A * np.conj(Bs)).real).ravel(), nbins + 1)[:nbins]
    pa = np.bincount(b.ravel(), (w * np.abs(A) ** 2).ravel(), nbins + 1)[:nbins]
    pb = np.bincount(b.ravel(), (w * np.abs(Bs) ** 2).ravel(), nbins + 1)[:nbins]
    frc = num / np.sqrt(pa * pb)
    kc = (np.arange(nbins) + 0.5) / nbins * kmax
    return kc, frc ** 2 / np.clip(1 - frc ** 2, 1e-12, None), shift


BANDS = [(20.0, 8.0), (8.0, 5.0), (5.0, 4.0), (4.0, 3.0), (3.0, 2.5), (2.5, 2.0)]
if __name__ == "__main__":
    truth = read_mrc(sys.argv[1])
    kc, s_gg, sh = ssnr_shells(truth, read_mrc(sys.argv[2]))
    out = {"gg": sys.argv[2], "gg_shift_px": sh, "arms": {}}
    for p in sys.argv[3:]:
        _, s, sh = ssnr_shells(truth, read_mrc(p))
        bands = {}
        for lo, hi in BANDS:
            q = (kc >= 1 / lo) & (kc < 1 / hi)
            bands[f"{lo:g}-{hi:g}A"] = float(np.mean(s[q]) / np.mean(s_gg[q]))
        out["arms"][p] = {"ssnr_ratio_vs_gg": bands, "shift_px": sh}
    print(json.dumps(out, indent=1))
