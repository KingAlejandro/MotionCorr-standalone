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

from .basis import DisplacementBasis
from .stage1_weights import Stage1Data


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


def build_fisher_hessian(
    basis: DisplacementBasis,
    Phi_s: np.ndarray,
    kx: np.ndarray,
    ky: np.ndarray,
    dose_amp: np.ndarray,
    S_cross: np.ndarray,
    W_eff: np.ndarray,
    rho_wt: np.ndarray,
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

    kx2d = kx[None, :]
    ky2d = ky[:, None]
    base_w = 8.0 * (np.pi**2) * W_eff * S_cross  # (nky, nkx)
    k_xx = (base_w * kx2d * kx2d).ravel()
    k_xy = (base_w * kx2d * ky2d).ravel()
    k_yy = (base_w * ky2d * ky2d).ravel()

    # a2: (N, n_k)
    a2 = (dose_amp.astype(np.float64) ** 2).reshape(n_frames, -1)
    K_xx = (a2 * k_xx[None, :]) @ a2.T  # (N, N)
    K_xy = (a2 * k_xy[None, :]) @ a2.T
    K_yy = (a2 * k_yy[None, :]) @ a2.T

    # Single-axis basis design matrices A[w, t, i] of shape (W, N, na)
    # Build efficiently: global part is identical for all w; local part is Phi_s[w, m] * Psi[t, r]
    ng = basis.n_global_axis
    Q = basis.Q_global  # (N, ng)
    Psi = basis.Psi  # (N, Rt)

    # Check if rho_wt is uniform (fast path!)
    uniform_rho = bool(np.allclose(rho_wt, 1.0, atol=1e-7))
    if uniform_rho:
        def _block_from_K(K_mat: np.ndarray) -> np.ndarray:
            F = np.diag(K_mat.sum(axis=1)) - K_mat  # (N, N) exact PSD
            # Spatial Gram over tiles:
            # Global-Global: W * Q^T F Q
            H_gg = float(n_tiles) * (Q.T @ F @ Q)
            # Global-Local: (sum_w Phi_s[w])_m * (Q^T F Psi)_g,r
            s_sum = Phi_s.sum(axis=0)  # (Ms,)
            QFP = Q.T @ F @ Psi  # (ng, Rt)
            H_gl = np.einsum("m,gr->gmr", s_sum, QFP).reshape(ng, -1)
            # Local-Local: (Phi_s^T Phi_s)_{m,n} * (Psi^T F Psi)_{r,q}
            S_gram = Phi_s.T @ Phi_s  # (Ms, Ms)
            PFP = Psi.T @ F @ Psi  # (Rt, Rt)
            H_ll = np.kron(S_gram, PFP)
            H_blk = np.empty((na, na), dtype=np.float64)
            H_blk[:ng, :ng] = H_gg
            H_blk[:ng, ng:] = H_gl
            H_blk[ng:, :ng] = H_gl.T
            H_blk[ng:, ng:] = H_ll
            return H_blk

        H_xx = _block_from_K(K_xx)
        H_xy = _block_from_K(K_xy)
        H_yy = _block_from_K(K_yy)
    else:
        # Per-tile Huber weights rho_wt (W, N)
        H_xx = np.zeros((na, na), dtype=np.float64)
        H_xy = np.zeros((na, na), dtype=np.float64)
        H_yy = np.zeros((na, na), dtype=np.float64)
        for w in range(n_tiles):
            rw = rho_wt[w]
            phi_w = Phi_s[w]  # (Ms,)
            # Build A_w (N, na)
            Aw = np.empty((n_frames, na), dtype=np.float64)
            Aw[:, :ng] = Q
            Aw[:, ng:] = np.einsum("m,tr->tmr", phi_w, Psi).reshape(n_frames, -1)
            rAw = rw[:, None] * Aw  # (N, na)
            for K_mat, H_acc in ((K_xx, H_xx), (K_xy, H_xy), (K_yy, H_yy)):
                d_w = rw * (K_mat @ rw)
                H_acc += (Aw.T * d_w[None, :]) @ Aw - rAw.T @ (K_mat @ rAw)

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

    rho = np.ones_like(scores_wt, dtype=np.float64)
    for t in range(n_frames):
        s = scores_wt[:, t]
        med = float(np.median(s))
        mad = float(np.median(np.abs(s - med)))
        sigma = 1.4826 * mad
        if sigma <= 1e-12:
            continue
        # Only penalize tiles with abnormally LOW alignment score (negative z)
        z_neg = np.maximum(0.0, (med - s) / sigma)
        rho[:, t] = np.where(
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
    xs = np.linspace(0.0, basis.nx - 1.0, grid_n)
    ys = np.linspace(0.0, basis.ny - 1.0, grid_n)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    cov = basis.point_displacement_covariance(
        Sigma_theta, xx.ravel(), yy.ravel(), gauge="centroid"
    )  # (N, G*G, 2, 2)
    w = basis.gauge_weights[:, None]  # (N, 1)
    tr_t = cov[:, :, 0, 0] + cov[:, :, 1, 1]  # (N, G*G)
    mean_tr_px2 = np.sum(w * tr_t, axis=0)  # (G*G,)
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
    max_iters: int = 18,
    tol_step_px: float = 1e-4,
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
    Phi_s = basis.eval_spatial(geom.centers_x, geom.centers_y)  # (W, Ms)
    n_tiles = len(geom.centers_x)
    n_frames = basis.n_frames

    # Pack Stage 0 global shifts as initial theta (local = 0)
    theta = basis.pack_global_only(init_global_shifts)
    rho_wt = np.ones((n_tiles, n_frames), dtype=np.float64)
    alpha_local = float(alpha_local_init)

    # Upload cropped tile spectra to GPU once if CUDA backend is active
    gpu_ctx = None
    if cuda_backend is not None:
        gpu_ctx = cuda_backend.create_stage2_context(
            stage1.F_tiles, stage1.kx, stage1.ky, stage1.dose_amp, stage1.W_eff
        )

    def eval_data(theta_cur: np.ndarray, rho_cur: np.ndarray):
        u_wt = basis.eval_field(
            theta_cur, geom.centers_x, geom.centers_y, gauge="centroid"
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

    # Precompute unit local prior precision block (for MacKay Empirical Bayes)
    na = basis.n_axis
    ng = basis.n_global_axis
    Lambda_unit_full = basis.build_prior_precision(
        lambda_global_accel=0.0,
        alpha_local=1.0,
        local_ridge=local_ridge,
        local_bend=local_bend,
    )
    loc_idx = np.r_[np.arange(ng, na), np.arange(na + ng, 2 * na)]
    L0_loc = Lambda_unit_full[np.ix_(loc_idx, loc_idx)]

    total_iters = 0
    final_obj = 0.0
    grad_norm = 0.0
    H_fi = build_fisher_hessian(
        basis,
        Phi_s,
        stage1.kx,
        stage1.ky,
        stage1.dose_amp,
        stage1.S_cross,
        stage1.W_eff,
        rho_wt,
    )
    Lambda = basis.build_prior_precision(
        lambda_global_accel=lambda_global_accel,
        alpha_local=alpha_local,
        local_ridge=local_ridge,
        local_bend=local_bend,
    )

    try:
        n_outer = eb_outer_rounds if (use_empirical_bayes or use_huber_irls) else 1
        iters_per_outer = max(4, max_iters // n_outer)
        scores_wt = np.zeros((n_tiles, n_frames), dtype=np.float64)

        for outer in range(n_outer):
            Lambda = basis.build_prior_precision(
                lambda_global_accel=lambda_global_accel,
                alpha_local=alpha_local,
                local_ridge=local_ridge,
                local_bend=local_bend,
            )
            if outer > 0 and use_huber_irls:
                rho_wt = _compute_huber_weights(scores_wt)
                H_fi = build_fisher_hessian(
                    basis,
                    Phi_s,
                    stage1.kx,
                    stage1.ky,
                    stage1.dose_amp,
                    stage1.S_cross,
                    stage1.W_eff,
                    rho_wt,
                )

            H_total = H_fi + Lambda
            # Slight diagonal floor for numerical stability on zero-signal edge cases
            diag_floor = max(1e-8, 1e-10 * float(np.trace(H_total)) / max(1, basis.n_params))
            H_solve = H_total + diag_floor * np.eye(basis.n_params)

            obj_data, g_data, scores_wt = eval_data(theta, rho_wt)
            obj = obj_data - 0.5 * float(theta @ (Lambda @ theta))
            grad = g_data - (Lambda @ theta)

            damping = 0.0
            for it in range(iters_per_outer):
                grad_norm = float(np.linalg.norm(grad))
                if grad_norm < 1e-9:
                    break
                H_cur = H_solve if damping == 0.0 else (H_solve + damping * np.eye(basis.n_params))
                try:
                    step = np.linalg.solve(H_cur, grad)
                except np.linalg.LinAlgError:
                    step = np.linalg.lstsq(H_cur, grad, rcond=None)[0]

                # Guard against huge single-step jumps outside the Fourier phase basin
                u_step = basis.eval_field(
                    step, geom.centers_x, geom.centers_y, gauge="centroid"
                )
                max_u_step = float(np.max(np.hypot(u_step[..., 0], u_step[..., 1])))
                if max_u_step > 2.5:
                    step *= 2.5 / max_u_step
                    max_u_step = 2.5

                # Backtracking line search on exact objective J(theta)
                accepted = False
                ls_alpha = 1.0
                for _ in range(8):
                    theta_try = theta + ls_alpha * step
                    od_try, gd_try, sc_try = eval_data(theta_try, rho_wt)
                    obj_try = od_try - 0.5 * float(theta_try @ (Lambda @ theta_try))
                    if obj_try >= obj - 1e-9:
                        theta = theta_try
                        obj = obj_try
                        grad = gd_try - (Lambda @ theta)
                        scores_wt = sc_try
                        accepted = True
                        damping = max(0.0, damping * 0.25)
                        total_iters += 1
                        break
                    ls_alpha *= 0.5

                if not accepted:
                    # Increase LM damping and retry
                    damping = max(1.0, damping * 10.0) if damping > 0 else max(1.0, 0.01 * float(np.mean(np.diag(H_solve))))
                    if damping > 1e8:
                        break
                    continue

                if ls_alpha * max_u_step < tol_step_px:
                    break

            final_obj = obj
            grad_norm = float(np.linalg.norm(grad))

            # Converged MacKay Empirical Bayes fixed-point update for alpha_local
            if use_empirical_bayes and outer < n_outer - 1 and len(loc_idx) > 0:
                # Linearize exact likelihood around current theta: g_lin = H_fi @ theta + g_data_cur
                # where grad = g_data_cur - Lambda @ theta => g_data_cur = grad + Lambda @ theta
                g_data_cur = grad + (Lambda @ theta)
                rhs_lin = H_fi @ theta + g_data_cur
                alpha_eb = alpha_local
                for _ in range(8):
                    L_eb = basis.build_prior_precision(
                        lambda_global_accel=lambda_global_accel,
                        alpha_local=alpha_eb,
                        local_ridge=local_ridge,
                        local_bend=local_bend,
                    )
                    H_eb = H_fi + L_eb + diag_floor * np.eye(basis.n_params)
                    Sigma_eb = np.linalg.inv(H_eb)
                    theta_eb = Sigma_eb @ rhs_lin
                    Sigma_loc = Sigma_eb[np.ix_(loc_idx, loc_idx)]
                    theta_loc = theta_eb[loc_idx]
                    gamma_eff = float(
                        len(loc_idx) - alpha_eb * np.trace(L0_loc @ Sigma_loc)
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

        # Final posterior Laplace covariance at converged MAP
        Lambda = basis.build_prior_precision(
            lambda_global_accel=lambda_global_accel,
            alpha_local=alpha_local,
            local_ridge=local_ridge,
            local_bend=local_bend,
        )
        H_final = H_fi + Lambda
        diag_floor = max(1e-8, 1e-10 * float(np.trace(H_final)) / max(1, basis.n_params))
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
        )
    finally:
        if gpu_ctx is not None:
            cuda_backend.destroy_stage2_context(gpu_ctx)
