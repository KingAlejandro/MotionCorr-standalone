"""Continuous spatio-temporal displacement field bases, centroid gauge, and priors.

Sign convention throughout nextgen_mc:
- u(r, t) = (u_x, u_y) is the forward material displacement of specimen content
  in frame t (in pixels, +x = col, +y = row).
- Aligning frame t back to the reference multiplies its FFT by exp(+2pi i k.u)
  or samples raw frame t at detector coordinate q + u(q, t).
- MotionCorr's applied field convention is D = -u.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Sequence, Tuple

import numpy as np


def _bspline_basis_1d(u: np.ndarray, n_ctrl: int) -> Tuple[np.ndarray, np.ndarray]:
    """Evaluate clamped uniform cubic B-spline basis and its 2nd derivative on [-0.5, 0.5].

    Uses Cox-de Boor recursion on a clamped knot vector with n_ctrl >= 4 control points.
    Returns (B, B2) each of shape (len(u), n_ctrl).
    """
    if n_ctrl < 4:
        raise ValueError(f"Cubic B-spline requires n_ctrl >= 4, got {n_ctrl}")
    s = np.clip(np.asarray(u, dtype=np.float64) + 0.5, 0.0, 1.0)
    n_internal = n_ctrl - 4
    internal = np.linspace(0.0, 1.0, n_internal + 2)[1:-1] if n_internal > 0 else np.array([])
    knots = np.concatenate([np.zeros(4), internal, np.ones(4)])

    # Degree 0 basis (shape: len(s), len(knots)-1)
    m = len(knots) - 1
    N0 = np.zeros((len(s), m), dtype=np.float64)
    for i in range(m):
        if i == n_ctrl - 1:
            N0[:, i] = ((s >= knots[i]) & (s <= knots[i + 1])).astype(np.float64)
        else:
            N0[:, i] = ((s >= knots[i]) & (s < knots[i + 1])).astype(np.float64)

    # Build up degrees 1, 2, 3 keeping N1, N2 for exact analytic 2nd derivatives
    N_prev = N0
    N_deg: list[np.ndarray] = [N0]
    for p in range(1, 4):
        n_cur = m - p
        N_cur = np.zeros((len(s), n_cur), dtype=np.float64)
        for i in range(n_cur):
            d1 = knots[i + p] - knots[i]
            d2 = knots[i + p + 1] - knots[i + 1]
            if d1 > 0.0:
                N_cur[:, i] += ((s - knots[i]) / d1) * N_prev[:, i]
            if d2 > 0.0:
                N_cur[:, i] += ((knots[i + p + 1] - s) / d2) * N_prev[:, i + 1]
        N_deg.append(N_cur)
        N_prev = N_cur

    B = N_deg[3]  # shape (len(s), n_ctrl)

    # Exact 2nd derivative of degree-3 B-spline in terms of N_deg[1]
    N1 = N_deg[1]
    B2 = np.zeros_like(B)
    for i in range(n_ctrl):
        # First derivative: 3/(t_{i+3}-t_i) N_{i,2} - 3/(t_{i+4}-t_{i+1}) N_{i+1,2}
        # Second derivative:
        a = knots[i + 3] - knots[i]
        b = knots[i + 4] - knots[i + 1]
        if a > 0.0:
            c1 = knots[i + 2] - knots[i]
            c2 = knots[i + 3] - knots[i + 1]
            if c1 > 0.0:
                B2[:, i] += (6.0 / (a * c1)) * N1[:, i]
            if c2 > 0.0:
                B2[:, i] -= (6.0 / (a * c2)) * N1[:, i + 1]
        if b > 0.0:
            c2 = knots[i + 3] - knots[i + 1]
            c3 = knots[i + 4] - knots[i + 2]
            if c2 > 0.0:
                B2[:, i] -= (6.0 / (b * c2)) * N1[:, i + 1]
            if c3 > 0.0:
                B2[:, i] += (6.0 / (b * c3)) * N1[:, i + 2]
    return B, B2


def _bspline_deriv1_1d(u: np.ndarray, n_ctrl: int) -> np.ndarray:
    """First derivative of clamped uniform cubic B-spline on [-0.5, 0.5]."""
    s = np.clip(np.asarray(u, dtype=np.float64) + 0.5, 0.0, 1.0)
    n_internal = n_ctrl - 4
    internal = np.linspace(0.0, 1.0, n_internal + 2)[1:-1] if n_internal > 0 else np.array([])
    knots = np.concatenate([np.zeros(4), internal, np.ones(4)])
    m = len(knots) - 1
    N = np.zeros((len(s), m), dtype=np.float64)
    for i in range(m):
        if i == n_ctrl - 1:
            N[:, i] = ((s >= knots[i]) & (s <= knots[i + 1])).astype(np.float64)
        else:
            N[:, i] = ((s >= knots[i]) & (s < knots[i + 1])).astype(np.float64)
    for p in range(1, 3):
        n_cur = m - p
        N_cur = np.zeros((len(s), n_cur), dtype=np.float64)
        for i in range(n_cur):
            d1 = knots[i + p] - knots[i]
            d2 = knots[i + p + 1] - knots[i + 1]
            if d1 > 0.0:
                N_cur[:, i] += ((s - knots[i]) / d1) * N[:, i]
            if d2 > 0.0:
                N_cur[:, i] += ((knots[i + p + 1] - s) / d2) * N[:, i + 1]
        N = N_cur
    # Now N is degree 2
    B1 = np.zeros((len(s), n_ctrl), dtype=np.float64)
    for i in range(n_ctrl):
        d1 = knots[i + 3] - knots[i]
        d2 = knots[i + 4] - knots[i + 1]
        if d1 > 0.0:
            B1[:, i] += (3.0 / d1) * N[:, i]
        if d2 > 0.0:
            B1[:, i] -= (3.0 / d2) * N[:, i + 1]
    return B1


@dataclass
class DisplacementBasis:
    """Linear-in-parameters spatio-temporal displacement field with centroid gauge.

    Parameter vector layout theta (length P = 2 * P_axis):
      - Global X: P_g = N - 1 params (centroid-gauge nullspace Q_g)
      - Local  X: M_s * R_t params (zero-mean spatial x zero-mean temporal)
      - Global Y: P_g = N - 1 params
      - Local  Y: M_s * R_t params
    Total P = 2 * (P_g + M_s * R_t).
    """

    n_frames: int
    nx: int
    ny: int
    dose_per_frame: float
    spatial_kind: Literal["bspline", "poly3_radial"]
    temporal_kind: Literal["relaxation", "bspline", "poly3"]
    bspline_grid: int
    gauge_weights: np.ndarray  # (N,), sums to 1
    Q_global: np.ndarray  # (N, N-1), sum_t w_t Q_g[t, j] == 0
    Psi: np.ndarray  # (N, R_t), sum_t w_t Psi[t, r] == 0
    temporal_roughness: np.ndarray  # (R_t,) >= 1.0
    spatial_proj: np.ndarray  # (n_raw_s, M_s), removes constant mode & orthonormalizes
    E_bend: np.ndarray  # (M_s, M_s), thin-plate bending energy in reduced spatial coords
    Lambda_global_base: np.ndarray  # (N-1, N-1)
    tau_scales: Tuple[float, ...] = (0.5, 2.0, 8.0, 25.0)
    relaxation_rank: int = 5

    @property
    def n_global_axis(self) -> int:
        return self.Q_global.shape[1]

    @property
    def n_spatial(self) -> int:
        return self.spatial_proj.shape[1]

    @property
    def n_temporal(self) -> int:
        return self.Psi.shape[1]

    @property
    def n_local_axis(self) -> int:
        return self.n_spatial * self.n_temporal

    @property
    def n_axis(self) -> int:
        return self.n_global_axis + self.n_local_axis

    @property
    def n_params(self) -> int:
        return 2 * self.n_axis

    def _raw_spatial(self, u: np.ndarray, v: np.ndarray) -> np.ndarray:
        """Evaluate raw spatial functions at normalized coords u, v in [-0.5, 0.5]."""
        u = np.asarray(u, dtype=np.float64).ravel()
        v = np.asarray(v, dtype=np.float64).ravel()
        if self.spatial_kind == "bspline":
            Bx, _ = _bspline_basis_1d(u, self.bspline_grid)
            By, _ = _bspline_basis_1d(v, self.bspline_grid)
            # Tensor product (len(u), G*G)
            return (By[:, :, None] * Bx[:, None, :]).reshape(len(u), -1)
        elif self.spatial_kind == "poly3_radial":
            r2 = u * u + v * v
            r3 = r2 * np.sqrt(r2 + 1e-12)
            # Constant + deg 1, 2, 3 polynomials + isotropic radial r^3 doming
            return np.column_stack(
                [
                    np.ones_like(u),
                    u,
                    v,
                    u * u,
                    u * v,
                    v * v,
                    u * u * u,
                    u * u * v,
                    u * v * v,
                    v * v * v,
                    r3,
                ]
            )
        raise ValueError(f"Unknown spatial_kind: {self.spatial_kind}")

    def eval_spatial(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Evaluate reduced zero-mean spatial basis Phi_s(x, y), shape (n_pts, M_s)."""
        u = np.asarray(x, dtype=np.float64) / float(self.nx) - 0.5
        v = np.asarray(y, dtype=np.float64) / float(self.ny) - 0.5
        return self._raw_spatial(u, v) @ self.spatial_proj

    def unpack(
        self, theta: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Split theta into (theta_gx, theta_lx, theta_gy, theta_ly)."""
        theta = np.asarray(theta, dtype=np.float64)
        ng = self.n_global_axis
        nl = self.n_local_axis
        na = self.n_axis
        return (
            theta[:ng],
            theta[ng:na],
            theta[na : na + ng],
            theta[na + ng :],
        )

    def pack_global_only(self, u_global: np.ndarray) -> np.ndarray:
        """Project a (N, 2) global trajectory into theta with zero local motion."""
        u_g = np.asarray(u_global, dtype=np.float64)
        # Remove dose-weighted centroid
        mean_g = np.sum(self.gauge_weights[:, None] * u_g, axis=0)
        u_c = u_g - mean_g[None, :]
        # Q_g is w-orthonormal: Q_g^T diag(w) Q_g = I
        w = self.gauge_weights
        tgx = self.Q_global.T @ (w * u_c[:, 0])
        tgy = self.Q_global.T @ (w * u_c[:, 1])
        theta = np.zeros(self.n_params, dtype=np.float64)
        ng = self.n_global_axis
        na = self.n_axis
        theta[:ng] = tgx
        theta[na : na + ng] = tgy
        return theta

    def eval_global(self, theta: np.ndarray) -> np.ndarray:
        """Evaluate global trajectory u_g(t), shape (N, 2)."""
        tgx, _, tgy, _ = self.unpack(theta)
        ux = self.Q_global @ tgx
        uy = self.Q_global @ tgy
        return np.stack([ux, uy], axis=-1)

    def eval_field_with_phi(
        self,
        theta: np.ndarray,
        Phi_s: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "centroid",
    ) -> np.ndarray:
        """Evaluate displacement u(t, p) using precomputed Phi_s(x, y), shape (N, n_pts, 2)."""
        tgx, tlx, tgy, tly = self.unpack(theta)
        Ms, Rt = self.n_spatial, self.n_temporal
        gx = self.Q_global @ tgx
        gy = self.Q_global @ tgy
        Cx = tlx.reshape(Ms, Rt)
        Cy = tly.reshape(Ms, Rt)
        lx = (self.Psi @ Cx.T) @ Phi_s.T
        ly = (self.Psi @ Cy.T) @ Phi_s.T
        field = np.stack([gx[:, None] + lx, gy[:, None] + ly], axis=-1)
        if gauge == "frame0":
            field = field - field[0:1, :, :]
        return field

    def eval_field(
        self,
        theta: np.ndarray,
        x: np.ndarray,
        y: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "centroid",
    ) -> np.ndarray:
        """Evaluate displacement u(t, p) at points (x, y). Returns shape (N, n_pts, 2)."""
        return self.eval_field_with_phi(theta, self.eval_spatial(x, y), gauge=gauge)

    def eval_velocities(
        self, theta: np.ndarray, x: np.ndarray, y: np.ndarray
    ) -> np.ndarray:
        """Estimate per-frame intra-frame velocity v(t, p) in px/frame, shape (N, n_pts, 2)."""
        u = self.eval_field(theta, x, y, gauge="centroid")
        v = np.zeros_like(u)
        if self.n_frames == 1:
            return v
        v[0] = u[1] - u[0]
        v[-1] = u[-1] - u[-2]
        if self.n_frames > 2:
            v[1:-1] = 0.5 * (u[2:] - u[:-2])
        return v

    def build_prior_precision(
        self,
        lambda_global_accel: float = 0.05,
        alpha_local: float = 1.0,
        local_ridge: float = 0.15,
        local_bend: float = 0.05,
    ) -> np.ndarray:
        """Construct the (P, P) block-diagonal Gaussian prior precision matrix Lambda."""
        ng = self.n_global_axis
        nl = self.n_local_axis
        na = self.n_axis

        # Local spatial-temporal prior per axis: kron(spatial, temporal)
        # Matches tlx.reshape(Ms, Rt) row-major order!
        S_prior = local_ridge * np.eye(self.n_spatial) + local_bend * self.E_bend
        T_prior = np.diag(self.temporal_roughness)
        L_loc = alpha_local * np.kron(S_prior, T_prior)
        L_glob = lambda_global_accel * self.Lambda_global_base

        L_axis = np.zeros((na, na), dtype=np.float64)
        L_axis[:ng, :ng] = L_glob
        L_axis[ng:, ng:] = L_loc

        Lambda = np.zeros((self.n_params, self.n_params), dtype=np.float64)
        Lambda[:na, :na] = L_axis
        Lambda[na:, na:] = L_axis
        return Lambda

    def axis_design_at(
        self, Phi_s: np.ndarray, t: int
    ) -> np.ndarray:
        """Return single-axis design matrix A_{w,t} of shape (W, n_axis) at frame t."""
        W = Phi_s.shape[0]
        A = np.empty((W, self.n_axis), dtype=np.float64)
        A[:, : self.n_global_axis] = self.Q_global[t][None, :]
        # Local block: outer product of Phi_s[w, m] and Psi[t, r] -> (W, M_s * R_t)
        A[:, self.n_global_axis :] = (
            Phi_s[:, :, None] * self.Psi[t][None, None, :]
        ).reshape(W, -1)
        return A

    def point_displacement_covariance(
        self,
        Sigma_theta: np.ndarray,
        x: np.ndarray,
        y: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "centroid",
    ) -> np.ndarray:
        """Compute posterior 2x2 displacement covariance Sigma_u(t, p), shape (N, n_pts, 2, 2)."""
        Phi_s = self.eval_spatial(x, y)
        n_pts = Phi_s.shape[0]
        na = self.n_axis
        ng = self.n_global_axis
        Ms = self.n_spatial
        Rt = self.n_temporal

        Q_eff = self.Q_global - self.Q_global[0:1] if gauge == "frame0" else self.Q_global
        P_eff = self.Psi - self.Psi[0:1] if gauge == "frame0" else self.Psi

        def _eval_block(S: np.ndarray) -> np.ndarray:
            S_gg = S[:ng, :ng]
            S_gl = S[:ng, ng:].reshape(ng, Ms, Rt)
            S_lg = S[ng:, :ng].reshape(Ms, Rt, ng)
            S_ll = S[ng:, ng:].reshape(Ms, Rt, Ms, Rt)
            c_gg = np.sum((Q_eff @ S_gg) * Q_eff, axis=1)
            # (N, ng) @ (ng, Ms*Rt) -> (N, Ms, Rt)
            Q_Sgl = (Q_eff @ S[:ng, ng:]).reshape(self.n_frames, Ms, Rt)
            v_gl = np.sum(Q_Sgl * P_eff[:, None, :], axis=2)
            Slg_Q = (S[ng:, :ng] @ Q_eff.T).reshape(Ms, Rt, self.n_frames)
            v_lg = np.sum(Slg_Q * P_eff.T[None, :, :], axis=1).T
            c_cross = (v_gl + v_lg) @ Phi_s.T
            # BLAS contraction: S_ll (Ms, Rt, Ms, Rt) -> M_ll (N, Ms, Ms)
            # Reshape S_ll to (Ms*Ms, Rt, Rt)? Transpose (0,2,1,3) -> (Ms, Ms, Rt, Rt)
            S_ll_t = S_ll.transpose(0, 2, 1, 3).reshape(Ms * Ms, Rt, Rt)
            # (N, Rt) @ (Ms*Ms, Rt, Rt) -> contract via (Ms*Ms*Rt, Rt) @ (Rt, N)
            tmp = (S_ll_t.reshape(Ms * Ms * Rt, Rt) @ P_eff.T).reshape(Ms * Ms, Rt, self.n_frames)
            M_ll = np.sum(tmp * P_eff.T[None, :, :], axis=1).T.reshape(self.n_frames, Ms, Ms)
            MP = (M_ll.reshape(-1, Ms) @ Phi_s.T).reshape(self.n_frames, Ms, -1)
            c_ll = np.sum(MP * Phi_s.T[None, :, :], axis=1)
            return c_gg[:, None] + c_cross + c_ll

        cov = np.empty((self.n_frames, n_pts, 2, 2), dtype=np.float64)
        cov[:, :, 0, 0] = _eval_block(Sigma_theta[:na, :na])
        cov[:, :, 0, 1] = _eval_block(Sigma_theta[:na, na:])
        cov[:, :, 1, 0] = cov[:, :, 0, 1]
        cov[:, :, 1, 1] = _eval_block(Sigma_theta[na:, na:])
        return cov


def build_displacement_basis(
    n_frames: int,
    nx: int,
    ny: int,
    dose_per_frame: float = 1.0,
    spatial_kind: Literal["bspline", "poly3_radial"] = "bspline",
    temporal_kind: Literal["relaxation", "bspline", "poly3"] = "relaxation",
    bspline_grid: int = 5,
    tau_scales: Sequence[float] = (0.5, 2.0, 8.0, 25.0),
    dose_weighted_gauge: bool = True,
) -> DisplacementBasis:
    """Build orthonormalized centroid-gauge spatio-temporal displacement basis."""
    t_idx = np.arange(n_frames, dtype=np.float64)
    t_norm = t_idx / max(1.0, float(n_frames - 1))
    doses = (t_idx + 0.5) * max(1e-3, float(dose_per_frame))

    # Dose-weighted centroid gauge weights (favors well-defined early/mid frames,
    # never pins to a single noisy frame 0).
    if dose_weighted_gauge and dose_per_frame > 0:
        w = np.exp(-doses / 30.0)
        w = np.maximum(w, 0.1 * w.max())
    else:
        w = np.ones(n_frames, dtype=np.float64)
    w = w / w.sum()
    sw = np.sqrt(w)

    # Orthonormal global basis Q_global (N, N-1) with sum_t w_t Q_g[t, j] = 0
    # and Q_g^T diag(w) Q_g = I_{N-1}.
    if n_frames < 2:
        raise ValueError("Need at least 2 frames")
    # Build Householder / SVD complement of sw in R^N
    M_one = sw[:, None]
    U_full, _, _ = np.linalg.svd(M_one, full_matrices=True)
    Q_global = U_full[:, 1:] / sw[:, None]  # (N, N-1)

    # Global 2nd-difference acceleration penalty matrix in Q_global coords
    if n_frames >= 3:
        D2 = np.zeros((n_frames - 2, n_frames), dtype=np.float64)
        for i in range(n_frames - 2):
            D2[i, i] = 1.0
            D2[i, i + 1] = -2.0
            D2[i, i + 2] = 1.0
        D2Q = D2 @ Q_global
        Lambda_global_base = D2Q.T @ D2Q + 1e-4 * np.eye(n_frames - 1)
    else:
        Lambda_global_base = 1e-4 * np.eye(n_frames - 1)

    # Temporal local basis Psi (N, R_t)
    if temporal_kind == "relaxation":
        cols = [1.0 - np.exp(-doses / float(tau)) for tau in tau_scales]
        cols.append(t_norm)
        raw_T = np.column_stack(cols)
    elif temporal_kind == "bspline":
        n_t_ctrl = min(max(4, min(5, n_frames - 1)), n_frames)
        raw_T, _ = _bspline_basis_1d(t_norm - 0.5, n_t_ctrl)
    elif temporal_kind == "poly3":
        raw_T = np.column_stack([t_norm, t_norm**2, t_norm**3])
    else:
        raise ValueError(f"Unknown temporal_kind: {temporal_kind}")

    # Remove w-weighted mean so local basis strictly satisfies centroid gauge
    raw_T = raw_T - np.sum(w[:, None] * raw_T, axis=0, keepdims=True)
    # w-weighted SVD to orthonormalize and drop collinear modes
    U_t, s_t, _ = np.linalg.svd(sw[:, None] * raw_T, full_matrices=False)
    keep = s_t > (1e-3 * s_t[0] if s_t.size > 0 and s_t[0] > 0 else 0.0)
    max_r = min(int(keep.sum()), max(1, n_frames - 1))
    Psi = U_t[:, :max_r] / sw[:, None]  # (N, R_t), Psi^T diag(w) Psi = I

    # Scale each temporal mode to unit RMS over frames (already unit w-RMS)
    # and compute temporal roughness penalty from 2nd finite differences.
    if n_frames >= 3:
        D2_psi = np.diff(Psi, n=2, axis=0) * ((n_frames - 1) ** 2)
        rough = np.mean(D2_psi**2, axis=0)
        # Normalize smoothly so linear/slow mode has weight ~1 and high-curvature modes >1
        temporal_roughness = 1.0 + 0.05 * rough / max(1.0, float(np.median(rough) + 1e-6))
    else:
        temporal_roughness = np.ones(Psi.shape[1], dtype=np.float64)

    # Spatial basis + exact thin-plate bending energy on Gauss-Legendre quadrature grid
    q_pts, q_wts = np.polynomial.legendre.leggauss(24)
    q_u = 0.5 * q_pts  # [-0.5, 0.5]
    q_w = 0.5 * q_wts  # sums to 1.0
    uu, vv = np.meshgrid(q_u, q_u, indexing="xy")
    ww = np.outer(q_w, q_w).ravel()
    uu_f, vv_f = uu.ravel(), vv.ravel()

    if spatial_kind == "bspline":
        G = int(bspline_grid)
        Bx, Bx2 = _bspline_basis_1d(q_u, G)
        Bx1 = _bspline_deriv1_1d(q_u, G)
        # Assemble on 2D tensor quadrature grid (24*24, G*G)
        Phi_raw = np.einsum("yi,xj->yxij", Bx, Bx).reshape(-1, G * G)
        Phi_uu = np.einsum("yi,xj->yxij", Bx, Bx2).reshape(-1, G * G)
        Phi_vv = np.einsum("yi,xj->yxij", Bx2, Bx).reshape(-1, G * G)
        Phi_uv = np.einsum("yi,xj->yxij", Bx1, Bx1).reshape(-1, G * G)
    elif spatial_kind == "poly3_radial":
        r2 = uu_f * uu_f + vv_f * vv_f
        r = np.sqrt(r2 + 1e-12)
        r3 = r2 * r
        # Analytic 2nd derivatives of r^3:
        # d/du (r^3) = 3 r u -> d^2/du^2 = 3 r + 3 u^2 / r; d^2/dudv = 3 u v / r
        r3_uu = 3.0 * r + 3.0 * (uu_f * uu_f) / r
        r3_vv = 3.0 * r + 3.0 * (vv_f * vv_f) / r
        r3_uv = 3.0 * (uu_f * vv_f) / r
        z = np.zeros_like(uu_f)
        o = np.ones_like(uu_f)
        Phi_raw = np.column_stack(
            [o, uu_f, vv_f, uu_f**2, uu_f * vv_f, vv_f**2, uu_f**3, uu_f**2 * vv_f, uu_f * vv_f**2, vv_f**3, r3]
        )
        Phi_uu = np.column_stack(
            [z, z, z, 2.0 * o, z, z, 6.0 * uu_f, 2.0 * vv_f, z, z, r3_uu]
        )
        Phi_vv = np.column_stack(
            [z, z, z, z, z, 2.0 * o, z, z, 2.0 * uu_f, 6.0 * vv_f, r3_vv]
        )
        Phi_uv = np.column_stack(
            [z, z, z, z, o, z, z, 2.0 * uu_f, 2.0 * vv_f, z, r3_uv]
        )
    else:
        raise ValueError(f"Unknown spatial_kind: {spatial_kind}")

    # Project out constant function (mean 0 over [-0.5, 0.5]^2) and orthonormalize wrt ww
    sw_s = np.sqrt(ww)
    ones_s = sw_s[:, None]
    # Remove projection onto constant
    Phi_zero = Phi_raw - np.sum(ww[:, None] * Phi_raw, axis=0, keepdims=True)
    # SVD of weighted zero-mean raw basis -> orthonormal columns with L2 norm 1 on [-0.5,0.5]^2
    U_s, s_s, Vt_s = np.linalg.svd(sw_s[:, None] * Phi_zero, full_matrices=False)
    keep_s = s_s > (1e-6 * s_s[0])
    # Map raw_spatial @ spatial_proj -> orthonormal zero-mean basis:
    # Since Phi_zero @ (Vt^T / s) = U / sw_s, and raw constant is removed by centering columns
    # of Phi_raw via P_center = I - c_mean where Phi_raw @ c_mean = mean.
    # For both B-spline (partition of unity: sum_i B_i == 1) and poly3_radial (col 0 == 1),
    # we can express centering directly as a linear map on Phi_raw!
    if spatial_kind == "bspline":
        # Partition of unity: 1 = sum_i B_i => mean(Phi_raw) = ones @ mean_vec^T
        mean_vec = np.sum(ww[:, None] * Phi_raw, axis=0)  # (n_raw,)
        C_mat = np.eye(Phi_raw.shape[1]) - np.outer(np.ones(Phi_raw.shape[1]), mean_vec)
    else:
        # Column 0 is constant 1
        mean_vec = np.sum(ww[:, None] * Phi_raw, axis=0)
        C_mat = np.eye(Phi_raw.shape[1])
        C_mat[0, :] -= mean_vec

    spatial_proj = C_mat @ (Vt_s[keep_s].T / s_s[keep_s][None, :])

    # Thin-plate bending energy in reduced spatial coordinates
    R_uu = Phi_uu @ spatial_proj
    R_vv = Phi_vv @ spatial_proj
    R_uv = Phi_uv @ spatial_proj
    E_bend = (
        (R_uu.T * ww) @ R_uu
        + 2.0 * (R_uv.T * ww) @ R_uv
        + (R_vv.T * ww) @ R_vv
    )
    # Symmetrize cleanly
    E_bend = 0.5 * (E_bend + E_bend.T)

    return DisplacementBasis(
        n_frames=n_frames,
        nx=nx,
        ny=ny,
        dose_per_frame=float(dose_per_frame),
        spatial_kind=spatial_kind,
        temporal_kind=temporal_kind,
        bspline_grid=int(bspline_grid),
        gauge_weights=w,
        Q_global=Q_global,
        Psi=Psi,
        temporal_roughness=temporal_roughness,
        spatial_proj=spatial_proj,
        E_bend=E_bend,
        Lambda_global_base=Lambda_global_base,
        tau_scales=tuple(float(x) for x in tau_scales),
        relaxation_rank=Psi.shape[1],
    )
