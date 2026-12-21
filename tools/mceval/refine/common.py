"""Shared constants, MRC/STAR helpers, and arm-contract validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np

MOVIE_IDS: Tuple[str, ...] = (
    "00021", "00022", "00023", "00024", "00025", "00026",
    "00027", "00028", "00029", "00030", "00031", "00035",
    "00036", "00037", "00039", "00040", "00042", "00043",
    "00044", "00045", "00046", "00047", "00048", "00049",
)

MOVIE_STEMS: Tuple[str, ...] = tuple(f"20170629_{mid}_frameImage" for mid in MOVIE_IDS)

TUTORIAL_ANGPIX = 0.885
TUTORIAL_VOLTAGE = 200.0
TUTORIAL_CS = 1.4
TUTORIAL_AMP_CONTRAST = 0.1
TUTORIAL_DOSE_PER_FRAME = 1.277
EXTRACT_SIZE_PX = 360
SCALE_SIZE_PX = 256
EXTRACTED_ANGPIX = TUTORIAL_ANGPIX * EXTRACT_SIZE_PX / SCALE_SIZE_PX  # 1.24453125
BG_RADIUS_PX = 71

DEFAULT_BAND_A: Tuple[float, float] = (8.0, 3.0)
DEFAULT_FSC_FLOOR = 0.143
FSC_BANDS_A: Dict[str, Tuple[float, float]] = {
    "8_5A": (8.0, 5.0),
    "5_3p5A": (5.0, 3.5),
    "4_2p8A": (4.0, 2.8),
}
PROBE_RES_A: Tuple[float, ...] = (4.0, 3.5, 3.2, 3.0)

PROVENANCE_SCHEMA_VERSION = 1
REQUIRED_PROVENANCE_KEYS = (
    "schema_version",
    "arm",
    "engine",
    "commit",
    "binary_sha256",
    "command",
    "exit_codes",
    "gpu_uuid",
    "movies",
)

# Higher-order optics columns produced by CtfRefine on v1 that must not leak
# into unbiased per-arm refinements.
V1_OPTICS_ABERRATION_COLS = {
    "_rlnBeamTiltX",
    "_rlnBeamTiltY",
    "_rlnOddZernike",
    "_rlnEvenZernike",
    "_rlnMagMat00",
    "_rlnMagMat01",
    "_rlnMagMat10",
    "_rlnMagMat11",
    "_rlnAnisoMag",
}

# Columns from job029 that carry v1-refined particle alignment / CTF priors.
# Only pick coordinates and particle identity/optics group are kept.
COORDS_ONLY_KEEP_COLS = (
    "_rlnCoordinateX",
    "_rlnCoordinateY",
    "_rlnAutopickFigureOfMerit",
    "_rlnMicrographName",
    "_rlnOpticsGroup",
)

_MOVIE_ID_RE = re.compile(r"20170629_(\d{5})_frameImage")


def movie_id_from_path(path_str: str) -> str:
    m = _MOVIE_ID_RE.search(path_str)
    if not m:
        raise ValueError(f"Cannot extract 5-digit movie id from {path_str!r}")
    return m.group(1)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_mrc_2d(path: Path) -> Tuple[np.ndarray, float, bytes]:
    """Read a 2D MRC file (mode 2 float32 or mode 12 float16/mode 1 int16).

    Returns (data_2d_float32, angpix_x, raw_header_bytes).
    """
    with open(path, "rb") as fh:
        hdr = fh.read(1024)
        if len(hdr) != 1024:
            raise ValueError(f"Truncated MRC header in {path}")
        nx, ny, nz, mode = struct.unpack_from("<4i", hdr, 0)
        if nz != 1:
            raise ValueError(f"Expected 2D MRC (nz=1), got nz={nz} in {path}")
        mx = struct.unpack_from("<i", hdr, 28)[0]
        xlen = struct.unpack_from("<f", hdr, 40)[0]
        nsymbt = struct.unpack_from("<i", hdr, 92)[0]
        if nsymbt > 0:
            fh.seek(nsymbt, os.SEEK_CUR)
        count = nx * ny
        if mode == 2:
            arr = np.fromfile(fh, dtype="<f4", count=count)
        elif mode == 1:
            arr = np.fromfile(fh, dtype="<i2", count=count).astype(np.float32)
        elif mode == 6:
            arr = np.fromfile(fh, dtype="<u2", count=count).astype(np.float32)
        elif mode == 12:
            arr = np.fromfile(fh, dtype="<f2", count=count).astype(np.float32)
        else:
            raise ValueError(f"Unsupported MRC mode {mode} in {path}")
        if arr.size != count:
            raise ValueError(f"Truncated MRC payload in {path}: {arr.size} != {count}")
    angpix = float(xlen / mx) if mx > 0 and xlen > 0 else 0.0
    return arr.reshape(ny, nx), angpix, hdr


def write_mrc_2d(path: Path, data: np.ndarray, angpix: float) -> None:
    """Write a 2D float32 MRC 2014 file with updated header statistics."""
    arr = np.ascontiguousarray(data, dtype="<f4")
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D array, got shape {arr.shape}")
    ny, nx = arr.shape
    hdr = bytearray(1024)
    struct.pack_into("<4i", hdr, 0, nx, ny, 1, 2)  # mode 2 = float32
    struct.pack_into("<3i", hdr, 28, nx, ny, 1)  # mx, my, mz
    struct.pack_into("<3f", hdr, 40, nx * angpix, ny * angpix, angpix)  # cellA
    struct.pack_into("<3f", hdr, 52, 90.0, 90.0, 90.0)  # cellB
    struct.pack_into("<3i", hdr, 64, 1, 2, 3)  # mapc, mapr, maps
    dmin = float(np.min(arr))
    dmax = float(np.max(arr))
    dmean = float(np.mean(arr))
    drms = float(np.std(arr))
    struct.pack_into("<3f", hdr, 76, dmin, dmax, dmean)
    struct.pack_into("<i", hdr, 88, 0)  # ispg
    struct.pack_into("<i", hdr, 92, 0)  # nsymbt
    hdr[208:212] = b"MAP "
    hdr[212:216] = bytes([0x44, 0x44, 0x00, 0x00])  # little-endian IEEE
    struct.pack_into("<f", hdr, 216, drms)
    struct.pack_into("<i", hdr, 220, 0)  # nlabl
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(hdr)
        arr.tofile(fh)


def mrc_payload_sha256(path: Path) -> str:
    """SHA-256 of the raw MRC voxel payload (skipping the 1024+nsymbt header)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        hdr = fh.read(1024)
        if len(hdr) != 1024:
            raise ValueError(f"Truncated MRC header in {path}")
        nsymbt = struct.unpack_from("<i", hdr, 92)[0]
        if nsymbt < 0:
            raise ValueError(f"Negative nsymbt={nsymbt} in {path}")
        if nsymbt > 0:
            fh.seek(nsymbt, os.SEEK_CUR)
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_star_loop(path: Path, block_name: str) -> Tuple[List[str], List[List[str]]]:
    """Parse a named loop_ data block from a RELION STAR file."""
    lines = path.read_text().splitlines()
    target = f"data_{block_name}" if not block_name.startswith("data_") else block_name
    try:
        i = next(idx for idx, line in enumerate(lines) if line.strip() == target)
    except StopIteration as exc:
        raise ValueError(f"Block {target!r} not found in {path}") from exc
    while i < len(lines) and lines[i].strip() != "loop_":
        i += 1
    if i >= len(lines):
        raise ValueError(f"loop_ not found under {target!r} in {path}")
    i += 1
    cols: List[str] = []
    while i < len(lines) and lines[i].strip().startswith("_"):
        cols.append(lines[i].strip().split()[0])
        i += 1
    rows: List[List[str]] = []
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            if rows:
                break
            continue
        if s.startswith("data_"):
            break
        if s.startswith("#"):
            i += 1
            continue
        rows.append(s.split())
        i += 1
    return cols, rows


