"""Stage 1: Data-derived cross-frame Fisher weights & static fixed-pattern removal.

Implements:
- Unbiased cross-frame power spectrum S_cross(k) and noise power N(k) using the
  O(N) sum-of-squares identity (immune to white/colored independent shot noise).
- Automatic 2D empirical SSNR(k) and exact marginal Gaussian log-likelihood
  Fisher weights W_lik(k) that zero CTF nodes and adapt to any specimen without
  a hardcoded B=150 guess.
- Explicit high-pass cutoff (k < 1/500 A).
- Regularized Wiener-shrunk fixed-pattern residual estimator b_hat(x) that
  identically vanishes when motion is zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, Tuple

import numpy as np

from .stage0_global import tukey_2d

_DOSE_AMP_CACHE: dict[tuple, np.ndarray] = {}
_FINALIZE_W_CACHE: dict[tuple, tuple] = {}


@dataclass
class TileGeometry:
    """50%-overlapping tile layout covering the micrograph."""

    tile_h: int
    tile_w: int
    y0s: np.ndarray  # (W,) int32 top-left y
    x0s: np.ndarray  # (W,) int32 top-left x
    centers_x: np.ndarray  # (W,) float64
    centers_y: np.ndarray  # (W,) float64
    overlap_multiplicity: float  # sum_w ||win||_2^2 / (H*W) for calibrated Fisher info
    window: np.ndarray  # (tile_h, tile_w) float32 Tukey window


@dataclass
class Stage1Data:
    """Cropped tile spectra, frequency grids, Fisher weights, and diagnostics."""

    geometry: TileGeometry
    F_tiles: np.ndarray  # (W, N, nky, nkx) complex64 cropped tile spectra
    kx: np.ndarray  # (nkx,) float64 cycles/px
    ky: np.ndarray  # (nky,) float64 cycles/px
    dose_amp: np.ndarray  # (N, nky, nkx) float32 a_t(k)
    S_cross: np.ndarray  # (nky, nkx) float64 cleaned empirical signal power
    N_pow: np.ndarray  # (nky, nkx) float64 empirical noise power per frame
    ssnr: np.ndarray  # (nky, nkx) float64 empirical per-frame SSNR(k)
    W_eff: np.ndarray  # (nky, nkx) float64 calibrated Fisher weight c(k)*W_lik(k)/eta_ov
    fixed_pattern_rms_rel: float  # RMS(b_hat) / std(frame)
    fixed_pattern_map: Optional[np.ndarray] = None  # (H, W) float32 if computed
    tile_valid_frac: Optional[np.ndarray] = None  # (W,) float64 valid pixel weight in [0, 1]


def grant_grigorieff_amp(
    k_inv_ang: np.ndarray,
    doses_300kv: np.ndarray,
) -> np.ndarray:
    """Grant & Grigorieff (2015) radiation damage amplitude envelope a_t(k).

    Returns shape (N, *k_inv_ang.shape) float32.
    """
    k = np.maximum(np.asarray(k_inv_ang, dtype=np.float64), 1e-6)
    Nc = 0.245 * (k ** (-1.665)) + 2.81
    Ne = 2.0 * Nc  # exp(-D / (2 Nc))
    doses = np.asarray(doses_300kv, dtype=np.float64).reshape((-1,) + (1,) * k.ndim)
    amp = np.exp(-doses / Ne[None, ...])
    # At DC (k -> 0), Nc -> inf so amp -> 1
    amp = np.where(np.asarray(k_inv_ang)[None, ...] < 1e-6, 1.0, amp)
    return amp.astype(np.float32)


def equivalent_300kv_doses(
    n_frames: int,
    dose_per_frame: float,
    voltage: float,
    pre_exposure: float = 0.0,
    midpoint: bool = False,
) -> np.ndarray:
    """Compute equivalent 300 kV cumulative dose per frame matching RELION conventions."""
    idx = np.arange(n_frames, dtype=np.float64) + (0.5 if midpoint else 1.0)
    doses = float(pre_exposure) + float(dose_per_frame) * idx
    if abs(voltage - 200.0) <= 5.0:
        doses = doses / 0.8
    elif abs(voltage - 100.0) <= 5.0:
        doses = doses / 0.64
    return doses


@lru_cache(maxsize=16)
def build_tile_geometry(
    ny: int,
    nx: int,
    tile_size: Optional[int] = None,
    tukey_alpha: float = 0.35,
) -> TileGeometry:
    """Build a 50%-overlapping Tukey-apodized tile grid covering (ny, nx)."""
    if tile_size is None:
        min_dim = min(ny, nx)
        if min_dim >= 2048:
            tile_size = 512
        elif min_dim >= 1024:
            tile_size = 384
        elif min_dim >= 512:
            tile_size = 192
        else:
            tile_size = max(64, (min_dim // 3) // 16 * 16)

    th = min(int(tile_size), ny)
    tw = min(int(tile_size), nx)
    stride_y = max(16, th // 2)
    stride_x = max(16, tw // 2)

    def _positions(length: int, tile: int, stride: int) -> List[int]:
        if tile >= length:
            return [0]
        pos = list(range(0, length - tile + 1, stride))
        if pos[-1] != length - tile:
            pos.append(length - tile)
        return pos

    ys = _positions(ny, th, stride_y)
    xs = _positions(nx, tw, stride_x)

    y0_list, x0_list = [], []
    for y0 in ys:
        for x0 in xs:
            y0_list.append(y0)
            x0_list.append(x0)

    y0s = np.array(y0_list, dtype=np.int32)
    x0s = np.array(x0_list, dtype=np.int32)
    centers_y = y0s.astype(np.float64) + 0.5 * th
    centers_x = x0s.astype(np.float64) + 0.5 * tw
    win = tukey_2d(th, tw, alpha=tukey_alpha)

    # Exact pixel-energy overlap multiplicity eta_ov = sum_w ||win||_2^2 / (H*W)
    # and exact Welch 2D window-correlation bandwidth factor beta_win = L_y*L_x * sum(w^4) / (sum(w^2))^2
    # so the effective Fisher information accounts for both tile overlap and DFT bin correlation.
    w64 = win.astype(np.float64)
    w2_sum = float(np.sum(w64 * w64))
    w4_sum = float(np.sum(w64 * w64 * w64 * w64))
    beta_win = max(1.0, (float(th * tw) * w4_sum) / max(1e-18, w2_sum * w2_sum))
    eta_ov = max(1.0, (len(y0s) * w2_sum) / float(ny * nx)) * beta_win

    return TileGeometry(
        tile_h=th,
        tile_w=tw,
        y0s=y0s,
        x0s=x0s,
        centers_x=centers_x,
        centers_y=centers_y,
        overlap_multiplicity=eta_ov,
        window=win,
    )


def estimate_fixed_pattern(
    frames: np.ndarray,
    global_shifts: np.ndarray,
    wiener_thresh: float = 2.5,
    defect_mask: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, float]:
    """Estimate static detector fixed-pattern residual b_hat(y, x).

    Solves the exact 2x2 Fourier separation of static b(x) and moving s(x - u_t):
      y_det(k)     = b(k) + M(k) s(k)
      y_aligned(k) = M*(k) b(k) + s(k)
    where M(k) = (1/N) sum_t exp(-2pi i k.u_t).

    Properties:
    - Identically 0 when global_shifts == 0 (since M(k) == 1).
    - Wiener-shrunk against per-frame noise power N(k)/N so clean synthetic
      movies without fixed-pattern artifacts suffer zero noise injection.
    """
    n_frames, ny, nx = frames.shape
    u = np.asarray(global_shifts, dtype=np.float64)
    # If total shift range is < 0.25 px, motion cannot separate static pattern from specimen
    shift_span = float(
        max(np.ptp(u[:, 0]), np.ptp(u[:, 1]))
    )
    if shift_span < 0.25 or n_frames < 3:
        return np.zeros((ny, nx), dtype=np.float32), 0.0

    # Raw detector temporal mean and its FFT
    y_det = frames.mean(axis=0, dtype=np.float64)
    y_det_mean = float(np.mean(y_det))
    Y_det = np.fft.rfft2(y_det - y_det_mean)

    # Globally aligned temporal mean and per-frame variance for noise floor estimate
    kx = np.fft.rfftfreq(nx)[None, :]
    ky = np.fft.fftfreq(ny)[:, None]
    Y_aligned = np.zeros_like(Y_det)
    P_sum = np.zeros(Y_det.shape, dtype=np.float64)
    M = np.zeros(Y_det.shape, dtype=np.complex128)
    for t in range(n_frames):
        ft = np.fft.rfft2(frames[t].astype(np.float64) - float(np.mean(frames[t], dtype=np.float64)))
        ph = 2.0 * np.pi * (kx * u[t, 0] + ky * u[t, 1])
        e_pos = np.exp(1j * ph)
        Y_aligned += ft * e_pos
        P_sum += np.abs(ft) ** 2
        M += np.conj(e_pos)  # exp(-2pi i k.u_t)

    Y_aligned /= float(n_frames)
    M /= float(n_frames)
    one_minus_M2 = np.maximum(0.0, 1.0 - np.abs(M) ** 2)

    # Unbiased per-frame noise power estimate
    S_aligned_pow = np.abs(Y_aligned * n_frames) ** 2
    N_frame = np.maximum(
        (n_frames * P_sum - S_aligned_pow) / max(1.0, float(n_frames * (n_frames - 1))),
        1e-12,
    )

    # Regularized solution for B(k) = (Y_det - M * Y_aligned) / (1 - |M|^2)
    num = Y_det - M * Y_aligned
    denom_reg = one_minus_M2 * one_minus_M2 + 0.05
    B_raw = (one_minus_M2 / denom_reg) * num

    # Noise variance of B_raw is approximately (N_frame / N) / (1 - |M|^2)
    noise_B = (N_frame / float(n_frames)) * (one_minus_M2 / (denom_reg ** 2) + 1.0)
    # Smooth local power of B_raw for stable Wiener shrinkage
    B_pow = np.abs(B_raw) ** 2
    # Empirical Wiener factor: only retain statistically significant fixed pattern
    shrink = np.maximum(0.0, 1.0 - (wiener_thresh * noise_B) / (B_pow + 1e-18))
    # Also zero DC
    shrink[0, 0] = 0.0
    B_hat = B_raw * shrink

    b_map = np.fft.irfft2(B_hat, s=(ny, nx)).astype(np.float32)
    if defect_mask is not None and np.any(defect_mask):
        b_map[defect_mask] = 0.0
    frame_std = float(np.std(frames[0], dtype=np.float64)) + 1e-12
    rel_rms = float(np.sqrt(np.mean(b_map.astype(np.float64) ** 2))) / frame_std
    return b_map, rel_rms


def extract_tile_spectra_cpu(
    frames: np.ndarray,
    geom: TileGeometry,
    k_max: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract cropped rfft2 tile spectra on CPU, shape (W, N, nky, nkx) complex64."""
    n_frames = frames.shape[0]
    th, tw = geom.tile_h, geom.tile_w
    ky_full = np.fft.fftfreq(th)
    kx_full = np.fft.rfftfreq(tw)
    ky_idx = np.nonzero(np.abs(ky_full) <= k_max)[0]
    kx_idx = np.nonzero(kx_full <= k_max)[0]

    n_tiles = len(geom.y0s)
    F_tiles = np.empty((n_tiles, n_frames, len(ky_idx), len(kx_idx)), dtype=np.complex64)
    win = geom.window

    for w_idx in range(n_tiles):
        y0 = int(geom.y0s[w_idx])
        x0 = int(geom.x0s[w_idx])
        patch = frames[:, y0 : y0 + th, x0 : x0 + tw]
        # Subtract per-(tile, frame) mean before Tukey apodization
        means = patch.mean(axis=(1, 2), keepdims=True, dtype=np.float64).astype(np.float32)
        windowed = (patch - means) * win[None, :, :]
        ft = np.fft.rfft2(windowed, axes=(-2, -1))
        F_tiles[w_idx] = ft[:, ky_idx, :][:, :, kx_idx].astype(np.complex64)

    return F_tiles, kx_full[kx_idx], ky_full[ky_idx]


