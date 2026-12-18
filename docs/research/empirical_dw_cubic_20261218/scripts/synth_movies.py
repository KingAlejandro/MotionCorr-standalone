#!/usr/bin/env python3
"""Synthetic counting movies for the --empirical_dw controls.

Each frame is Poisson(lam * (1 + c * t_f)), with t_f a periodic band-limited
texture attenuated by Grant-Grigorieff (2015) amplitude decay at the frame's
end dose (the same constants as MotioncorrRunner::doseWeighting, 300 kV), and
shifted by a small known drift. Conditions:
  gg   : exact GG damage, sharp frames (negative control: empirical DW must not
         lose SSNR against GG).
  blur : as gg, but frames 1-4 carry an extra B = 80 A^2 blur (positive
         control: early-frame blur that GG does not model).
The truth image is the undamaged texture at frame-0 position.
"""
import sys, struct, numpy as np

N, NF, APIX, DOSE, LAM, CONTRAST = 2048, 24, 0.885, 1.277, 1.0, 0.25


def write_mrc(path, stack):
    nz, ny, nx = stack.shape
    h = bytearray(1024)
    struct.pack_into("<10i", h, 0, nx, ny, nz, 2, 0, 0, 0, nx, ny, nz)
    struct.pack_into("<3f", h, 40, nx * APIX, ny * APIX, nz * APIX)
    struct.pack_into("<3i", h, 64, 1, 2, 3)
    struct.pack_into("<3f", h, 76, float(stack.min()), float(stack.max()), float(stack.mean()))
    h[208:212] = b"MAP "
    struct.pack_into("<4B", h, 212, 0x44, 0x44, 0, 0)
    with open(path, "wb") as fh:
        fh.write(bytes(h))
        fh.write(np.ascontiguousarray(stack, dtype="<f4").tobytes())


def main(cond, seed, out_movie, out_truth):
    rng = np.random.default_rng(seed)
    ky = np.fft.fftfreq(N, d=APIX)[:, None]
    kx = np.fft.rfftfreq(N, d=APIX)[None, :]
    k = np.sqrt(kx * kx + ky * ky)
    # texture spectrum: flat to ~10 A, gentle fall-off, no CTF zeros
    amp = np.exp(-20.0 * k * k / 4.0) / np.sqrt(1.0 + (k / 0.1) ** 2)
    amp[0, 0] = 0
    T = (rng.normal(size=k.shape) + 1j * rng.normal(size=k.shape)) * amp
    t0 = np.fft.irfft2(T, s=(N, N))
    T /= t0.std()
    truth = np.fft.irfft2(T, s=(N, N)).astype(np.float32)
    with np.errstate(divide="ignore"):
        Ne = (0.245 * np.power(k, -1.665) + 2.81) * 2.0
    frames = np.empty((NF, N, N), np.float32)
    for f in range(NF):
        dose = DOSE * (f + 1)
        att = np.exp(-dose / Ne)
        att[0, 0] = 1.0
        if cond == "blur" and f < 4:
            att = att * np.exp(-80.0 * k * k / 4.0)
        sx, sy = 0.35 * f, -0.22 * f          # px drift
        phase = np.exp(-2j * np.pi * (kx * APIX * sx + ky * APIX * sy))
        tf = np.fft.irfft2(T * att * phase, s=(N, N))
        lam = np.clip(LAM * (1.0 + CONTRAST * tf), 0, None)
        frames[f] = rng.poisson(lam).astype(np.float32)
    write_mrc(out_movie, frames)
    write_mrc(out_truth, truth[None])


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4])
