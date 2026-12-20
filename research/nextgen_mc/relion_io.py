"""RELION 5.0 compatible STAR outputs for nextgen_mc.

Exports:
- Per-movie motion STAR (`# version 50001`): `data_general`, `data_global_shift`,
  `data_local_motion_model` (18 X + 18 Y `ThirdOrderPolynomialModel` coefficients
  matching `src/micrograph_model.cpp` conventions exactly), and optional
  `data_hot_pixels`.
- Dataset `corrected_micrographs.star` (`data_optics` + `data_micrographs`).

Conventions (matching `src/micrograph_model.cpp` and `tools/motion_field.py`):
- frame is 1-based; first_frame = 1; z = frame - first_frame (0..N-1).
- u = ix / nx - 0.5, v = iy / ny - 0.5 (nx for x, ny for y).
- Total applied field D(frame, ix, iy) = global_shift[frame] + local_poly(z, u, v),
  in unbinned pixels. D = -u_forward.
- local_poly(z=0, u, v) == 0 identically (basis uses z, z^2, z^3 only).
- Spatial groups in order: ["1", "u", "u^2", "v", "v^2", "u*v"], each with [z, z^2, z^3].
- Because local_poly(0, u, v) == 0, `frame0` gauge is the exact natural gauge
  for RELION: D_total(frame=1, ix, iy) == 0 everywhere, global_shift[0] == (0, 0),
  and local_poly(0, u, v) == 0 with zero unrepresentable frame-0 spatial offset.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Literal, Optional, Sequence, Tuple

import numpy as np

from .basis import DisplacementBasis


@dataclass
class PolyModelFit:
    """Best-fit RELION ThirdOrderPolynomialModel representation of a field."""

    global_shift_x: np.ndarray  # (N,) float64 applied shift in px
    global_shift_y: np.ndarray  # (N,) float64 applied shift in px
    coeff_x: np.ndarray  # (18,) float64
    coeff_y: np.ndarray  # (18,) float64
    rms_residual_px: float
    rms_residual_A: float
    max_residual_px: float
    gauge: str


def fit_third_order_poly_model(
    basis: DisplacementBasis,
    theta: np.ndarray,
    pixel_size: float,
    gauge: Literal["frame0", "centroid"] = "frame0",
    n_grid: int = 25,
    first_frame: int = 1,
) -> PolyModelFit:
    """Fit RELION's 18-coeff ThirdOrderPolynomialModel to a nextgen_mc field.

    The global shifts come from the continuous model's global trajectory in the
    chosen gauge; the 18-coefficient polynomial (per axis) is least-squares
    fitted to the remaining local field D_total(z, u, v) - global_shift(z) on a
    regular (n_grid x n_grid) x n_frames lattice.
    """
    n_frames = basis.n_frames
    nx, ny = basis.nx, basis.ny

    ix = np.linspace(0.0, float(nx - 1), n_grid)
    iy = np.linspace(0.0, float(ny - 1), n_grid)
    xx, yy = np.meshgrid(ix, iy, indexing="xy")
    px = xx.ravel()
    py = yy.ravel()

    # Forward material displacement u(t, p) -> applied RELION field D = -u.
    d_total = -basis.eval_field(theta, px, py, gauge=gauge)  # (N, P, 2)

    # Global trajectory in the same gauge (applied convention D_g = -u_g).
    u_g = basis.eval_global(theta)  # (N, 2)
    if gauge == "frame0":
        # Anchor global shift at frame 0 to exact (0, 0).
        u_g = u_g - u_g[0:1]
    d_g = -u_g  # (N, 2)

    # Residual local field to represent by ThirdOrderPolynomialModel.
    d_loc = d_total - d_g[:, None, :]  # (N, P, 2)

    u = px / float(nx) - 0.5
    v = py / float(ny) - 0.5
    spatial = np.stack([np.ones_like(u), u, u * u, v, v * v, u * v], axis=1)  # (P, 6)

    frames_1 = np.arange(1, n_frames + 1, dtype=np.float64)
    z = frames_1 - float(first_frame)  # (N,) = 0..N-1
    temporal = np.stack([z, z * z, z * z * z], axis=1)  # (N, 3)

    # Design matrix A of shape (N*P, 18): group g in [0..5], power p in [0..2]
    # Matches src/micrograph_model.cpp coefficient index 3*g + p.
    A = (temporal[:, None, None, :] * spatial[None, :, :, None]).reshape(
        n_frames * px.size, 18
    )
    bx = d_loc[:, :, 0].ravel()
    by = d_loc[:, :, 1].ravel()

    # Scale temporal columns for clean numerical conditioning of normal equations.
    col_scale = np.maximum(np.linalg.norm(A, axis=0), 1e-12)
    A_s = A / col_scale[None, :]
    cx_s, _, _, _ = np.linalg.lstsq(A_s, bx, rcond=None)
    cy_s, _, _, _ = np.linalg.lstsq(A_s, by, rcond=None)
    coeff_x = cx_s / col_scale
    coeff_y = cy_s / col_scale

    rx = A @ coeff_x - bx
    ry = A @ coeff_y - by
    err = np.hypot(rx, ry)
    rms_px = float(np.sqrt(np.mean(err * err)))
    max_px = float(np.max(err))

    return PolyModelFit(
        global_shift_x=d_g[:, 0].copy(),
        global_shift_y=d_g[:, 1].copy(),
        coeff_x=coeff_x,
        coeff_y=coeff_y,
        rms_residual_px=rms_px,
        rms_residual_A=rms_px * float(pixel_size),
        max_residual_px=max_px,
        gauge=gauge,
    )


def compute_accum_motion_angstrom(
    global_shift_x: np.ndarray,
    global_shift_y: np.ndarray,
    pixel_size: float,
    dose_per_frame: float,
    early_late_dose_A2: float = 4.0,
) -> Tuple[float, float, float]:
    """Compute (total, early, late) accumulated global motion in Angstroms."""
    dx = np.diff(global_shift_x)
    dy = np.diff(global_shift_y)
    steps_A = np.hypot(dx, dy) * float(pixel_size)
    total = float(np.sum(steps_A))
    if dose_per_frame > 0.0:
        # RELION splits early/late at cumulative dose <= 4.0 e-/A^2.
        cum_dose = (np.arange(1, len(steps_A) + 1) + 0.5) * float(dose_per_frame)
        early_mask = cum_dose <= early_late_dose_A2
        early = float(np.sum(steps_A[early_mask]))
    else:
        split = min(3, len(steps_A))
        early = float(np.sum(steps_A[:split]))
    late = total - early
    return total, early, late


def write_relion_motion_star(
    out_path: Path,
    movie_path: Path,
    basis: DisplacementBasis,
    theta: np.ndarray,
    pixel_size: float,
    voltage: float,
    dose_per_frame: float,
    pre_exposure: float = 0.0,
    gain_path: Optional[Path] = None,
    binning: float = 1.0,
    gauge: Literal["frame0", "centroid"] = "frame0",
    first_frame: int = 1,
    hot_pixels: Optional[Sequence[Tuple[int, int]]] = None,
    max_hot_pixels: int = 5000,
) -> PolyModelFit:
    """Write a RELION 5.0-compatible per-movie motion STAR file.

    Returns the PolyModelFit (including the polynomial approximation residual).
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fit = fit_third_order_poly_model(
        basis=basis,
        theta=theta,
        pixel_size=pixel_size,
        gauge=gauge,
        first_frame=first_frame,
    )

    lines = [
        "",
        "# version 50001",
        "",
        "data_general",
        "",
        f"{'_rlnImageSizeX':<42s} {basis.nx:d}",
        f"{'_rlnImageSizeY':<42s} {basis.ny:d}",
        f"{'_rlnImageSizeZ':<42s} {basis.n_frames:d}",
        f"{'_rlnMicrographMovieName':<42s} {str(movie_path)}",
        f"{'_rlnMicrographGainName':<42s} {str(gain_path) if gain_path is not None else ''}",
        f"{'_rlnMicrographBinning':<42s} {float(binning):.6f}",
        f"{'_rlnMicrographOriginalPixelSize':<42s} {float(pixel_size):.6f}",
        f"{'_rlnMicrographDoseRate':<42s} {float(dose_per_frame):.6f}",
        f"{'_rlnMicrographPreExposure':<42s} {float(pre_exposure):.6f}",
        f"{'_rlnVoltage':<42s} {float(voltage):.6f}",
        f"{'_rlnMicrographStartFrame':<42s} {int(first_frame):d}",
        f"{'_rlnMotionModelVersion':<42s} 1",
        " ",
        "",
        "# version 50001",
        "",
        "data_global_shift",
        "",
        "loop_ ",
        "_rlnMicrographFrameNumber #1 ",
        "_rlnMicrographShiftX #2 ",
        "_rlnMicrographShiftY #3 ",
    ]
    for i in range(basis.n_frames):
        lines.append(
            f"{i + 1:12d} {fit.global_shift_x[i]:12.6f} {fit.global_shift_y[i]:12.6f} "
        )
    lines += [
        " ",
        "",
        "# version 50001",
        "",
        "data_local_motion_model",
        "",
        "loop_ ",
        "_rlnMotionModelCoeffsIdx #1 ",
        "_rlnMotionModelCoeff #2 ",
    ]
    all_coeffs = np.concatenate([fit.coeff_x, fit.coeff_y])
    for idx, val in enumerate(all_coeffs):
        lines.append(f"{idx:12d} {float(val):.15e} ")
    lines.append(" ")

    if hot_pixels:
        hp = list(hot_pixels)[:max_hot_pixels]
        lines += [
            "",
            "# version 50001",
            "",
            "data_hot_pixels",
            "",
            "loop_ ",
            "_rlnCoordinateX #1 ",
            "_rlnCoordinateY #2 ",
        ]
        for x, y in hp:
            lines.append(f"{float(x):12.6f} {float(y):12.6f} ")
        lines.append(" ")

    lines.append("")
    out_path.write_text("\n".join(lines) + "\n")
    return fit


