"""Movie/gain/MRC/TIFF I/O, defect cleaning, and STAR serialization."""

from __future__ import annotations

import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np


@dataclass
class MovieData:
    """In-memory gain-corrected movie stack in MRC row order (y=0 bottom)."""

    frames: np.ndarray  # float32 (N, H, W)
    pixel_size: float
    voltage: float
    dose_per_frame: float
    pre_exposure: float = 0.0
    source_path: Optional[Path] = None
    hot_pixel_count: int = 0
    dead_pixel_count: int = 0
    gain_zero_count: int = 0
    defect_mask: Optional[np.ndarray] = None  # bool (H, W), True = defect
    gain_ref: Optional[np.ndarray] = None  # float32 (H, W) after rot/flip, if provided


def read_mrc(path: Path) -> Tuple[np.ndarray, Dict[str, float]]:
    """Read a 2D or 3D MRC file into a float32 array with shape (nz, ny, nx)."""
    path = Path(path)
    with path.open("rb") as fh:
        header = fh.read(1024)
        if len(header) < 1024:
            raise ValueError(f"Truncated MRC header in {path}")
        nx, ny, nz, mode = struct.unpack_from("<4i", header, 0)
        mx, my, mz = struct.unpack_from("<3i", header, 28)
        cella_x, cella_y, cella_z = struct.unpack_from("<3f", header, 40)
        nsymbt = struct.unpack_from("<i", header, 92)[0]
        if nsymbt > 0:
            fh.seek(1024 + nsymbt)
        dtype_map = {
            0: np.dtype("<i1"),
            1: np.dtype("<i2"),
            2: np.dtype("<f4"),
            6: np.dtype("<u2"),
            12: np.dtype("<f2"),
        }
        if mode not in dtype_map:
            raise ValueError(f"Unsupported MRC mode {mode} in {path}")
        dtype = dtype_map[mode]
        count = int(nx) * int(ny) * int(nz)
        data = np.fromfile(fh, dtype=dtype, count=count)
        if data.size != count:
            raise ValueError(
                f"Truncated MRC payload in {path}: expected {count}, got {data.size}"
            )
    arr = data.reshape((nz, ny, nx)).astype(np.float32, copy=False)
    apix = float(cella_x / mx) if (mx > 0 and cella_x > 0) else 0.0
    meta = {
        "nx": int(nx),
        "ny": int(ny),
        "nz": int(nz),
        "mode": int(mode),
        "pixel_size": apix,
    }
    return arr, meta


