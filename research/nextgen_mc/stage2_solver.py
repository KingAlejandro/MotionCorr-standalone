"""Stage 2: Direct coupled Fourier-domain likelihood solver + Laplace uncertainty.

Optimizes the continuous low-rank relaxation-mode displacement field theta directly
on the exact marginal leave-one-out Fourier-domain log-likelihood:
  J(theta) = sum_{w, k} W_eff(k) (|Z_w(k)|^2 - sum_t rho_{w,t}^2 |g_{w,t}(k)|^2)
             - 0.5 * theta^T Lambda theta
using exact analytic Fourier gradients (O(N*K)), exact coupled Fisher Information
Hessian (Fisher scoring / damped Levenberg-Marquardt), MacKay Empirical Bayes
regularization, Huber tile-frame robustness, and Laplace B_mot uncertainty map.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
from scipy.linalg import cholesky, eigh, solve_triangular
from scipy.linalg.lapack import dpotrf, dpotri, dpotrs, dtrtri, dtrtrs

from .basis import DisplacementBasis
from .stage1_weights import Stage1Data

# Small caches for invariant per-batch prior blocks, dose_amp^2, and spatial bases
_PRIOR_CACHE: dict[tuple, tuple] = {}
_A2_CACHE: dict[tuple, tuple] = {}
_PHI_S_CACHE: dict[tuple, tuple] = {}
_BMOT_PHI_CACHE: dict[tuple, tuple] = {}


@dataclass
class Stage2Result:
    """Result of Stage 2 coupled direct Fourier likelihood optimization."""

    theta: np.ndarray  # (P,) float64 MAP displacement parameters (centroid gauge)
    Sigma_theta: np.ndarray  # (P, P) float64 Laplace posterior covariance (H_FI + Lambda)^-1
    H_fisher: np.ndarray  # (P, P) float64 exact Fisher Information matrix
    Lambda: np.ndarray  # (P, P) float64 final Gaussian prior precision matrix
    alpha_local: float  # Empirical Bayes local prior precision
    rho_wt: np.ndarray  # (W, N) float64 final Huber IRLS tile-frame weights
    n_iters: int
    final_obj: float
    grad_norm: float
    b_mot_grid: np.ndarray  # (Gy, Gx) float32 motion-uncertainty Debye-Waller B_mot(r) [A^2]
    b_mot_mean: float
    b_mot_max: float
    converged: bool = False
    stop_reason: str = "max_iters"
    final_step_px: float = 0.0


def eval_likelihood_and_grad_cpu(
    F_tiles: np.ndarray,
    kx: np.ndarray,
    ky: np.ndarray,
    dose_amp: np.ndarray,
    W_eff: np.ndarray,
    u_wt: np.ndarray,
    rho_wt: np.ndarray,
) -> Tuple[float, np.ndarray, np.ndarray]:
    """Exact fp64 CPU reference oracle for J_data, dJ_data/du_{w,t}, and tile-frame scores.

    Args:
        F_tiles: (W, N, nky, nkx) complex64/complex128 cropped tile spectra.
        kx: (nkx,) float64 cycles/px.
        ky: (nky,) float64 cycles/px.
        dose_amp: (N, nky, nkx) float32/float64 radiation amplitude envelope a_t(k).
        W_eff: (nky, nkx) float64 calibrated Fisher weight c(k)*W_lik(k)/eta_ov.
        u_wt: (W, N, 2) float64 forward displacement at each (tile, frame).
        rho_wt: (W, N) float64 Huber IRLS weights in (0, 1].

    Returns:
        obj: scalar float64 data log-likelihood J_data.
        grad_u: (W, N, 2) float64 exact analytic gradient dJ_data / du_{w,t}.
        scores_wt: (W, N) float64 per-(tile, frame) leave-one-out alignment score.
    """
    n_tiles, n_frames, nky, nkx = F_tiles.shape
    kx2d = kx[None, :]
    ky2d = ky[:, None]
    W_kx = -4.0 * np.pi * W_eff * kx2d
    W_ky = -4.0 * np.pi * W_eff * ky2d
    a = dose_amp.astype(np.float64, copy=False)

    obj = 0.0
    grad_u = np.zeros((n_tiles, n_frames, 2), dtype=np.float64)
    scores_wt = np.zeros((n_tiles, n_frames), dtype=np.float64)

    for w in range(n_tiles):
        Fw = F_tiles[w].astype(np.complex128)
        uw = u_wt[w]  # (N, 2)
        rw = rho_wt[w]  # (N,)

        # Shifted weighted spectra g_{w,t}(k) = rho_{w,t} * a_t(k) * F_{w,t}(k) * exp(+2pi i k.u)
        phase = 2.0 * np.pi * (
            uw[:, 0, None, None] * kx2d[None, :, :]
            + uw[:, 1, None, None] * ky2d[None, :, :]
        )
        G = Fw * (rw[:, None, None] * a) * np.exp(1j * phase)
        Z = np.sum(G, axis=0)  # (nky, nkx)
        Z_abs2 = Z.real * Z.real + Z.imag * Z.imag
        G_abs2 = np.sum(G.real * G.real + G.imag * G.imag, axis=0)
        obj += float(np.sum(W_eff * (Z_abs2 - G_abs2)))

        Z_conj = np.conj(Z)
        for t in range(n_frames):
            prod = G[t] * Z_conj  # Note: Im(G_t Z*) == Im(G_t Z_{-t}*) identically
            im = prod.imag
            grad_u[w, t, 0] = float(np.sum(W_kx * im))
            grad_u[w, t, 1] = float(np.sum(W_ky * im))
            # Leave-one-out score Re(G_t Z_{-t}*) = Re(G_t Z*) - |G_t|^2
            g2 = G[t].real * G[t].real + G[t].imag * G[t].imag
            scores_wt[w, t] = float(np.sum(W_eff * (prod.real - g2)))

    return obj, grad_u, scores_wt


def _compute_K_blocks(
    n_frames: int,
    kx: np.ndarray,
    ky: np.ndarray,
    dose_amp: np.ndarray,
    S_cross: np.ndarray,
    W_eff: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute (N, N) temporal Fisher blocks K_xx, K_xy, K_yy (independent of rho_wt)."""
    kx2d = kx[None, :]
    ky2d = ky[:, None]
    base_w = 8.0 * (np.pi**2) * W_eff * S_cross  # (nky, nkx)
    bw_flat = base_w.ravel()
    act = np.nonzero(bw_flat != 0.0)[0]
    if act.size == 0:
        z = np.zeros((n_frames, n_frames), dtype=np.float64)
        return z, z.copy(), z.copy()

    kx_f = np.broadcast_to(kx2d, base_w.shape).ravel()[act]
    ky_f = np.broadcast_to(ky2d, base_w.shape).ravel()[act]
    bw_a = bw_flat[act]
    k_xx = bw_a * kx_f * kx_f
    k_xy = bw_a * kx_f * ky_f
    k_yy = bw_a * ky_f * ky_f

    # Fast path when dose_amp is identically 1.0
    if float(dose_amp.min()) == 1.0 and float(dose_amp.max()) == 1.0:
        K_xx = np.full((n_frames, n_frames), float(np.sum(k_xx)), dtype=np.float64)
        K_xy = np.full((n_frames, n_frames), float(np.sum(k_xy)), dtype=np.float64)
        K_yy = np.full((n_frames, n_frames), float(np.sum(k_yy)), dtype=np.float64)
    else:
        a2_key = (id(dose_amp), dose_amp.shape)
        # Entry holds dose_amp so its id() cannot be reused while cached.
        hit = _A2_CACHE.get(a2_key)
        a2_full = hit[1] if hit is not None and hit[0] is dose_amp else None
        if a2_full is None:
            a2_full = (dose_amp.astype(np.float64) ** 2).reshape(n_frames, -1)
            if len(_A2_CACHE) >= 8:
                _A2_CACHE.clear()
            _A2_CACHE[a2_key] = (dose_amp, a2_full)
        a2 = a2_full[:, act]
        K_xx = (a2 * k_xx[None, :]) @ a2.T  # (N, N)
        K_xy = (a2 * k_xy[None, :]) @ a2.T
        K_yy = (a2 * k_yy[None, :]) @ a2.T
    return K_xx, K_xy, K_yy