def write_corrected_micrographs_star(
    out_path: Path,
    entries: Sequence[Dict[str, object]],
    pixel_size: float,
    voltage: float,
    cs: float = 1.4,
    amplitude_contrast: float = 0.1,
    optics_group_name: str = "opticsGroup1",
    optics_group: int = 1,
) -> None:
    """Write a RELION 5.0-compatible corrected_micrographs.star."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "",
        "# version 50001",
        "",
        "data_optics",
        "",
        "loop_ ",
        "_rlnOpticsGroupName #1 ",
        "_rlnOpticsGroup #2 ",
        "_rlnMicrographOriginalPixelSize #3 ",
        "_rlnVoltage #4 ",
        "_rlnSphericalAberration #5 ",
        "_rlnAmplitudeContrast #6 ",
        "_rlnMicrographPixelSize #7 ",
        f"{optics_group_name:<16s} {optics_group:4d} {float(pixel_size):12.6f} "
        f"{float(voltage):12.6f} {float(cs):12.6f} {float(amplitude_contrast):12.6f} "
        f"{float(pixel_size):12.6f} ",
        " ",
        "",
        "# version 50001",
        "",
        "data_micrographs",
        "",
        "loop_ ",
        "_rlnMicrographNameNoDW #1 ",
        "_rlnMicrographName #2 ",
        "_rlnMicrographMetadata #3 ",
        "_rlnOpticsGroup #4 ",
        "_rlnAccumMotionTotal #5 ",
        "_rlnAccumMotionEarly #6 ",
        "_rlnAccumMotionLate #7 ",
    ]
    for e in entries:
        lines.append(
            f"{str(e['micrograph_nodw'])} {str(e['micrograph_dw'])} {str(e['metadata_star'])} "
            f"{int(e.get('optics_group', optics_group)):4d} "
            f"{float(e['accum_total_A']):12.6f} "
            f"{float(e['accum_early_A']):12.6f} "
            f"{float(e['accum_late_A']):12.6f} "
        )
    lines += [" ", ""]
    out_path.write_text("\n".join(lines) + "\n")
