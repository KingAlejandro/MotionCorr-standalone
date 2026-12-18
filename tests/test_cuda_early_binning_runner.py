#!/usr/bin/env python3
"""End-to-end check of GPU-resident early binning (--bin_factor 2) on a CUDA build.

Before this route existed, --gpu with the default early binning skipped the resident
CUDA session: the forward FFT and the Fourier crop ran on the CPU. The route is now
resident. This test pins three things on a synthetic movie with known drift:

  1. WITNESS. The resident route is the one taken. The log must contain the session's
     "Movie early binning on the device" line. Without this a regression back to the
     CPU crop is silent: the products would still agree with the CPU run, because that
     is what it computes. (The --ingest witness cannot serve: a float32 MRC movie is
     recorded as "float" on the resident route too.)
  2. AGREEMENT. Product agreement between the CPU early-binning run and the CUDA run,
     both with --patch_x 5 --patch_y 5 --dose_weighting: the global trajectory to a
     small fraction of a pixel and the dose-weighted micrograph to a relative RMSE far
     below the signal. A wrong crop (row map, scaling, column shift) moves the
     micrograph by far more than the gate; tests/cuda_early_binning.cpp carries the
     mutants that prove it.
  3. LATE BINNING UNCHANGED. --no_early_binning --bin_factor 2 does not take the
     binned session (no witness line) and still agrees with the CPU late-binning run.

The movie is periodic (a non-periodic synthetic edge fakes a low-shift bias that looks
like an aligner defect), shifted by exact Fourier phase ramps.
"""
import argparse
import math
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

NX, NY, NFRAMES = 640, 512, 10
WITNESS = 'Movie early binning on the device'


def make_movie(path: Path) -> None:
    rng = np.random.default_rng(20261218)
    field = rng.standard_normal((NY, NX))
    spectrum = np.fft.fft2(field)
    fy = np.fft.fftfreq(NY)[:, None]
    fx = np.fft.fftfreq(NX)[None, :]
    radius = np.hypot(fx, fy)
    spectrum *= np.exp(-(radius / 0.10) ** 2) * (radius > 0.006)
    spectrum[0, 0] = 0
    base = np.fft.ifft2(spectrum).real
    base /= base.std()
    frames = []
    for f in range(NFRAMES):
        dx = 0.9 * f + 0.03 * f * f
        dy = -0.55 * f + 0.02 * f * f
        moved = np.fft.ifft2(np.fft.fft2(base) * np.exp(-2j * np.pi * (fx * dx + fy * dy))).real
        frames.append(120.0 + 30.0 * moved + rng.normal(0, 6.0, size=moved.shape))
    data = np.ascontiguousarray(np.stack(frames).astype('<f4'))
    header = bytearray(1024)
    struct.pack_into('<3i', header, 0, NX, NY, NFRAMES)
    struct.pack_into('<i', header, 12, 2)
    struct.pack_into('<3i', header, 28, NX, NY, NFRAMES)
    struct.pack_into('<3f', header, 40, float(NX), float(NY), float(NFRAMES))
    struct.pack_into('<3f', header, 52, 90.0, 90.0, 90.0)
    struct.pack_into('<3i', header, 64, 1, 2, 3)
    struct.pack_into('<3f', header, 76, float(data.min()), float(data.max()), float(data.mean()))
    header[208:212] = b'MAP '
    struct.pack_into('<i', header, 212, 0x00004144)
    path.write_bytes(bytes(header) + data.tobytes())


def write_star(path: Path) -> None:
    path.write_text(
        '# version 30001\n\ndata_optics\n\nloop_\n'
        '_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n'
        '_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n'
        '_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\n'
        'opticsGroup1 1 1.000 300.0 2.7 0.1\n\n'
        '# version 30001\n\ndata_movies\n\nloop_\n'
        '_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\nmovie.mrc 1\n')


def read_mrc(path: Path):
    data = path.read_bytes()
    nx, ny, nz, mode = struct.unpack('<4i', data[:16])
    assert mode == 2, mode
    return np.frombuffer(data[1024:1024 + nx * ny * nz * 4], dtype='<f4').reshape(nz * ny, nx).astype(np.float64)


def read_global_shifts(star: Path):
    labels, rows, in_block = [], [], False
    for line in star.read_text().splitlines():
        fields = line.split()
        if not fields or fields[0] == '#':
            continue
        if fields[0].startswith('data_'):
            in_block = fields[0] == 'data_global_shift'
            labels = []
            continue
        if not in_block or fields[0] == 'loop_':
            continue
        if fields[0].startswith('_rln'):
            labels.append(fields[0])
            continue
        row = dict(zip(labels, fields))
        rows.append((float(row['_rlnMicrographShiftX']), float(row['_rlnMicrographShiftY'])))
    assert len(rows) == NFRAMES, rows
    return np.array(rows)


def run(binary, work, out, extra, expect_witness):
    cmd = [str(binary), '--i', 'movies.star', '--o', out, '--use_own', '--j', '2', '--seed', '1',
           '--patch_x', '5', '--patch_y', '5', '--dose_weighting', '--dose_per_frame', '1.0',
           '--bfactor', '150', '--bin_factor', '2', '--skip_logfile', *extra]
    result = subprocess.run(cmd, cwd=work, text=True, capture_output=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    log = ''.join(p.read_text() for p in sorted((work / out).rglob('*.log')))
    log += result.stdout
    assert (WITNESS in log) == expect_witness, (
        f'{out}: witness line {"missing" if expect_witness else "present"}\n' + log[-3000:])
    return work / out / 'movie.mrc', work / out / 'movie.star'


def compare(label, ref, got, shift_gate, rmse_gate):
    ref_img, ref_star = ref
    got_img, got_star = got
    a, b = read_mrc(ref_img), read_mrc(got_img)
    assert a.shape == b.shape, (a.shape, b.shape)
    rmse = math.sqrt(((a - b) ** 2).sum() / (a ** 2).sum())
    shifts = np.abs(read_global_shifts(ref_star) - read_global_shifts(got_star)).max()
    print(f'{label}: relative RMSE {rmse:.3e} (gate {rmse_gate:.0e}), '
          f'max global-shift difference {shifts:.4f} px (gate {shift_gate})')
    assert rmse <= rmse_gate, f'{label}: micrograph differs, relative RMSE {rmse}'
    assert shifts <= shift_gate, f'{label}: global shifts differ by {shifts} px'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', required=True)
    parser.add_argument('--gpu', default='0')
    args = parser.parse_args()
    binary = Path(args.binary).resolve()
    with tempfile.TemporaryDirectory(prefix='mc_early_bin_') as tmp:
        work = Path(tmp)
        make_movie(work / 'movie.mrc')
        write_star(work / 'movies.star')
        cpu_early = run(binary, work, 'cpu_early', [], False)
        gpu_early = run(binary, work, 'gpu_early', ['--gpu', args.gpu], True)
        compare('resident early binning vs CPU early binning', cpu_early, gpu_early, 0.01, 1e-4)
        cpu_late = run(binary, work, 'cpu_late', ['--no_early_binning'], False)
        gpu_late = run(binary, work, 'gpu_late', ['--gpu', args.gpu, '--no_early_binning'], False)
        compare('GPU late binning vs CPU late binning', cpu_late, gpu_late, 0.01, 1e-4)
    print('PASS')


if __name__ == '__main__':
    sys.exit(main())