def _prior_blocks(basis, lambda_global_accel, local_ridge, local_bend):
    """Cached unit local and global prior precision blocks for one basis."""
    na = basis.n_axis
    ng = basis.n_global_axis
    nl = basis.n_local_axis
    prior_key = (id(basis), float(lambda_global_accel), float(local_ridge), float(local_bend))
    # Entries keep the keyed object alive so its id() cannot be reused by
    # another movie's object while the entry exists; check identity on hit.
    hit = _PRIOR_CACHE.get(prior_key)
    if hit is not None and hit[0] is basis:
        return hit[1]
    Lambda_glob = basis.build_prior_precision(
        lambda_global_accel=lambda_global_accel,
        alpha_local=0.0,
        local_ridge=local_ridge,
        local_bend=local_bend,
    )
    Lambda_unit_full = basis.build_prior_precision(
        lambda_global_accel=0.0,
        alpha_local=1.0,
        local_ridge=local_ridge,
        local_bend=local_bend,
    )
    glob_idx = np.r_[np.arange(0, ng), np.arange(na, na + ng)]
    loc_idx = np.r_[np.arange(ng, na), np.arange(na + ng, 2 * na)]
    L0_loc = Lambda_unit_full[np.ix_(loc_idx, loc_idx)]
    R_loc_axis = None
    if nl > 0:
        try:
            R_loc_axis = np.asfortranarray(cholesky(L0_loc[:nl, :nl], lower=False))
        except np.linalg.LinAlgError:
            R_loc_axis = None
    blocks = (Lambda_glob, Lambda_unit_full, glob_idx, loc_idx, L0_loc, R_loc_axis)
    if len(_PRIOR_CACHE) >= 16:
        _PRIOR_CACHE.clear()
    _PRIOR_CACHE[prior_key] = (basis, blocks)
    return blocks