def write_star_table(block_name: str, cols: List[str], rows: List[List[str]]) -> str:
    """Format one RELION STAR loop_ block."""
    out = [f"data_{block_name}", "", "loop_"]
    for idx, col in enumerate(cols, start=1):
        out.append(f"{col} #{idx}")
    for row in rows:
        out.append(" ".join(row))
    out.append("")
    return "\n".join(out)


def strip_v1_priors_and_aberrations(
    input_star: Path,
    output_star: Path,
    pixel_size_out: float = EXTRACTED_ANGPIX,
) -> int:
    """Convert a v1 Refine3D/job029 run_data.star into a coordinates-only STAR.

    Removes CtfRefine aberrations (BeamTilt, Odd/Even Zernike, MagMat),
    particle Euler angles, refined origins, and v1 CTF estimates so downstream
    extraction and refinement receive only the particle pick coordinates.
    """
    opt_cols, opt_rows = read_star_loop(input_star, "optics")
    keep_opt_idx = [i for i, c in enumerate(opt_cols) if c not in V1_OPTICS_ABERRATION_COLS]
    new_opt_cols = [opt_cols[i] for i in keep_opt_idx]
    new_opt_rows: List[List[str]] = []
    for row in opt_rows:
        new_row = [row[i] for i in keep_opt_idx]
        if "_rlnImagePixelSize" in new_opt_cols:
            new_row[new_opt_cols.index("_rlnImagePixelSize")] = f"{pixel_size_out:.6f}"
        new_opt_rows.append(new_row)

    p_cols, p_rows = read_star_loop(input_star, "particles")
    keep_p_cols = [c for c in COORDS_ONLY_KEEP_COLS if c in p_cols]
    for required in ("_rlnCoordinateX", "_rlnCoordinateY", "_rlnMicrographName"):
        if required not in keep_p_cols:
            raise ValueError(f"Required column {required} missing from {input_star}")
    keep_p_idx = [p_cols.index(c) for c in keep_p_cols]
    new_p_rows = [[row[i] for i in keep_p_idx] for row in p_rows]

    text = "\n".join(
        [
            "",
            "# version 30001",
            "",
            write_star_table("optics", new_opt_cols, new_opt_rows),
            "# version 30001",
            "",
            write_star_table("particles", keep_p_cols, new_p_rows),
        ]
    )
    output_star.parent.mkdir(parents=True, exist_ok=True)
    output_star.write_text(text)
    return len(new_p_rows)