def write_mrc_2d(
    path: Path,
    image: np.ndarray,
    pixel_size: float = 1.0,
    stats: Optional[Tuple[float, float, float, float]] = None,
) -> None:
    """Write a 2D float32 MRC2014 micrograph compatible with CTFFIND4 and RELION."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = np.ascontiguousarray(image, dtype="<f4")
    if img.ndim != 2:
        raise ValueError(f"write_mrc_2d expects 2D image, got shape {img.shape}")
    ny, nx = img.shape
    nz = 1
    if stats is not None:
        dmin, dmax, dmean, rms = (float(stats[0]), float(stats[1]), float(stats[2]), float(stats[3]))
    else:
        dmin = float(np.min(img))
        dmax = float(np.max(img))
        dmean = float(np.mean(img, dtype=np.float64))
        rms = float(np.std(img, dtype=np.float64))
    apix = float(pixel_size) if pixel_size > 0 else 1.0

    header = bytearray(1024)
    struct.pack_into("<4i", header, 0, nx, ny, nz, 2)
    struct.pack_into("<3i", header, 16, 0, 0, 0)  # nxstart, nystart, nzstart
    struct.pack_into("<3i", header, 28, nx, ny, nz)
    struct.pack_into("<3f", header, 40, nx * apix, ny * apix, apix)
    struct.pack_into("<3f", header, 52, 90.0, 90.0, 90.0)
    struct.pack_into("<3i", header, 64, 1, 2, 3)
    struct.pack_into("<3f", header, 76, dmin, dmax, dmean)
    struct.pack_into("<i", header, 108, 20140)  # MRC2014 nversion
    header[208:212] = b"MAP "
    header[212:216] = bytes((0x44, 0x41, 0x00, 0x00))
    struct.pack_into("<f", header, 216, rms)
    with path.open("wb") as fh:
        fh.write(header)
        img.tofile(fh)


def transform_gain(gain: np.ndarray, gain_rot: int = 0, gain_flip: int = 0) -> np.ndarray:
    """Apply RELION/MotionCor2 gain rotation (CW 90 deg steps) and flip."""
    g = np.asarray(gain, dtype=np.float32)
    if g.ndim == 3:
        g = g[0]
    rot = int(gain_rot) % 4
    if rot:
        # RELION/MotionCor2 clockwise 90 deg in image coords (y up) = np.rot90 k=-rot
        # Wait: in row-major MRC coords (y increases with row index), CW in display
        # corresponds to k=rot; match src/motioncorr_runner.cpp convention.
        g = np.rot90(g, k=rot)
    if gain_flip == 1:
        g = g[::-1, :]
    elif gain_flip == 2:
        g = g[:, ::-1]
    elif gain_flip != 0:
        raise ValueError(f"gain_flip must be 0, 1, or 2, got {gain_flip}")
    return np.ascontiguousarray(g, dtype=np.float32)


def clean_hot_pixels(
    frames: np.ndarray,
    sigma_thresh: float = 6.0,
    max_fraction: float = 0.01,
) -> Tuple[np.ndarray, int]:
    """Deterministically detect and replace static hot/dead detector pixels.

    Uses the temporal mean image (where shot noise drops by sqrt(N)) compared
    against a fast 3x3 neighbor mean, replacing outliers using valid 8-neighbors.
    """
    n_frames, ny, nx = frames.shape
    mean_img = frames.mean(axis=0, dtype=np.float64)

    # Local 3x3 mean excluding center pixel
    padded = np.pad(mean_img, 1, mode="edge")
    nbr_sum = (
        padded[:-2, :-2]
        + padded[:-2, 1:-1]
        + padded[:-2, 2:]
        + padded[1:-1, :-2]
        + padded[1:-1, 2:]
        + padded[2:, :-2]
        + padded[2:, 1:-1]
        + padded[2:, 2:]
    )
    nbr_mean = nbr_sum * (1.0 / 8.0)
    diff = mean_img - nbr_mean

    med = float(np.median(diff))
    mad = float(np.median(np.abs(diff - med)))
    robust_sigma = 1.4826 * mad
    if robust_sigma <= 1e-12:
        robust_sigma = float(np.std(diff))
    if robust_sigma <= 1e-12:
        return frames, 0

    # Hot or dead pixel detection: require clear deviation from both local
    # neighbors and global distribution so normal Poisson peaks are spared.
    bad_mask = np.abs(diff - med) > (sigma_thresh * robust_sigma)
    n_bad = int(bad_mask.sum())
    if n_bad == 0:
        return frames, 0
    if n_bad > max_fraction * ny * nx:
        # Guard against mis-triggering on extreme binary/quantized data
        return frames, 0

    ys, xs = np.nonzero(bad_mask)
    valid = ~bad_mask
    out = frames.copy()
    for y, x in zip(ys.tolist(), xs.tolist()):
        y0, y1 = max(0, y - 1), min(ny, y + 2)
        x0, x1 = max(0, x - 1), min(nx, x + 2)
        v_patch = valid[y0:y1, x0:x1]
        if v_patch.any():
            out[:, y, x] = frames[:, y0:y1, x0:x1][:, v_patch].mean(axis=1)
        else:
            # Fallback to 5x5 neighborhood
            y0, y1 = max(0, y - 2), min(ny, y + 3)
            x0, x1 = max(0, x - 2), min(nx, x + 3)
            v_patch = valid[y0:y1, x0:x1]
            if v_patch.any():
                out[:, y, x] = frames[:, y0:y1, x0:x1][:, v_patch].mean(axis=1)
    return out, n_bad


def load_movie(
    movie_path: Path,
    gain_path: Optional[Path] = None,
    gain_rot: int = 0,
    gain_flip: int = 0,
    pixel_size: float = 0.885,
    voltage: float = 300.0,
    dose_per_frame: float = 1.0,
    pre_exposure: float = 0.0,
    skip_defect: bool = False,
    first_frame: int = 1,
    last_frame: int = -1,
    use_native: bool = True,
) -> MovieData:
    """Load an MRC or TIFF movie stack, apply gain reference, and clean defects."""
    movie_path = Path(movie_path)
    suffix = movie_path.suffix.lower()
    frames = None
    if use_native and suffix in (".mrc", ".mrcs", ".tif", ".tiff"):
        try:
            from .cuda.wrapper import get_cuda_backend

            backend = get_cuda_backend(device_id=0)
            if backend is not None:
                pool = backend.get_shared_ingest_pool()
                hm = pool.read_sync(movie_path, first_frame=first_frame, last_frame=last_frame, slot_idx=0)
                frames = np.array(hm.as_numpy_view(), dtype=np.float32, copy=True)
                if pixel_size <= 0 and hm.pixel_size > 0:
                    pixel_size = float(hm.pixel_size)
        except Exception:
            frames = None

    if frames is None:
        if suffix in (".mrc", ".mrcs"):
            frames, meta = read_mrc(movie_path)
            if pixel_size <= 0 and meta["pixel_size"] > 0:
                pixel_size = meta["pixel_size"]
        elif suffix in (".tif", ".tiff"):
            import tifffile

            raw = tifffile.imread(str(movie_path), maxworkers=16)
            if raw.ndim == 2:
                raw = raw[None, :, :]
            # RELION flips TIFF rows vertically to match MRC bottom-left origin.
            frames = np.ascontiguousarray(raw[:, ::-1, :], dtype=np.float32)
        else:
            raise ValueError(f"Unsupported movie format: {movie_path}")

        f0 = max(0, int(first_frame) - 1)
        f1 = frames.shape[0] if last_frame <= 0 else min(frames.shape[0], int(last_frame))
        if f0 > 0 or f1 < frames.shape[0]:
            frames = np.ascontiguousarray(frames[f0:f1], dtype=np.float32)

    gain_2d = None
    if gain_path is not None:
        gain_arr, _ = read_mrc(Path(gain_path))
        gain = transform_gain(gain_arr, gain_rot=gain_rot, gain_flip=gain_flip)
        if gain.shape != frames.shape[1:]:
            raise ValueError(
                f"Gain shape {gain.shape} does not match movie frame shape {frames.shape[1:]}"
            )
        gain_2d = gain
        frames = frames * gain[None, :, :]

    n_hot = 0
    n_dead = 0
    n_gzero = 0
    defect_mask = None
    if not skip_defect:
        from .defects import detect_defect_mask

        defect_mask, dstats = detect_defect_mask(frames, gain=gain_2d)
        n_hot = dstats.n_hot_cold
        n_dead = dstats.n_all_zero
        n_gzero = dstats.n_gain_zero

    return MovieData(
        frames=np.ascontiguousarray(frames, dtype=np.float32),
        pixel_size=float(pixel_size),
        voltage=float(voltage),
        dose_per_frame=float(dose_per_frame),
        pre_exposure=float(pre_exposure),
        source_path=movie_path,
        hot_pixel_count=n_hot,
        dead_pixel_count=n_dead,
        gain_zero_count=n_gzero,
        defect_mask=defect_mask,
        gain_ref=gain_2d,
    )


def unique_output_stems(movie_paths: List[Path]) -> List[str]:
    """Unique output stem per input movie, in input order.

    A basename shared by several movies is prefixed with its parent directory name
    (dose1-s00/movie.mrcs -> dose1-s00_movie). Any name that still collides, including
    with another movie's plain stem (a/movie vs a_movie), gets a numeric suffix, so
    distinct movies can never overwrite each other's products.
    """
    counts: Dict[str, int] = {}
    for mp in movie_paths:
        counts[mp.stem] = counts.get(mp.stem, 0) + 1
    wanted = [f"{mp.parent.name}_{mp.stem}" if counts[mp.stem] > 1 else mp.stem for mp in movie_paths]
    taken = set()
    out: List[str] = []
    for w in wanted:
        name, k = w, 2
        while name in taken:
            name, k = f"{w}_{k}", k + 1
        taken.add(name)
        out.append(name)
    return out


def parse_movies_star(star_path: Path) -> Tuple[Dict[str, float], List[Path]]:
    """Parse a RELION 3.1+ movies.star file for optics metadata and movie paths."""
    star_path = Path(star_path)
    base_dir = star_path.parent
    text = star_path.read_text()
    optics: Dict[str, float] = {
        "pixel_size": 1.0,
        "voltage": 300.0,
        "cs": 2.7,
        "amplitude_contrast": 0.1,
    }
    movies: List[Path] = []

    section = None
    cols: List[str] = []
    in_loop = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("data_"):
            section = line[5:]
            cols = []
            in_loop = False
            continue
        if line == "loop_":
            in_loop = True
            cols = []
            continue
        if line.startswith("_"):
            if in_loop:
                cols.append(line.split()[0])
            continue
        if in_loop and cols:
            parts = line.split()
            if len(parts) < len(cols):
                continue
            row = dict(zip(cols, parts))
            if section == "optics":
                if "_rlnMicrographOriginalPixelSize" in row:
                    optics["pixel_size"] = float(row["_rlnMicrographOriginalPixelSize"])
                if "_rlnVoltage" in row:
                    optics["voltage"] = float(row["_rlnVoltage"])
                if "_rlnSphericalAberration" in row:
                    optics["cs"] = float(row["_rlnSphericalAberration"])
                if "_rlnAmplitudeContrast" in row:
                    optics["amplitude_contrast"] = float(row["_rlnAmplitudeContrast"])
            elif section in ("movies", ""):
                key = "_rlnMicrographMovieName"
                if key in row:
                    p = Path(row[key])
                    movies.append(p if p.is_absolute() else (base_dir / p))
    return optics, movies