def build_fisher_hessian(
    basis: DisplacementBasis,
    Phi_s: np.ndarray,
    kx: np.ndarray,
    ky: np.ndarray,
    dose_amp: np.ndarray,
    S_cross: np.ndarray,
    W_eff: np.ndarray,
    rho_wt: np.ndarray,
    precomputed_K: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]] = None,
) -> np.ndarray:
    """Compute the exact (P, P) coupled Fisher Information Matrix H_FI in fp64.

    Includes all cross-frame couplings (t != s) from the marginal Fourier
    log-likelihood:
      F_{ab, t, s}^{(w)} = delta_{ts} r_{w,t} sum_q r_{w,q} K_{ab, t, q}
                           - r_{w,t} r_{w,s} K_{ab, t, s}
    where K_{ab, t, s} = 8 pi^2 sum_k W_eff(k) S_cross(k) k_a k_b a_t(k)^2 a_s(k)^2.
    """
    n_tiles = Phi_s.shape[0]
    n_frames = basis.n_frames
    na = basis.n_axis

    if precomputed_K is not None:
        K_xx, K_xy, K_yy = precomputed_K
    else:
        K_xx, K_xy, K_yy = _compute_K_blocks(n_frames, kx, ky, dose_amp, S_cross, W_eff)

    # Single-axis basis design matrices A[w, t, i] of shape (W, N, na)
    # Build efficiently: global part is identical for all w; local part is Phi_s[w, m] * Psi[t, r]
    ng = basis.n_global_axis
    Q = basis.Q_global  # (N, ng)
    Psi = basis.Psi  # (N, Rt)

    # Fast factored assembly: per-tile base weight bw[w] = rho_wt[w, 0] (when uniform in t)
    # is absorbed into the Kronecker spatial Gram matrix; only tiles whose frame weights
    # vary across time (Huber outliers) run the exact per-tile delta loop.
    bw = np.median(rho_wt, axis=1)
    bw2 = bw * bw
    bw2_sum = float(np.sum(bw2))
    outlier_tiles = np.nonzero(np.any(rho_wt != bw[:, None], axis=1))[0]

    def _block_from_K(K_mat: np.ndarray) -> np.ndarray:
        F1 = np.diag(K_mat.sum(axis=1)) - K_mat  # (N, N) exact PSD
        H_gg = bw2_sum * (Q.T @ F1 @ Q)
        s_sum = bw2 @ Phi_s  # (Ms,)
        QFP1 = Q.T @ F1 @ Psi  # (ng, Rt)
        H_gl = np.einsum("m,gr->gmr", s_sum, QFP1).reshape(ng, -1)
        S_gram = (Phi_s * bw2[:, None]).T @ Phi_s  # (Ms, Ms)
        PFP1 = Psi.T @ F1 @ Psi  # (Rt, Rt)
        H_ll = (S_gram[:, None, :, None] * PFP1[None, :, None, :]).reshape(
            S_gram.shape[0] * PFP1.shape[0], S_gram.shape[1] * PFP1.shape[1]
        )

        if outlier_tiles.size > 0:
            r_out = rho_wt[outlier_tiles]  # (M, N)
            phi_out = Phi_s[outlier_tiles]  # (M, Ms)
            bw2_out = bw2[outlier_tiles]  # (M,)
            for i in range(outlier_tiles.size):
                rw = r_out[i]
                phi_w = phi_out[i]
                d_w = rw * (K_mat @ rw)
                dF = -(rw[:, None] * K_mat * rw[None, :]) - bw2_out[i] * F1
                dF.flat[:: n_frames + 1] += d_w
                H_gg += Q.T @ dF @ Q
                QFP_d = Q.T @ dF @ Psi
                H_gl += (phi_w[None, :, None] * QFP_d[:, None, :]).reshape(ng, -1)
                PFP_d = Psi.T @ dF @ Psi
                oo = np.outer(phi_w, phi_w)
                H_ll += (oo[:, None, :, None] * PFP_d[None, :, None, :]).reshape(
                    H_ll.shape
                )

        H_blk = np.empty((na, na), dtype=np.float64)
        H_blk[:ng, :ng] = H_gg
        H_blk[:ng, ng:] = H_gl
        H_blk[ng:, :ng] = H_gl.T
        H_blk[ng:, ng:] = H_ll
        return H_blk

    H_xx = _block_from_K(K_xx)
    H_xy = _block_from_K(K_xy)
    H_yy = _block_from_K(K_yy)

    H = np.empty((2 * na, 2 * na), dtype=np.float64)
    H[:na, :na] = H_xx
    H[:na, na:] = H_xy
    H[na:, :na] = H_xy.T
    H[na:, na:] = H_yy
    H = 0.5 * (H + H.T)
    return H


def _project_grad_to_theta(
    basis: DisplacementBasis,
    Phi_s: np.ndarray,
    grad_u: np.ndarray,
) -> np.ndarray:
    """Chain rule: map per-(tile, frame) gradient (W, N, 2) to theta gradient (P,)."""
    ng = basis.n_global_axis
    na = basis.n_axis
    Q = basis.Q_global  # (N, ng)
    Psi = basis.Psi  # (N, Rt)

    grad_theta = np.empty(basis.n_params, dtype=np.float64)
    for axis, offset in ((0, 0), (1, na)):
        g_wt = grad_u[:, :, axis]  # (W, N)
        # Global: sum_w g_{w,t} projected onto Q_global
        grad_theta[offset : offset + ng] = Q.T @ g_wt.sum(axis=0)
        # Local: Phi_s^T @ g_wt @ Psi -> (Ms, Rt) flattened row-major
        grad_theta[offset + ng : offset + na] = (Phi_s.T @ g_wt @ Psi).ravel()
    return grad_theta