def rewrite_ctf_micrograph_suffix(
    input_ctf_star: Path,
    output_ctf_star: Path,
    old_suffix: str = "_noDW.mrc",
    new_suffix: str = ".mrc",
) -> int:
    """Copy a RELION micrographs_ctf.star while swapping DW/noDW micrograph paths."""
    lines = input_ctf_star.read_text().splitlines()
    out: List[str] = []
    in_mics = False
    cols: List[str] = []
    n_changed = 0
    for line in lines:
        s = line.strip()
        if s == "data_micrographs":
            in_mics = True
            out.append(line)
            continue
        if in_mics and s.startswith("data_"):
            in_mics = False
            out.append(line)
            continue
        if in_mics and s.startswith("_rln"):
            cols.append(s.split()[0])
            out.append(line)
            continue
        if in_mics and s and not s.startswith("#") and s != "loop_" and cols:
            vals = s.split()
            im = cols.index("_rlnMicrographName")
            if vals[im].endswith(old_suffix):
                vals[im] = vals[im][: -len(old_suffix)] + new_suffix
                n_changed += 1
            out.append(" ".join(vals))
            continue
        out.append(line)
    output_ctf_star.parent.mkdir(parents=True, exist_ok=True)
    output_ctf_star.write_text("\n".join(out) + "\n")
    return n_changed


def write_provenance(arm_dir: Path, metadata: Dict[str, Any], movie_stems=None) -> Path:
    """Write provenance.json after computing payload hashes for all 24 movie pairs."""
    movies: Dict[str, Dict[str, Any]] = {}
    for stem in (MOVIE_STEMS if movie_stems is None else movie_stems):
        dw_path = arm_dir / f"{stem}.mrc"
        nodw_path = arm_dir / f"{stem}_noDW.mrc"
        if not dw_path.is_file():
            raise FileNotFoundError(f"Missing DW micrograph: {dw_path}")
        if not nodw_path.is_file():
            raise FileNotFoundError(f"Missing non-DW micrograph: {nodw_path}")
        arr, angpix, _ = read_mrc_2d(dw_path)
        movies[stem] = {
            "dw_file": dw_path.name,
            "dw_payload_sha256": mrc_payload_sha256(dw_path),
            "nodw_file": nodw_path.name,
            "nodw_payload_sha256": mrc_payload_sha256(nodw_path),
            "shape": [int(arr.shape[0]), int(arr.shape[1])],
            "angpix": round(float(angpix), 6),
        }
    record = dict(metadata)
    record["schema_version"] = PROVENANCE_SCHEMA_VERSION
    record["movies"] = movies
    prov_path = arm_dir / "provenance.json"
    prov_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return prov_path


def validate_arm_dir(arm_dir: Path, verify_hashes: bool = False, movie_stems=None) -> Dict[str, Any]:
    """Validate that an arm directory satisfies the benchmark contract."""
    prov_path = arm_dir / "provenance.json"
    if not prov_path.is_file():
        raise FileNotFoundError(f"Arm missing provenance.json: {arm_dir}")
    prov = json.loads(prov_path.read_text())
    missing_keys = [k for k in REQUIRED_PROVENANCE_KEYS if k not in prov]
    if missing_keys:
        raise ValueError(f"provenance.json in {arm_dir} missing keys: {missing_keys}")
    if prov["schema_version"] != PROVENANCE_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported provenance schema_version={prov['schema_version']} in {arm_dir}"
        )
    for stem in (MOVIE_STEMS if movie_stems is None else movie_stems):
        dw = arm_dir / f"{stem}.mrc"
        nodw = arm_dir / f"{stem}_noDW.mrc"
        if not dw.is_file():
            raise FileNotFoundError(f"Arm {arm_dir} missing DW micrograph {dw.name}")
        if not nodw.is_file():
            raise FileNotFoundError(f"Arm {arm_dir} missing non-DW micrograph {nodw.name}")
        if verify_hashes:
            entry = prov["movies"].get(stem)
            if not entry:
                raise ValueError(f"provenance.json missing movie entry {stem}")
            got_dw = mrc_payload_sha256(dw)
            got_nodw = mrc_payload_sha256(nodw)
            if got_dw != entry["dw_payload_sha256"]:
                raise ValueError(f"DW payload hash mismatch for {dw}")
            if got_nodw != entry["nodw_payload_sha256"]:
                raise ValueError(f"noDW payload hash mismatch for {nodw}")
    return prov