def _finalize_fisher_weights(
    S_raw: np.ndarray,
    P_mean: np.ndarray,
    kx: np.ndarray,
    ky: np.ndarray,
    n_tiles: int,
    n_frames: int,
    geom: TileGeometry,
    pixel_size: float,
    dose_amp: np.ndarray,
    smooth_sigma: float = 1.0,
    se_thresh: float = 1.5,
    zero_stripe_axes: bool = True,
    radial_gate: str = "auto",
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Smooth, threshold, high-pass, and normalize S_raw and P_mean into calibrated W_eff.

    Args:
        zero_stripe_axes: zero kx=0 and ky=0 detector readout-stripe axes where
            fixed-pattern gain residuals concentrate (orthogonal to isotropic signal).
        radial_gate: 'on', 'off', or 'auto' (enabled for n_frames <= 10 to block
            pure-noise high-k bins from leaking past the per-bin threshold).
    """
    cache_key = (
        id(dose_amp),
        S_raw.shape,
        int(n_frames),
        int(geom.tile_h),
        int(geom.tile_w),
        round(float(pixel_size), 9),
        float(kx[0]),
        float(kx[-1]),
        float(ky[0]),
        float(ky[-1]),
    )
    # Entries keep the keyed object alive so its id() cannot be reused by
    # another movie's object while the entry exists; check identity on hit.
    hit = _FINALIZE_W_CACHE.get(cache_key)
    cached = hit[1] if hit is not None and hit[0] is dose_amp else None
    if cached is None:
        if float(dose_amp.min()) == 1.0 and float(dose_amp.max()) == 1.0:
            A_k = np.full(S_raw.shape, float(n_frames), dtype=np.float64)
            A2_minus_A4 = np.full(S_raw.shape, max(1e-12, float(n_frames * (n_frames - 1))), dtype=np.float64)
        else:
            a = np.asarray(dose_amp, dtype=np.float64)
            a2 = a * a
            A_k = np.sum(a2, axis=0)
            A2_minus_A4 = np.maximum(1e-12, A_k * A_k - np.sum(a2 * a2, axis=0))
        ky_order = np.argsort(ky)
        inv_order = np.argsort(ky_order)
        kx2d = kx[None, :]
        ky2d = ky[:, None]
        k_mag = np.hypot(kx2d, ky2d)
        k_hp = max(pixel_size / 500.0, 1.5 / float(min(geom.tile_h, geom.tile_w)))
        hp_mask = np.where(
            k_mag <= 0.5 * k_hp,
            0.0,
            np.where(
                k_mag >= 1.5 * k_hp,
                1.0,
                0.5 * (1.0 - np.cos(np.pi * (k_mag - 0.5 * k_hp) / k_hp)),
            ),
        )
        c_mult = np.ones(S_raw.shape, dtype=np.float64)
        c_mult[:, 0] = 0.5
        if abs(kx[-1] - 0.5) < 1e-9:
            c_mult[:, -1] = 0.5
        ix0 = int(np.argmin(np.abs(kx)))
        iy0 = int(np.argmin(np.abs(ky)))
        cached = (A_k, A2_minus_A4, ky_order, inv_order, k_mag, hp_mask, c_mult, ix0, iy0)
        if len(_FINALIZE_W_CACHE) >= 16:
            _FINALIZE_W_CACHE.clear()
        _FINALIZE_W_CACHE[cache_key] = (dose_amp, cached)
    else:
        A_k, A2_minus_A4, ky_order, inv_order, k_mag, hp_mask, c_mult, ix0, iy0 = cached

    N_raw = np.maximum(P_mean - (A_k / float(n_frames)) * np.maximum(S_raw, 0.0), 1e-12)

    if smooth_sigma > 0.0:
        from scipy.ndimage import gaussian_filter

        S_ord = gaussian_filter(S_raw[ky_order, :], sigma=smooth_sigma, mode="nearest")
        N_ord = gaussian_filter(N_raw[ky_order, :], sigma=smooth_sigma, mode="nearest")
        S_sm = S_ord[inv_order, :]
        N_sm = np.maximum(N_ord[inv_order, :], 1e-12)
        n_smooth = max(1.0, 4.0 * np.pi * smooth_sigma * smooth_sigma)
    else:
        S_sm = S_raw
        N_sm = N_raw
        n_smooth = 1.0

    w_eff_tiles = max(1.0, float(n_tiles) / max(1.0, geom.overlap_multiplicity))
    n_pairs_eff = np.maximum(1.0, 0.5 * A2_minus_A4)
    se_S = N_sm / np.sqrt(w_eff_tiles * n_pairs_eff * n_smooth)
    S_clean = np.maximum(0.0, S_sm - se_thresh * se_S)
    S_clean *= hp_mask

    ssnr = S_clean / N_sm
    W_lik = S_clean / (N_sm * (N_sm + A_k * S_clean))
    W_lik *= hp_mask

    W_eff = (W_lik * c_mult) / max(1.0, geom.overlap_multiplicity)

    if zero_stripe_axes:
        W_eff = W_eff.copy()
        W_eff[:, ix0] = 0.0
        W_eff[iy0, :] = 0.0

    use_rad = (radial_gate == "on") or (radial_gate == "auto" and n_frames <= 10)
    if use_rad:
        km = k_mag
        n_rbins = 24
        bins = np.linspace(0.0, float(km.max()) + 1e-6, n_rbins + 1)
        bi = np.clip(np.digitize(km, bins) - 1, 0, n_rbins - 1)
        offax = np.ones_like(km, dtype=bool)
        offax[:, ix0] = False
        offax[iy0, :] = False
        ok_rad = np.zeros_like(km, dtype=bool)
        for b_i in range(n_rbins):
            m = (bi == b_i) & offax
            if m.any() and float(np.median(S_raw[m])) > 0.0:
                ok_rad |= (bi == b_i)
        W_eff = np.where(ok_rad, W_eff, 0.0)

    return S_clean, N_sm, ssnr, W_eff


def compute_fisher_weights(
    F_tiles: np.ndarray,
    kx: np.ndarray,
    ky: np.ndarray,
    global_shifts: np.ndarray,
    geom: TileGeometry,
    pixel_size: float,
    dose_amp: np.ndarray,
    smooth_sigma: float = 1.0,
    se_thresh: float = 1.5,
    zero_stripe_axes: bool = True,
    radial_gate: str = "auto",
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute unbiased cross-frame S_cross(k), N(k), SSNR(k), and calibrated W_eff(k)."""
    n_tiles, n_frames, nky, nkx = F_tiles.shape
    u = np.asarray(global_shifts, dtype=np.float64)
    a = np.asarray(dose_amp, dtype=np.float64)
    A_k = np.sum(a * a, axis=0)
    A2_minus_A4 = np.maximum(1e-12, A_k * A_k - np.sum(a**4, axis=0))

    S_acc = np.zeros((nky, nkx), dtype=np.float64)
    P_acc = np.zeros((nky, nkx), dtype=np.float64)
    kx2d = kx[None, :]
    ky2d = ky[:, None]

    phases = np.empty((n_frames, nky, nkx), dtype=np.complex64)
    for t in range(n_frames):
        ph = 2.0 * np.pi * (kx2d * u[t, 0] + ky2d * u[t, 1])
        phases[t] = (a[t] * np.exp(1j * ph)).astype(np.complex64)

    for w_idx in range(n_tiles):
        Fw = F_tiles[w_idx]
        G = Fw * phases
        Z = np.sum(G, axis=0, dtype=np.complex128)
        P_w = np.sum(G.real * G.real + G.imag * G.imag, axis=0, dtype=np.float64)
        P_raw = np.sum(Fw.real * Fw.real + Fw.imag * Fw.imag, axis=0, dtype=np.float64)
        S_acc += (Z.real * Z.real + Z.imag * Z.imag - P_w) / A2_minus_A4
        P_acc += P_raw / float(n_frames)

    return _finalize_fisher_weights(
        S_raw=S_acc / float(n_tiles),
        P_mean=P_acc / float(n_tiles),
        kx=kx,
        ky=ky,
        n_tiles=n_tiles,
        n_frames=n_frames,
        geom=geom,
        pixel_size=pixel_size,
        dose_amp=dose_amp,
        smooth_sigma=smooth_sigma,
        se_thresh=se_thresh,
        zero_stripe_axes=zero_stripe_axes,
        radial_gate=radial_gate,
    )


def run_stage1(
    frames: Optional[np.ndarray],
    global_shifts: np.ndarray,
    pixel_size: float = 0.885,
    voltage: float = 300.0,
    dose_per_frame: float = 1.0,
    pre_exposure: float = 0.0,
    use_dose_envelope: bool = False,
    remove_fixed_pattern: bool = True,
    tile_size: Optional[int] = None,
    k_max: float = 0.25,
    zero_stripe_axes: bool = True,
    radial_gate: str = "auto",
    defect_mask: Optional[np.ndarray] = None,
    cuda_backend=None,
) -> Stage1Data:
    """Execute Stage 1: fixed-pattern removal, tile FFT+crop, and Fisher weights."""
    from .defects import compute_tile_valid_fraction

    if frames is not None:
        n_frames, ny, nx = frames.shape
    elif cuda_backend is not None:
        n_frames, ny, nx = cuda_backend.n_frames, cuda_backend.ny, cuda_backend.nx
    else:
        raise ValueError("Either frames or a resident cuda_backend must be provided")
    geom = build_tile_geometry(ny, nx, tile_size=tile_size)
    tile_valid_frac = compute_tile_valid_fraction(
        defect_mask, geom.y0s, geom.x0s, geom.tile_h, geom.tile_w
    )

    if remove_fixed_pattern:
        if cuda_backend is not None:
            b_map, fp_rel = cuda_backend.estimate_fixed_pattern(frames, global_shifts)
            if isinstance(defect_mask, np.ndarray) and np.any(defect_mask) and b_map is not None and b_map.shape == defect_mask.shape:
                b_map = b_map.copy()
                b_map[defect_mask] = 0.0
                if frames is not None:
                    frame_std = float(np.std(frames[0], dtype=np.float64)) + 1e-12
                    fp_rel = float(np.sqrt(np.mean(b_map.astype(np.float64) ** 2))) / frame_std
        else:
            b_map, fp_rel = estimate_fixed_pattern(
                frames, global_shifts, defect_mask=defect_mask
            )
        eff_bmap = b_map if fp_rel > 1e-4 else None
    else:
        b_map, fp_rel, eff_bmap = None, 0.0, None

    def _make_dose_amp(kx: np.ndarray, ky: np.ndarray) -> np.ndarray:
        da_key = (
            int(n_frames), len(ky), len(kx),
            bool(use_dose_envelope),
            round(float(pixel_size), 9),
            round(float(voltage), 6),
            round(float(dose_per_frame), 9),
            round(float(pre_exposure), 9),
            float(kx[-1]), float(ky[-1]),
        )
        da = _DOSE_AMP_CACHE.get(da_key)
        if da is None:
            if use_dose_envelope and dose_per_frame > 0.0:
                k_inv_ang = np.hypot(kx[None, :], ky[:, None]) / max(1e-6, float(pixel_size))
                doses_300 = equivalent_300kv_doses(
                    n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=True
                )
                da = np.ascontiguousarray(grant_grigorieff_amp(k_inv_ang, doses_300), dtype=np.float32)
            else:
                da = np.ones((n_frames, len(ky), len(kx)), dtype=np.float32)
            if len(_DOSE_AMP_CACHE) >= 16:
                _DOSE_AMP_CACHE.clear()
            _DOSE_AMP_CACHE[da_key] = da
        return da

    # Fast GPU-resident session path: zero 2.4 GB D2H copy + 2 ms GPU cross-power!
    if cuda_backend is not None and hasattr(cuda_backend, "stage1_tiles_and_power"):
        kx, ky, dose_amp, S_raw, P_mean = cuda_backend.stage1_tiles_and_power(
            geom=geom,
            k_max=k_max,
            dose_amp_fn=_make_dose_amp,
            global_shifts=global_shifts,
            b_map=eff_bmap,
        )
        F_tiles = np.empty((len(geom.y0s), n_frames, 0, 0), dtype=np.complex64)
        S_clean, N_sm, ssnr, W_eff = _finalize_fisher_weights(
            S_raw=S_raw,
            P_mean=P_mean,
            kx=kx,
            ky=ky,
            n_tiles=len(geom.y0s),
            n_frames=n_frames,
            geom=geom,
            pixel_size=pixel_size,
            dose_amp=dose_amp,
            zero_stripe_axes=zero_stripe_axes,
            radial_gate=radial_gate,
        )
    else:
        work_frames = frames - eff_bmap[None, :, :] if eff_bmap is not None else frames
        if cuda_backend is not None:
            F_tiles, kx, ky = cuda_backend.extract_tile_spectra(work_frames, geom, k_max)
        else:
            F_tiles, kx, ky = extract_tile_spectra_cpu(work_frames, geom, k_max)
        dose_amp = _make_dose_amp(kx, ky)
        S_clean, N_sm, ssnr, W_eff = compute_fisher_weights(
            F_tiles=F_tiles,
            kx=kx,
            ky=ky,
            global_shifts=global_shifts,
            geom=geom,
            pixel_size=pixel_size,
            dose_amp=dose_amp,
            zero_stripe_axes=zero_stripe_axes,
            radial_gate=radial_gate,
        )

    return Stage1Data(
        geometry=geom,
        F_tiles=F_tiles,
        kx=kx,
        ky=ky,
        dose_amp=dose_amp,
        S_cross=S_clean,
        N_pow=N_sm,
        ssnr=ssnr,
        W_eff=W_eff,
        fixed_pattern_rms_rel=fp_rel,
        fixed_pattern_map=b_map,
        tile_valid_frac=tile_valid_frac,
    )