def _compute_huber_weights(scores_wt: np.ndarray, z_thresh: float = 3.5) -> np.ndarray:
    """Compute robust per-(tile, frame) Huber IRLS weights from leave-one-out scores.

    Only downweights severe negative outliers (e.g., corrupted tiles/frames with
    gold beads, ice contamination, or unmasked defects), preserving weight 1.0
    on all normal tiles.
    """
    n_tiles, n_frames = scores_wt.shape
    if n_tiles < 9:
        return np.ones_like(scores_wt, dtype=np.float64)

    med = np.median(scores_wt, axis=0)  # (N,)
    mad = np.median(np.abs(scores_wt - med[None, :]), axis=0)  # (N,)
    sigma = 1.4826 * mad
    valid = sigma > 1e-12
    rho = np.ones_like(scores_wt, dtype=np.float64)
    if np.any(valid):
        z_neg = np.maximum(0.0, (med[None, valid] - scores_wt[:, valid]) / sigma[None, valid])
        rho[:, valid] = np.where(
            z_neg <= z_thresh,
            1.0,
            np.maximum(0.15, z_thresh / np.maximum(z_neg, 1e-12)),
        )
    return rho


def compute_b_mot_map(
    basis: DisplacementBasis,
    Sigma_theta: np.ndarray,
    pixel_size: float,
    grid_n: int = 33,
) -> Tuple[np.ndarray, float, float]:
    """Compute motion-uncertainty Debye-Waller map B_mot(r) [A^2] on a spatial grid.

    B_mot(r) = 4 pi^2 * trace(bar_Sigma_u(r)) * apix^2,
    where bar_Sigma_u(r) = sum_t w_t Sigma_u(r, t) is the dose-weighted mean
    2x2 displacement posterior covariance in centroid gauge.
    """
    bmot_key = (id(basis), int(grid_n))
    # Entry holds basis so its id() cannot be reused while cached.
    hit = _BMOT_PHI_CACHE.get(bmot_key)
    Phi_s = hit[1] if hit is not None and hit[0] is basis else None
    if Phi_s is None:
        xs = np.linspace(0.0, basis.nx - 1.0, grid_n)
        ys = np.linspace(0.0, basis.ny - 1.0, grid_n)
        xx, yy = np.meshgrid(xs, ys, indexing="xy")
        Phi_s = basis.eval_spatial(xx.ravel(), yy.ravel())  # (G*G, Ms)
        if len(_BMOT_PHI_CACHE) >= 16:
            _BMOT_PHI_CACHE.clear()
        _BMOT_PHI_CACHE[bmot_key] = (basis, Phi_s)
    na = basis.n_axis
    ng = basis.n_global_axis
    Ms = basis.n_spatial
    Rt = basis.n_temporal
    w = basis.gauge_weights  # (N,)
    Q = basis.Q_global
    P = basis.Psi

    # Exact linear trace sum over axes (xx + yy) and dose-weighted frames w_t:
    S_tr = Sigma_theta[:na, :na] + Sigma_theta[na:, na:]
    S_gg = S_tr[:ng, :ng]
    S_gl = S_tr[:ng, ng:]
    S_lg = S_tr[ng:, :ng]
    S_ll = S_tr[ng:, ng:].reshape(Ms, Rt, Ms, Rt)

    # Global scalar: sum_t w_t (q_t^T S_gg q_t)
    c_gg = float(np.sum(w * np.sum((Q @ S_gg) * Q, axis=1)))
    # Cross linear in Phi_s: sum_t w_t * (q_t^T S_gl + (S_lg q_t)^T) (Phi_s (x) p_t)
    Q_Sgl = (Q @ S_gl).reshape(basis.n_frames, Ms, Rt)
    Slg_Q = (S_lg @ Q.T).reshape(Ms, Rt, basis.n_frames)
    v_cross = np.sum(w[:, None] * (np.sum(Q_Sgl * P[:, None, :], axis=2) + np.sum(Slg_Q * P.T[None, :, :], axis=1).T), axis=0)
    c_cross = Phi_s @ v_cross
    # Local quadratic: Phi_s @ (sum_t w_t M_ll[t]) @ Phi_s^T
    # Note: sum_t w_t P[t, r] P[t, q] = (P^T diag(w) P)_{r, q} == I_{Rt} (orthonormal!),
    # compute explicitly via G_t = (P * w[:, None]).T @ P for full generality.
    G_t = (P * w[:, None]).T @ P  # (Rt, Rt)
    M_avg = np.einsum("mrnq,rq->mn", S_ll, G_t)  # (Ms, Ms)
    c_ll = np.sum((Phi_s @ M_avg) * Phi_s, axis=1)

    mean_tr_px2 = c_gg + c_cross + c_ll
    b_mot = (4.0 * (np.pi**2) * (float(pixel_size) ** 2) * mean_tr_px2).reshape(
        grid_n, grid_n
    )
    b_mot = np.maximum(0.0, b_mot).astype(np.float32)
    return b_mot, float(np.mean(b_mot)), float(np.max(b_mot))


def run_stage2_solver(
    stage1: Stage1Data,
    basis: DisplacementBasis,
    init_global_shifts: np.ndarray,
    pixel_size: float = 0.885,
    max_iters: int = 80,
    max_iters_per_outer: int = 32,
    tol_step_px: float = 1e-4,
    tol_rel_obj: float = 1e-7,
    lambda_global_accel: float = 0.02,
    alpha_local_init: float = 1.0,
    alpha_local_bounds: Tuple[float, float] = (0.02, 5000.0),
    local_ridge: float = 0.15,
    local_bend: float = 0.05,
    use_empirical_bayes: bool = True,
    use_huber_irls: bool = True,
    eb_outer_rounds: int = 3,
    cuda_backend=None,
) -> Stage2Result:
    """Solve the coupled direct Fourier likelihood problem for theta and Sigma_theta."""
    geom = stage1.geometry
    phi_key = (id(basis), id(geom))
    # Entry holds (basis, geom) so their ids cannot be reused while cached.
    phi_hit = _PHI_S_CACHE.get(phi_key)
    if phi_hit is not None and phi_hit[0] is basis and phi_hit[1] is geom:
        Phi_s = phi_hit[2]
    else:
        Phi_s = basis.eval_spatial(geom.centers_x, geom.centers_y)  # (W, Ms)
        if len(_PHI_S_CACHE) >= 16:
            _PHI_S_CACHE.clear()
        _PHI_S_CACHE[phi_key] = (basis, geom, Phi_s)
    n_tiles = len(geom.centers_x)
    n_frames = basis.n_frames

    # Pack Stage 0 global shifts as initial theta (local = 0)
    theta = basis.pack_global_only(init_global_shifts)
    if stage1.tile_valid_frac is not None:
        base_tile_w = np.asarray(stage1.tile_valid_frac, dtype=np.float64)
    else:
        base_tile_w = np.ones(n_tiles, dtype=np.float64)
    rho_wt = np.repeat(base_tile_w[:, None], n_frames, axis=1)
    alpha_local = float(alpha_local_init)

    # Upload cropped tile spectra to GPU once if CUDA backend is active
    gpu_ctx = None
    use_gpu_theta = False
    if cuda_backend is not None:
        gpu_ctx = cuda_backend.create_stage2_context(
            stage1.F_tiles, stage1.kx, stage1.ky, stage1.dose_amp, stage1.W_eff
        )
        if hasattr(cuda_backend, "stage2_eval_theta"):
            cuda_backend.stage2_set_basis(basis.Q_global, basis.Psi, Phi_s)
            cuda_backend.stage2_set_rho(rho_wt)
            use_gpu_theta = True

    def eval_data(theta_cur: np.ndarray, rho_cur: np.ndarray, need_scores: bool = False):
        if use_gpu_theta:
            return cuda_backend.stage2_eval_theta(theta_cur, need_scores=need_scores)
        u_wt = basis.eval_field_with_phi(
            theta_cur, Phi_s, gauge="centroid"
        ).transpose(1, 0, 2)  # (W, N, 2)
        if gpu_ctx is not None:
            obj, grad_u, scores = cuda_backend.eval_stage2(gpu_ctx, u_wt, rho_cur)
        else:
            obj, grad_u, scores = eval_likelihood_and_grad_cpu(
                stage1.F_tiles,
                stage1.kx,
                stage1.ky,
                stage1.dose_amp,
                stage1.W_eff,
                u_wt,
                rho_cur,
            )
        grad_theta = _project_grad_to_theta(basis, Phi_s, grad_u)
        return obj, grad_theta, scores

    # Precompute & cache unit local & global prior precision blocks (for MacKay Empirical Bayes)
    na = basis.n_axis
    ng = basis.n_global_axis
    nl = basis.n_local_axis
    Lambda_glob, Lambda_unit_full, glob_idx, loc_idx, L0_loc, R_loc_axis = _prior_blocks(
        basis, lambda_global_accel, local_ridge, local_bend
    )

    total_iters = 0
    final_obj = 0.0
    grad_norm = 0.0
    K_blocks = _compute_K_blocks(
        n_frames, stage1.kx, stage1.ky, stage1.dose_amp, stage1.S_cross, stage1.W_eff
    )
    H_fi = build_fisher_hessian(
        basis,
        Phi_s,
        stage1.kx,
        stage1.ky,
        stage1.dose_amp,
        stage1.S_cross,
        stage1.W_eff,
        rho_wt,
        precomputed_K=K_blocks,
    )
    Lambda = Lambda_glob + alpha_local * Lambda_unit_full

    try:
        n_outer = eb_outer_rounds if (use_empirical_bayes or use_huber_irls) else 1
        scores_wt = np.zeros((n_tiles, n_frames), dtype=np.float64)
        converged = False
        stop_reason = "max_iters"
        final_step_px = float("inf")
        obj_data_cur = 0.0
        g_data_cur_cached: Optional[np.ndarray] = None
        gpu_z_at_theta = False
        rho_ver = 0
        last_L_H_solve: Optional[np.ndarray] = None
        last_L_alpha: Optional[float] = None
        last_L_rho_ver = -1

        for outer in range(n_outer):
            Lambda = Lambda_glob + alpha_local * Lambda_unit_full
            rho_changed = False
            need_eval_init = (outer == 0) or (g_data_cur_cached is None)
            if outer > 0 and use_huber_irls:
                rho_prev = rho_wt
                rho_new = _compute_huber_weights(scores_wt) * base_tile_w[:, None]
                if not np.array_equal(rho_new, rho_prev):
                    rho_wt = rho_new
                    rho_changed = bool(np.max(np.abs(rho_wt - rho_prev)) > 1e-3)
                    rho_ver += 1
                    gpu_z_at_theta = False
                    need_eval_init = True
                    if use_gpu_theta:
                        cuda_backend.stage2_set_rho(rho_wt)
                    H_fi = build_fisher_hessian(
                        basis,
                        Phi_s,
                        stage1.kx,
                        stage1.ky,
                        stage1.dose_amp,
                        stage1.S_cross,
                        stage1.W_eff,
                        rho_wt,
                        precomputed_K=K_blocks,
                    )

            H_total = H_fi + Lambda
            # Slight diagonal floor for numerical stability on zero-signal edge cases
            diag_floor = max(1e-8, 1e-10 * float(np.trace(H_total)) / max(1, basis.n_params))
            H_solve = np.asfortranarray(H_total)
            H_solve.flat[:: basis.n_params + 1] += diag_floor
            L_H_solve, info_h = dpotrf(H_solve, lower=1, overwrite_a=0)
            if info_h != 0:
                L_H_solve = None
            else:
                last_L_H_solve = L_H_solve
                last_L_alpha = alpha_local
                last_L_rho_ver = rho_ver

            if need_eval_init:
                obj_data, g_data, scores_wt = eval_data(theta, rho_wt)
                obj_data_cur = obj_data
                g_data_cur_cached = g_data
                if use_gpu_theta:
                    gpu_z_at_theta = True
            else:
                obj_data = obj_data_cur
                g_data = g_data_cur_cached
            L_th = Lambda @ theta
            obj = obj_data - 0.5 * float(theta @ L_th)
            grad = g_data - L_th

            damping = 0.0
            inner_converged = False
            inner_reason = "max_iters"
            have_scores = not use_gpu_theta
            iters_budget = min(int(max_iters_per_outer), max(1, int(max_iters) - total_iters))
            for it in range(iters_budget):
                grad_norm = float(np.linalg.norm(grad))
                if grad_norm < 1e-9:
                    inner_converged = True
                    inner_reason = "grad_tol"
                    final_step_px = 0.0
                    break
                if damping == 0.0 and L_H_solve is not None:
                    step, info_s = dpotrs(L_H_solve, grad, lower=1, overwrite_b=0)
                    if info_s != 0:
                        step = np.linalg.lstsq(H_solve, grad, rcond=None)[0]
                else:
                    H_cur = H_solve if damping == 0.0 else (H_solve + damping * np.eye(basis.n_params))
                    try:
                        step = np.linalg.solve(H_cur, grad)
                    except np.linalg.LinAlgError:
                        step = np.linalg.lstsq(H_cur, grad, rcond=None)[0]

                # Guard against huge single-step jumps outside the Fourier phase basin
                tgx_s, tlx_s, tgy_s, tly_s = basis.unpack(step)
                ux_s = (basis.Q_global @ tgx_s)[:, None] + (
                    basis.Psi @ tlx_s.reshape(basis.n_spatial, basis.n_temporal).T
                ) @ Phi_s.T
                uy_s = (basis.Q_global @ tgy_s)[:, None] + (
                    basis.Psi @ tly_s.reshape(basis.n_spatial, basis.n_temporal).T
                ) @ Phi_s.T
                max_u_step = float(np.sqrt(np.max(ux_s * ux_s + uy_s * uy_s)))
                if max_u_step > 2.5:
                    step *= 2.5 / max_u_step
                    max_u_step = 2.5

                # Backtracking line search on exact objective J(theta)
                # Precompute L_step = Lambda @ step ONCE per iteration instead of per trial!
                L_step = Lambda @ step
                accepted = False
                ls_alpha = 1.0
                obj_prev = obj
                for _ in range(8):
                    theta_try = theta + ls_alpha * step
                    L_th_try = L_th + ls_alpha * L_step
                    if use_gpu_theta:
                        gpu_z_at_theta = False
                        od_try = cuda_backend.stage2_eval_obj_theta(theta_try)
                        obj_try = od_try - 0.5 * float(theta_try @ L_th_try)
                        if obj_try >= obj - 1e-9:
                            step_px_try = ls_alpha * max_u_step
                            rel_dobj_try = abs(obj_try - obj_prev) / max(1.0, abs(obj_prev))
                            is_last_iter = (
                                (it == iters_budget - 1)
                                or (step_px_try < tol_step_px)
                                or (it >= 1 and rel_dobj_try < tol_rel_obj and step_px_try < 2e-2)
                            )
                            want_sc = bool(is_last_iter and outer < n_outer - 1 and use_huber_irls)
                            gd_try, sc_try = cuda_backend.stage2_finish_grad_theta(need_scores=want_sc)
                            theta = theta_try
                            L_th = L_th_try
                            obj = obj_try
                            obj_data_cur = od_try
                            g_data_cur_cached = gd_try
                            grad = gd_try - L_th
                            gpu_z_at_theta = True
                            if want_sc and sc_try is not None:
                                scores_wt = sc_try
                                have_scores = True
                            accepted = True
                            damping = max(0.0, damping * 0.25)
                            total_iters += 1
                            break
                    else:
                        od_try, gd_try, sc_try = eval_data(theta_try, rho_wt)
                        obj_try = od_try - 0.5 * float(theta_try @ L_th_try)
                        if obj_try >= obj - 1e-9:
                            theta = theta_try
                            L_th = L_th_try
                            obj = obj_try
                            obj_data_cur = od_try
                            g_data_cur_cached = gd_try
                            grad = gd_try - L_th
                            scores_wt = sc_try
                            have_scores = True
                            accepted = True
                            damping = max(0.0, damping * 0.25)
                            total_iters += 1
                            break
                    ls_alpha *= 0.5

                if not accepted:
                    # Increase LM damping and retry
                    damping = max(1.0, damping * 10.0) if damping > 0 else max(1.0, 0.01 * float(np.mean(np.diag(H_solve))))
                    if damping > 1e8:
                        inner_converged = False
                        inner_reason = "stalled"
                        break
                    continue

                step_px = ls_alpha * max_u_step
                final_step_px = step_px
                rel_dobj = abs(obj - obj_prev) / max(1.0, abs(obj_prev))
                if step_px < tol_step_px:
                    inner_converged = True
                    inner_reason = "step_tol"
                    break
                if it >= 1 and rel_dobj < tol_rel_obj and step_px < 2e-2:
                    inner_converged = True
                    inner_reason = "rel_obj_tol"
                    break

            final_obj = obj
            grad_norm = float(np.linalg.norm(grad))
            converged = inner_converged
            stop_reason = inner_reason

            if outer < n_outer - 1 and use_huber_irls and use_gpu_theta and not have_scores:
                # Fetch exact leave-one-out scores at converged outer MAP for Huber IRLS
                if gpu_z_at_theta:
                    _, scores_wt = cuda_backend.stage2_finish_grad_theta(need_scores=True)
                else:
                    _, _, scores_wt = eval_data(theta, rho_wt, need_scores=True)
                    gpu_z_at_theta = True

            # Converged MacKay Empirical Bayes fixed-point update for alpha_local
            alpha_changed = False
            if use_empirical_bayes and outer < n_outer - 1 and len(loc_idx) > 0:
                alpha_prev = alpha_local
                g_data_cur = grad + (Lambda @ theta)
                rhs_lin = H_fi @ theta + g_data_cur
                alpha_eb = alpha_local
                used_fast_eb = False
                if R_loc_axis is not None:
                    try:
                        A_mat = H_fi + Lambda_glob + diag_floor * np.eye(basis.n_params)
                        A_gg = np.asfortranarray(A_mat[np.ix_(glob_idx, glob_idx)])
                        A_gl = np.asfortranarray(A_mat[np.ix_(glob_idx, loc_idx)])
                        A_ll = A_mat[np.ix_(loc_idx, loc_idx)]
                        L_gg, info_gg = dpotrf(A_gg, lower=1, overwrite_a=1)
                        if info_gg != 0:
                            raise np.linalg.LinAlgError("dpotrf A_gg failed")
                        sol_gl, _ = dpotrs(L_gg, A_gl, lower=1, overwrite_b=0)
                        S_loc = A_ll - A_gl.T @ sol_gl
                        S_loc = 0.5 * (S_loc + S_loc.T)
                        sol_rg, _ = dpotrs(L_gg, rhs_lin[glob_idx], lower=1, overwrite_b=0)
                        r_loc = rhs_lin[loc_idx] - A_gl.T @ sol_rg
                        # Block-diagonal whitening: R_loc = block_diag(R_loc_axis, R_loc_axis)
                        W_m = np.empty_like(S_loc)
                        W_m[:nl, :] = dtrtrs(R_loc_axis, np.asfortranarray(S_loc[:nl, :]), lower=0, trans=1, overwrite_b=1)[0]
                        W_m[nl:, :] = dtrtrs(R_loc_axis, np.asfortranarray(S_loc[nl:, :]), lower=0, trans=1, overwrite_b=1)[0]
                        M_loc = np.empty_like(S_loc)
                        M_loc[:nl, :] = dtrtrs(R_loc_axis, np.asfortranarray(W_m[:, :nl].T), lower=0, trans=1, overwrite_b=1)[0]
                        M_loc[nl:, :] = dtrtrs(R_loc_axis, np.asfortranarray(W_m[:, nl:].T), lower=0, trans=1, overwrite_b=1)[0]
                        M_loc = 0.5 * (M_loc + M_loc.T)
                        r_tilde = np.empty_like(r_loc)
                        r_tilde[:nl] = dtrtrs(R_loc_axis, r_loc[:nl], lower=0, trans=1, overwrite_b=0)[0]
                        r_tilde[nl:] = dtrtrs(R_loc_axis, r_loc[nl:], lower=0, trans=1, overwrite_b=0)[0]
                        # Exact MacKay fixed-point via F-order dpotrf + dtrtri (zero upper tri once)
                        n_loc = len(loc_idx)
                        diag_idx = np.arange(n_loc)
                        M_f = np.asfortranarray(np.tril(M_loc))
                        for _ in range(8):
                            M_a = M_f.copy(order="F")
                            M_a[diag_idx, diag_idx] += alpha_eb
                            L_a, info = dpotrf(M_a, lower=1, overwrite_a=1)
                            if info != 0:
                                raise np.linalg.LinAlgError("dpotrf failed")
                            y_vec, _ = dtrtrs(L_a, r_tilde, lower=1, trans=0, overwrite_b=0)
                            x_vec, _ = dtrtrs(L_a, y_vec, lower=1, trans=1, overwrite_b=1)
                            inv_L, info = dtrtri(L_a, lower=1, overwrite_c=1)
                            if info != 0:
                                raise np.linalg.LinAlgError("dtrtri failed")
                            tr_inv = float(np.einsum("ij,ij->", inv_L, inv_L))
                            gamma_eff = float(n_loc - alpha_eb * tr_inv)
                            quad = float(x_vec @ x_vec)
                            if gamma_eff > 1e-3:
                                alpha_next = float(
                                    np.clip(
                                        gamma_eff / max(quad, 1e-12),
                                        alpha_local_bounds[0],
                                        alpha_local_bounds[1],
                                    )
                                )
                            else:
                                alpha_next = float(alpha_local_bounds[1])
                            if abs(np.log(alpha_next / max(alpha_eb, 1e-12))) < 0.05:
                                alpha_eb = alpha_next
                                break
                            alpha_eb = alpha_next
                        used_fast_eb = True
                    except np.linalg.LinAlgError:
                        used_fast_eb = False
                if not used_fast_eb:
                    for _ in range(8):
                        L_eb = Lambda_glob + alpha_eb * Lambda_unit_full
                        H_eb = H_fi + L_eb + diag_floor * np.eye(basis.n_params)
                        Sigma_eb = np.linalg.inv(H_eb)
                        theta_eb = Sigma_eb @ rhs_lin
                        Sigma_loc = Sigma_eb[np.ix_(loc_idx, loc_idx)]
                        theta_loc = theta_eb[loc_idx]
                        gamma_eff = float(
                            len(loc_idx) - alpha_eb * np.sum(L0_loc * Sigma_loc)
                        )
                        quad = float(theta_loc @ (L0_loc @ theta_loc))
                        if gamma_eff > 1e-3:
                            alpha_next = float(
                                np.clip(
                                    gamma_eff / max(quad, 1e-12),
                                    alpha_local_bounds[0],
                                    alpha_local_bounds[1],
                                )
                            )
                        else:
                            alpha_next = float(alpha_local_bounds[1])
                        if abs(np.log(alpha_next / max(alpha_eb, 1e-12))) < 0.05:
                            alpha_eb = alpha_next
                            break
                        alpha_eb = alpha_next
                alpha_local = alpha_eb
                alpha_changed = abs(np.log(alpha_local / max(alpha_prev, 1e-12))) > 0.05

            if total_iters >= max_iters:
                break
            if outer > 0 and inner_converged and not alpha_changed and not rho_changed:
                break

        # Final posterior Laplace covariance at converged MAP (fast symmetric dpotri;
        # reuse exact Cholesky factor L_H_solve if neither alpha_local nor rho_wt changed!)
        Lambda = Lambda_glob + alpha_local * Lambda_unit_full
        H_final = H_fi + Lambda
        diag_floor = max(1e-8, 1e-10 * float(np.trace(H_final)) / max(1, basis.n_params))
        try:
            if (
                last_L_H_solve is not None
                and alpha_local == last_L_alpha
                and rho_ver == last_L_rho_ver
            ):
                L_fin = last_L_H_solve.copy(order="F")
            else:
                H_fin_reg = np.asfortranarray(H_final)
                H_fin_reg.flat[:: basis.n_params + 1] += diag_floor
                L_fin, info = dpotrf(H_fin_reg, lower=1, overwrite_a=1)
                if info != 0:
                    raise np.linalg.LinAlgError("dpotrf final failed")
            Sigma_lo, info = dpotri(L_fin, lower=1, overwrite_c=1)
            if info != 0:
                raise np.linalg.LinAlgError("dpotri failed")
            # Mirror lower triangle to upper triangle
            Sigma_theta = np.tril(Sigma_lo) + np.tril(Sigma_lo, -1).T
        except np.linalg.LinAlgError:
            Sigma_theta = np.linalg.inv(H_final + diag_floor * np.eye(basis.n_params))
            Sigma_theta = 0.5 * (Sigma_theta + Sigma_theta.T)

        b_mot_grid, b_mot_mean, b_mot_max = compute_b_mot_map(
            basis, Sigma_theta, pixel_size=pixel_size
        )

        return Stage2Result(
            theta=theta,
            Sigma_theta=Sigma_theta,
            H_fisher=H_fi,
            Lambda=Lambda,
            alpha_local=alpha_local,
            rho_wt=rho_wt,
            n_iters=total_iters,
            final_obj=final_obj,
            grad_norm=grad_norm,
            b_mot_grid=b_mot_grid,
            b_mot_mean=b_mot_mean,
            b_mot_max=b_mot_max,
            converged=converged,
            stop_reason=stop_reason,
            final_step_px=float(final_step_px),
        )
    finally:
        if gpu_ctx is not None:
            cuda_backend.destroy_stage2_context(gpu_ctx)
