// SPDX-License-Identifier: GPL-2.0-or-later
//
// MotionCorr v2 algorithmic helpers: isotropic CCF geometry, guarded subpixel
// peak refinement with empirical SNR confidence, Schur-complement B2 + Huber
// IRLS local polynomial fitting in scaled time coordinates, consecutive-frame
// velocity estimation, blur-aware sinc transfer, and 2D Tukey patch windowing.
//
// Pure C++17 header shared by the CPU runner, CUDA host orchestration, and unit
// tests. Existing v1 code paths do not include or invoke any function here.

#ifndef MOTION_ENGINE_V2_H_
#define MOTION_ENGINE_V2_H_

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <limits>
#include <map>
#include <set>
#include <string>
#include <utility>
#include <vector>

namespace MotionEngineV2 {

enum EngineVersion {
    ENGINE_V1 = 1,
    ENGINE_V2 = 2
};

enum FitMode {
    FIT_OLS = 0,
    FIT_B2_OLS = 1,
    FIT_HUBER = 2
};

inline int findGoodSize(int request) {
    static const int good_numbers[] = {
        192, 216, 256, 288, 324,
        384, 432, 486, 512, 576, 648,
        768, 800, 864, 972, 1024,
        1296, 1536, 1728, 1944,
        2048, 2304, 2592, 3072, 3200,
        3456, 3888, 4096, 4608, 5000, 5184,
        6144, 6250, 6400, 6912, 7776, 8192,
        9216, 10240, 12288, 12500, -1
    };
    for (int i = 0; good_numbers[i] != -1; ++i) {
        if (good_numbers[i] >= request)
            return good_numbers[i];
    }
    return request;
}

struct CcfGeometry {
    int ccf_nx = 0;
    int ccf_ny = 0;
    int search_range = 0;
    double ccf_scale_x = 1.0;
    double ccf_scale_y = 1.0;
    double requested_scale = 1.0;
};

// Isotropic full-width CCF geometry:
// Weight is exp(-2 * scaled_B * (kx^2 + ky^2)) with kx = x / pnx, ky = ly / pny.
// At the crop boundary |k| = 0.5 * s, exp(-2 * scaled_B * (0.5 * s)^2) = 1e-8
// gives s = 2 * sqrt(-log(1e-8) / (2 * scaled_B)), capped to 1.0.
// Both axes therefore reach 1e-8 cleanly with zero 1% Y-crop Gibbs truncation.
inline CcfGeometry isotropicCcfGeometry(int pnx, int pny, double scaled_B,
                                        double ccf_downsample,
                                        int base_search_range = 50,
                                        bool full_window = false) {
    CcfGeometry geo;
    double req = ccf_downsample;
    if (req <= 0.0) {
        if (scaled_B > 0.0) {
            req = 2.0 * std::sqrt(-std::log(1e-8) / (2.0 * scaled_B));
        } else {
            req = 1.0;
        }
    }
    if (req > 1.0) req = 1.0;
    geo.requested_scale = req;

    int ccf_nx = findGoodSize(static_cast<int>(pnx * req));
    int ccf_ny = findGoodSize(static_cast<int>(pny * req));
    if (ccf_nx > pnx) ccf_nx = pnx;
    if (ccf_ny > pny) ccf_ny = pny;
    if (ccf_nx % 2 == 1) ccf_nx++;
    if (ccf_ny % 2 == 1) ccf_ny++;
    if (ccf_nx > pnx) ccf_nx = (pnx % 2 == 0) ? pnx : pnx - 1;
    if (ccf_ny > pny) ccf_ny = (pny % 2 == 0) ? pny : pny - 1;

    geo.ccf_nx = ccf_nx;
    geo.ccf_ny = ccf_ny;
    geo.ccf_scale_x = static_cast<double>(pnx) / static_cast<double>(ccf_nx);
    geo.ccf_scale_y = static_cast<double>(pny) / static_cast<double>(ccf_ny);

    int sr = full_window
        ? std::min(ccf_nx / 2 - 1, ccf_ny / 2 - 1)
        : static_cast<int>(base_search_range / std::max(geo.ccf_scale_x, geo.ccf_scale_y));
    if (sr * 2 + 1 > ccf_nx) sr = ccf_nx / 2 - 1;
    if (sr * 2 + 1 > ccf_ny) sr = ccf_ny / 2 - 1;
    if (sr < 0) sr = 0;
    geo.search_range = sr;
    return geo;
}

// Guarded quadratic subpixel refinement evaluated in double precision.
// Rejects non-concave curvature (denom >= -eps) and out-of-cell steps (|delta| > 0.5).
inline double guardedSubpixelOffset(double vn, double vc, double vp, double eps = 1e-15) {
    const double denom = vp + vn - 2.0 * vc;
    if (!(std::isfinite(denom) && denom < -eps)) {
        return 0.0;
    }
    const double delta = -0.5 * (vp - vn) / denom;
    if (!(std::isfinite(delta) && std::abs(delta) <= 0.5)) {
        return 0.0;
    }
    return delta;
}

// Convert CCF peak SNR (z-score above search-window background excluding 3x3 peak)
// to a bounded positive confidence weight for initial weighted B2 fitting.
// Keeps weights well-conditioned even when one patch is unusually sharp.
inline double peakSnrToConfidence(double snr) {
    if (!std::isfinite(snr) || snr <= 0.0)
        return 0.05;
    // Smooth saturation: snr=2 -> ~0.2, snr=5 -> ~1.0, snr>=15 -> clamped ~4.0
    const double c = snr / 5.0;
    return std::clamp(c * c, 0.05, 4.0);
}

// Evaluate empirical peak SNR from a CCF map (row-major, size ccf_ny * ccf_nx)
// over [-search_range, search_range]^2 excluding the 3x3 neighborhood of (posx, posy).
inline double computePeakSnr(const float *map, int ccf_nx, int ccf_ny,
                             int search_range, int posx, int posy, double maxval) {
    double sum = 0.0;
    double sum2 = 0.0;
    std::size_t count = 0;
    for (int y = -search_range; y <= search_range; ++y) {
        const int iy = (y < 0) ? (ccf_ny + y) : y;
        const std::size_t row = static_cast<std::size_t>(iy) * static_cast<std::size_t>(ccf_nx);
        for (int x = -search_range; x <= search_range; ++x) {
            if (std::abs(x - posx) <= 1 && std::abs(y - posy) <= 1)
                continue;
            const int ix = (x < 0) ? (ccf_nx + x) : x;
            const double v = static_cast<double>(map[row + static_cast<std::size_t>(ix)]);
            if (!std::isfinite(v))
                continue;
            sum += v;
            sum2 += v * v;
            ++count;
        }
    }
    if (count < 8)
        return 0.0;
    const double mean = sum / static_cast<double>(count);
    const double var = std::max(0.0, sum2 / static_cast<double>(count) - mean * mean);
    const double sd = std::sqrt(var);
    if (!(sd > 1e-30) || !std::isfinite(sd))
        return 0.0;
    return (maxval - mean) / sd;
}

// 1D Tukey (tapered cosine) window value at index i in [0, n-1].
// alpha in [0, 1]: alpha=0 is rectangular, alpha=0.1 tapers 5% on each edge.
inline double tukeyValue(int i, int n, double alpha) {
    if (n <= 1 || alpha <= 0.0)
        return 1.0;
    if (alpha >= 1.0)
        alpha = 1.0;
    const double x = static_cast<double>(i) / static_cast<double>(n - 1);
    const double half = 0.5 * alpha;
    if (x < half) {
        return 0.5 * (1.0 + std::cos(M_PI * (2.0 * x / alpha - 1.0)));
    }
    if (x > 1.0 - half) {
        return 0.5 * (1.0 + std::cos(M_PI * (2.0 * (x - 1.0) / alpha + 1.0)));
    }
    return 1.0;
}

#ifdef __CUDACC__
#define MC_V2_HD __host__ __device__ inline
#else
#define MC_V2_HD inline
#endif

// NaN-safe clamp of a real-space source coordinate into [0, max_v].
// Because !(v > 0.0) catches both NaN and negative values (and returns 0.0),
// the result is guaranteed finite and in [0, max_v], so a plain (int)floor()
// on it can never produce an out-of-bounds sentinel like -2^30.
MC_V2_HD double clampSourceCoord(double v, double max_v) {
    if (!(v > 0.0)) return 0.0;
    return (v > max_v) ? max_v : v;
}

// Per-axis border clamping in double source-cell coordinates.
// Preserves valid 1D interpolation along the interior axis when the other
// axis hits [0, n-1]. Shared by CPU and CUDA v2 warps.
MC_V2_HD void clampBilinearCoords(double x_src, double y_src, int nx, int ny,
                                  int &x0, int &x1, int &y0, int &y1,
                                  float &fx, float &fy) {
    const double max_x = static_cast<double>(nx > 1 ? nx - 1 : 0);
    const double max_y = static_cast<double>(ny > 1 ? ny - 1 : 0);
    x_src = clampSourceCoord(x_src, max_x);
    y_src = clampSourceCoord(y_src, max_y);

    if (nx <= 1) {
        x0 = 0; x1 = 0; fx = 0.0f;
    } else {
        x0 = static_cast<int>(floor(x_src));
        if (x0 >= nx - 1) x0 = nx - 2;
        x1 = x0 + 1;
        fx = static_cast<float>(x_src - static_cast<double>(x0));
    }

    if (ny <= 1) {
        y0 = 0; y1 = 0; fy = 0.0f;
    } else {
        y0 = static_cast<int>(floor(y_src));
        if (y0 >= ny - 1) y0 = ny - 2;
        y1 = y0 + 1;
        fy = static_cast<float>(y_src - static_cast<double>(y0));
    }
}

#undef MC_V2_HD

// Normalized sinc(u) = sin(pi * u) / (pi * u).
inline double blurSinc(double u) {
    const double au = std::abs(u);
    if (au < 1e-4) {
        const double pu = M_PI * u;
        return 1.0 - (pu * pu) / 6.0;
    }
    const double pu = M_PI * u;
    return std::sin(pu) / pu;
}

// Central finite-difference intra-frame velocity in working pixel units.
// One-sided at endpoints (f=0 and f=N-1).
inline void computeFrameVelocities(const std::vector<double> &sx,
                                   const std::vector<double> &sy,
                                   std::vector<double> &vx,
                                   std::vector<double> &vy) {
    const std::size_t n = sx.size();
    vx.assign(n, 0.0);
    vy.assign(n, 0.0);
    if (n <= 1)
        return;
    vx[0] = sx[1] - sx[0];
    vy[0] = sy[1] - sy[0];
    for (std::size_t i = 1; i + 1 < n; ++i) {
        vx[i] = 0.5 * (sx[i + 1] - sx[i - 1]);
        vy[i] = 0.5 * (sy[i + 1] - sy[i - 1]);
    }
    vx[n - 1] = sx[n - 1] - sx[n - 2];
    vy[n - 1] = sy[n - 1] - sy[n - 2];
}

// ============================================================================
// B2 + Weighted + Huber IRLS Local Polynomial Fit
// ============================================================================

struct LocalObsV2 {
    double u = 0.0;    // x_center / nx - 0.5
    double v = 0.0;    // y_center / ny - 0.5
    double z = 0.0;    // true group centroid in [0, n_frames - 1]
    double x = 0.0;    // measured local shift X (working px)
    double y = 0.0;    // measured local shift Y (working px)
    double conf = 1.0; // empirical confidence weight (> 0)
};

struct LocalFitResultV2 {
    bool ok = false;
    std::string reason;
    std::array<double, 18> coeff_x{}; // in original z coordinates (matches ThirdOrderPolynomialModel)
    std::array<double, 18> coeff_y{};
    std::vector<std::array<double, 2>> nuisance; // per-observation patch intercept (working px)
    double rms_raw_x = 0.0;
    double rms_raw_y = 0.0;
    double rms_nuisance_x = 0.0;
    double rms_nuisance_y = 0.0;
    double rms_weighted_x = 0.0;
    double rms_weighted_y = 0.0;
    double robust_sigma_px = 0.0;
    int n_patches = 0;
    int n_obs_used = 0;
    int n_outliers_downweighted = 0;
    int irls_iters = 0;
    double ridge_cubic = 0.0;
    double time_scale = 1.0;
};

namespace detail {

using Row = std::vector<double>;

// Fast overflow/underflow-safe Euclidean norm (equivalent to std::hypot accumulation,
// avoiding ~40-60 cycle libm hypot calls in the inner Householder QR loop).
inline double sliceNorm(const double *x, std::size_t len) {
    double ss = 0.0;
    for (std::size_t i = 0; i < len; ++i) {
        const double v = x[i];
        ss += v * v;
    }
    if (std::isfinite(ss) && ss > 1e-200 && ss < 1e200) {
        return std::sqrt(ss);
    }
    double max_abs = 0.0;
    for (std::size_t i = 0; i < len; ++i) {
        const double a = std::abs(x[i]);
        if (!std::isfinite(a)) return std::numeric_limits<double>::quiet_NaN();
        if (a > max_abs) max_abs = a;
    }
    if (max_abs == 0.0) return 0.0;
    double scaled_ss = 0.0;
    for (std::size_t i = 0; i < len; ++i) {
        const double s = x[i] / max_abs;
        scaled_ss += s * s;
    }
    return max_abs * std::sqrt(scaled_ss);
}

// Column-scaled, column-pivoted Householder QR least squares solver on flat
// column-major storage (a is m x n, b is m x r). Returns false on rank deficiency
// or non-finite values instead of throwing.
inline bool solveQRFlat(std::vector<double> &a, std::vector<double> &b,
                        std::size_t m, std::size_t n, std::size_t r,
                        std::vector<double> &out, std::string &reason) {
    if (m == 0 || n == 0) {
        reason = "empty design matrix";
        return false;
    }
    if (m < n) {
        reason = "fewer rows than parameters";
        return false;
    }

    std::vector<double> scale(n, 0.0);
    std::vector<std::size_t> perm(n, 0);
    for (std::size_t j = 0; j < n; ++j) {
        perm[j] = j;
        double *col = a.data() + j * m;
        const double s = sliceNorm(col, m);
        if (!(s > 0.0) || !std::isfinite(s)) {
            reason = "rank deficient or nonfinite column";
            return false;
        }
        scale[j] = s;
        const double inv_s = 1.0 / s;
        for (std::size_t i = 0; i < m; ++i) col[i] *= inv_s;
    }

    const double tol = 64.0 * std::numeric_limits<double>::epsilon() *
                       static_cast<double>(std::max(m, n));
    std::vector<double> v(m, 0.0);
    for (std::size_t k = 0; k < n; ++k) {
        const std::size_t len = m - k;
        std::size_t pivot = k;
        double best = -1.0;
        for (std::size_t j = k; j < n; ++j) {
            const double norm = sliceNorm(a.data() + j * m + k, len);
            if (norm > best) {
                best = norm;
                pivot = j;
            }
        }
        if (!(best > tol) || !std::isfinite(best)) {
            reason = "rank deficient after nuisance projection";
            return false;
        }
        if (pivot != k) {
            double *ck = a.data() + k * m;
            double *cp = a.data() + pivot * m;
            for (std::size_t i = 0; i < m; ++i) std::swap(ck[i], cp[i]);
            std::swap(perm[k], perm[pivot]);
        }
        double *ck = a.data() + k * m + k;
        for (std::size_t i = 0; i < len; ++i) v[i] = ck[i];
        const double alpha = -std::copysign(best, v[0]);
        v[0] -= alpha;
        const double vn = sliceNorm(v.data(), len);
        if (!(vn > 0.0) || !std::isfinite(vn)) {
            reason = "degenerate Householder vector";
            return false;
        }
        const double inv_vn = 1.0 / vn;
        for (std::size_t i = 0; i < len; ++i) v[i] *= inv_vn;
        for (std::size_t j = k; j < n; ++j) {
            double *cj = a.data() + j * m + k;
            double dot = 0.0;
            for (std::size_t i = 0; i < len; ++i) dot += v[i] * cj[i];
            const double two_dot = 2.0 * dot;
            for (std::size_t i = 0; i < len; ++i) cj[i] -= v[i] * two_dot;
        }
        for (std::size_t j = 0; j < r; ++j) {
            double *bj = b.data() + j * m + k;
            double dot = 0.0;
            for (std::size_t i = 0; i < len; ++i) dot += v[i] * bj[i];
            const double two_dot = 2.0 * dot;
            for (std::size_t i = 0; i < len; ++i) bj[i] -= v[i] * two_dot;
        }
        a[k * m + k] = alpha;
    }

    std::vector<double> x(n * r, 0.0);
    out.assign(n * r, 0.0);
    for (std::size_t kk = n; kk-- > 0;) {
        for (std::size_t j = 0; j < r; ++j) {
            double val = b[j * m + kk];
            for (std::size_t k = kk + 1; k < n; ++k)
                val -= a[k * m + kk] * x[j * n + k];
            x[j * n + kk] = val / a[kk * m + kk];
        }
    }
    for (std::size_t k = 0; k < n; ++k) {
        const double inv_s = 1.0 / scale[perm[k]];
        for (std::size_t j = 0; j < r; ++j) {
            const double val = x[j * n + k] * inv_s;
            if (!std::isfinite(val)) {
                reason = "nonfinite fitted coefficient";
                return false;
            }
            out[j * n + perm[k]] = val;
        }
    }
    return true;
}

inline bool solveQR(std::vector<Row> a, std::vector<Row> b,
                    std::vector<Row> &out, std::string &reason) {
    const std::size_t m = a.size();
    if (m == 0) {
        reason = "empty design matrix";
        return false;
    }
    const std::size_t n = a[0].size();
    const std::size_t r = b[0].size();
    std::vector<double> af(m * n), bf(m * r), of;
    for (std::size_t j = 0; j < n; ++j)
        for (std::size_t i = 0; i < m; ++i) af[j * m + i] = a[i][j];
    for (std::size_t j = 0; j < r; ++j)
        for (std::size_t i = 0; i < m; ++i) bf[j * m + i] = b[i][j];
    if (!solveQRFlat(af, bf, m, n, r, of, reason)) return false;
    out.assign(n, Row(r, 0.0));
    for (std::size_t k = 0; k < n; ++k)
        for (std::size_t j = 0; j < r; ++j) out[k][j] = of[j * n + k];
    return true;
}

inline std::array<double, 6> spatialBasis(double u, double v) {
    return {1.0, u, u * u, v, v * v, u * v};
}

inline Row designRow(double u, double v, double tau) {
    const auto s = spatialBasis(u, v);
    const double tau2 = tau * tau;
    const double tau3 = tau2 * tau;
    Row row(18);
    for (int m = 0; m < 6; ++m) {
        row[3 * m + 0] = s[m] * tau;
        row[3 * m + 1] = s[m] * tau2;
        row[3 * m + 2] = s[m] * tau3;
    }
    return row;
}

inline double medianCopy(std::vector<double> vals) {
    if (vals.empty()) return 0.0;
    const std::size_t mid = vals.size() / 2;
    std::nth_element(vals.begin(), vals.begin() + mid, vals.end());
    double m = vals[mid];
    if (vals.size() % 2 == 0) {
        const auto max_it = std::max_element(vals.begin(), vals.begin() + mid);
        m = 0.5 * (m + *max_it);
    }
    return m;
}

} // namespace detail

// Fit 18-parameter ThirdOrderPolynomialModel in scaled time tau = z / T in [0, 1]
// with selectable local fitting mode:
//   - FIT_OLS: unweighted OLS without per-patch nuisance intercepts or Huber IRLS
//   - FIT_B2_OLS: unweighted Schur-complement B2 per-patch nuisance intercepts (single QR solve)
//   - FIT_HUBER: B2 + empirical peak-SNR confidence weights + Huber IRLS
// Light cubic ridge regularization is applied only when n_frames <= 10 (unless overridden).
inline LocalFitResultV2 fitLocalModelV2(const std::vector<LocalObsV2> &obs_in,
                                        int n_frames,
                                        FitMode fit_mode,
                                        int max_irls_iters = 8,
                                        double huber_k = 2.4477,
                                        double sigma_floor_px = 0.05,
                                        double small_n_cubic_ridge = -1.0) {
    LocalFitResultV2 res;
    if (obs_in.empty()) {
        res.reason = "no local observations";
        return res;
    }

    if (fit_mode == FIT_OLS) {
        double z_max = 0.0;
        std::map<std::pair<double, double>, int> patch_seen;
        for (const auto &o : obs_in) {
            if (!std::isfinite(o.u) || !std::isfinite(o.v) || !std::isfinite(o.z) ||
                !std::isfinite(o.x) || !std::isfinite(o.y)) {
                res.reason = "nonfinite observation";
                return res;
            }
            patch_seen[{o.u, o.v}]++;
            if (o.z > z_max) z_max = o.z;
        }
        const std::size_t n_obs = obs_in.size();
        const std::size_t n_patches = patch_seen.size();
        if (n_obs < 18) {
            res.reason = "fewer than 18 observations for OLS";
            return res;
        }
        res.n_patches = static_cast<int>(n_patches);
        res.n_obs_used = static_cast<int>(n_obs);

        const double T = std::max(1.0, std::max(static_cast<double>(n_frames - 1), z_max));
        res.time_scale = T;

        double ridge_cubic = 0.0;
        if (small_n_cubic_ridge >= 0.0) {
            ridge_cubic = small_n_cubic_ridge;
        } else if (n_frames <= 10) {
            ridge_cubic = 0.15;
        }
        res.ridge_cubic = ridge_cubic;

        const bool add_ridge = (ridge_cubic > 0.0);
        const std::size_t n_rows = n_obs + (add_ridge ? 6 : 0);
        std::vector<double> A_flat(n_rows * 18, 0.0);
        std::vector<double> B_flat(n_rows * 2, 0.0);
        for (std::size_t i = 0; i < n_obs; ++i) {
            const double tau = obs_in[i].z / T;
            const auto ai = detail::designRow(obs_in[i].u, obs_in[i].v, tau);
            for (int j = 0; j < 18; ++j)
                A_flat[static_cast<std::size_t>(j) * n_rows + i] = ai[j];
            B_flat[i] = obs_in[i].x;
            B_flat[n_rows + i] = obs_in[i].y;
        }
        if (add_ridge) {
            const double pen = std::sqrt(ridge_cubic * (static_cast<double>(n_obs) / std::max<std::size_t>(1, n_patches)));
            for (int m = 0; m < 6; ++m)
                A_flat[static_cast<std::size_t>(3 * m + 2) * n_rows + n_obs + static_cast<std::size_t>(m)] = pen;
        }

        std::vector<double> theta_flat;
        std::string qr_reason;
        if (!detail::solveQRFlat(A_flat, B_flat, n_rows, 18, 2, theta_flat, qr_reason)) {
            res.reason = qr_reason;
            return res;
        }

        const double invT = 1.0 / T;
        const double invT2 = invT * invT;
        const double invT3 = invT2 * invT;
        for (int m = 0; m < 6; ++m) {
            res.coeff_x[3 * m + 0] = theta_flat[3 * m + 0] * invT;
            res.coeff_x[3 * m + 1] = theta_flat[3 * m + 1] * invT2;
            res.coeff_x[3 * m + 2] = theta_flat[3 * m + 2] * invT3;
            res.coeff_y[3 * m + 0] = theta_flat[18 + 3 * m + 0] * invT;
            res.coeff_y[3 * m + 1] = theta_flat[18 + 3 * m + 1] * invT2;
            res.coeff_y[3 * m + 2] = theta_flat[18 + 3 * m + 2] * invT3;
        }

        res.nuisance.assign(n_obs, {0.0, 0.0});
        double ss_x = 0.0, ss_y = 0.0;
        std::vector<double> r_mag(n_obs, 0.0);
        for (std::size_t i = 0; i < n_obs; ++i) {
            const double tau = obs_in[i].z / T;
            const auto ai = detail::designRow(obs_in[i].u, obs_in[i].v, tau);
            double fx = 0.0, fy = 0.0;
            for (int j = 0; j < 18; ++j) {
                fx += ai[j] * theta_flat[j];
                fy += ai[j] * theta_flat[18 + j];
            }
            const double rx = obs_in[i].x - fx;
            const double ry = obs_in[i].y - fy;
            ss_x += rx * rx;
            ss_y += ry * ry;
            r_mag[i] = std::sqrt(rx * rx + ry * ry);
        }
        res.rms_raw_x = std::sqrt(ss_x / static_cast<double>(n_obs));
        res.rms_raw_y = std::sqrt(ss_y / static_cast<double>(n_obs));
        res.rms_nuisance_x = res.rms_raw_x;
        res.rms_nuisance_y = res.rms_raw_y;
        res.rms_weighted_x = res.rms_raw_x;
        res.rms_weighted_y = res.rms_raw_y;
        res.robust_sigma_px = std::max(sigma_floor_px, detail::medianCopy(r_mag) / 1.1774100225154747);
        res.irls_iters = 1;
        res.n_outliers_downweighted = 0;
        res.ok = true;
        return res;
    }

    const bool use_conf = (fit_mode == FIT_HUBER);
    const bool use_irls = (fit_mode == FIT_HUBER);
    const int effective_max_iters = use_irls ? max_irls_iters : 1;

    // Group observations by patch coordinate (u, v) and filter patches with
    // non-finite entries or fewer than 4 distinct frame times (when using B2).
    std::map<std::pair<double, double>, std::vector<std::size_t>> raw_patches;
    for (std::size_t i = 0; i < obs_in.size(); ++i) {
        const auto &o = obs_in[i];
        if (!std::isfinite(o.u) || !std::isfinite(o.v) || !std::isfinite(o.z) ||
            !std::isfinite(o.x) || !std::isfinite(o.y)) {
            res.reason = "nonfinite observation";
            return res;
        }
        raw_patches[{o.u, o.v}].push_back(i);
    }

    // Retain only patches with >= 4 distinct time samples for identifiability
    // of the cubic time polynomial alongside a free per-patch intercept.
    std::vector<std::vector<std::size_t>> patch_groups;
    std::vector<detail::Row> spatial_rows;
    double z_max = 0.0;
    for (const auto &kv : raw_patches) {
        std::set<long long> distinct_z;
        for (std::size_t idx : kv.second) {
            distinct_z.insert(std::llround(obs_in[idx].z * 1000.0));
            if (obs_in[idx].z > z_max) z_max = obs_in[idx].z;
        }
        if (distinct_z.size() < 4)
            continue;
        patch_groups.push_back(kv.second);
        const auto s = detail::spatialBasis(kv.first.first, kv.first.second);
        spatial_rows.emplace_back(s.begin(), s.end());
    }

    if (patch_groups.size() < 6) {
        res.reason = "fewer than 6 identifiable patches with >=4 time points";
        return res;
    }

    // Verify spatial basis has full rank 6.
    {
        std::vector<detail::Row> dummy_out;
        std::vector<detail::Row> dummy_b(spatial_rows.size(), detail::Row(1, 0.0));
        std::string rank_reason;
        if (!detail::solveQR(spatial_rows, dummy_b, dummy_out, rank_reason)) {
            res.reason = "spatial basis rank deficient: " + rank_reason;
            return res;
        }
    }

    // Build compact index of used observations.
    std::vector<LocalObsV2> obs;
    std::vector<std::size_t> orig_indices;
    std::vector<std::vector<std::size_t>> groups;
    std::vector<int> obs_group;
    for (std::size_t g = 0; g < patch_groups.size(); ++g) {
        std::vector<std::size_t> local_ids;
        local_ids.reserve(patch_groups[g].size());
        for (std::size_t orig : patch_groups[g]) {
            local_ids.push_back(obs.size());
            obs.push_back(obs_in[orig]);
            orig_indices.push_back(orig);
            obs_group.push_back(static_cast<int>(g));
        }
        groups.push_back(std::move(local_ids));
    }

    const std::size_t n_obs = obs.size();
    const std::size_t n_patches = groups.size();
    res.n_patches = static_cast<int>(n_patches);
    res.n_obs_used = static_cast<int>(n_obs);

    // Normalized time coordinate tau = z / T in [0, 1].
    const double T = std::max(1.0, std::max(static_cast<double>(n_frames - 1), z_max));
    res.time_scale = T;

    // Precompute design matrix A (in tau coordinates) and base confidence weights.
    std::vector<detail::Row> A(n_obs);
    std::vector<double> w_conf(n_obs, 1.0);
    for (std::size_t i = 0; i < n_obs; ++i) {
        const double tau = obs[i].z / T;
        A[i] = detail::designRow(obs[i].u, obs[i].v, tau);
        double c = use_conf ? obs[i].conf : 1.0;
        if (!std::isfinite(c) || c <= 0.0) c = 1.0;
        w_conf[i] = c;
    }

    // Light ridge penalty on cubic terms (tau^3) for small-N stability.
    // Scaled relative to sqrt(sum_w) in the QR augmentation rows.
    // When small_n_cubic_ridge < 0, choose automatically:
    //   - n_frames <= 10: sqrt(lambda) scaled gently to curb K267 N=5 noise blow-up
    //   - n_frames > 10: 0.0 (unbiased for realistic 40-frame movies)
    double ridge_cubic = 0.0;
    if (small_n_cubic_ridge >= 0.0) {
        ridge_cubic = small_n_cubic_ridge;
    } else if (n_frames <= 10) {
        ridge_cubic = 0.15;
    }
    res.ridge_cubic = ridge_cubic;

    // Current combined weights w[i] = w_conf[i] * w_huber[i]
    std::vector<double> w = w_conf;
    std::vector<double> theta_flat(36, 0.0), new_theta_flat;
    const bool add_ridge = (ridge_cubic > 0.0);
    const std::size_t n_rows = n_obs + (add_ridge ? 6 : 0);
    std::vector<double> Aw_flat(n_rows * 18, 0.0);
    std::vector<double> Bw_flat(n_rows * 2, 0.0);
    std::vector<double> r_mag(n_obs, 0.0);
    std::vector<std::array<double, 2>> patch_nuisance(n_patches, {0.0, 0.0});
    int last_iter = 0;
    double last_sigma = 0.0;
    int last_outliers = 0;

    const int n_iters = std::max(1, effective_max_iters);
    for (int it = 0; it < n_iters; ++it) {
        last_iter = it + 1;

        // Weighted Schur-complement elimination of per-patch intercepts c_p.
        double total_w = 0.0;
        for (std::size_t g = 0; g < n_patches; ++g) {
            double wg = 0.0;
            std::array<double, 18> mean_a{};
            double mean_x = 0.0, mean_y = 0.0;
            for (std::size_t i : groups[g]) {
                const double wi = w[i];
                wg += wi;
                const auto &ai = A[i];
                for (int j = 0; j < 18; ++j)
                    mean_a[j] += wi * ai[j];
                mean_x += wi * obs[i].x;
                mean_y += wi * obs[i].y;
            }
            if (!(wg > 0.0) || !std::isfinite(wg)) {
                res.reason = "zero total weight in patch";
                return res;
            }
            total_w += wg;
            const double inv_wg = 1.0 / wg;
            for (int j = 0; j < 18; ++j)
                mean_a[j] *= inv_wg;
            mean_x *= inv_wg;
            mean_y *= inv_wg;

            for (std::size_t i : groups[g]) {
                const double sw = std::sqrt(w[i]);
                const auto &ai = A[i];
                for (int j = 0; j < 18; ++j)
                    Aw_flat[static_cast<std::size_t>(j) * n_rows + i] = sw * (ai[j] - mean_a[j]);
                Bw_flat[i] = sw * (obs[i].x - mean_x);
                Bw_flat[n_rows + i] = sw * (obs[i].y - mean_y);
            }
        }

        if (add_ridge) {
            // Penalize the 6 cubic coefficients theta[3*m + 2] (for m = 0..5).
            // Scaling by sqrt(ridge_cubic * (total_w / n_patches)) keeps penalty
            // invariant to observation count and overall confidence scale.
            for (int j = 0; j < 18; ++j)
                for (std::size_t r = n_obs; r < n_rows; ++r)
                    Aw_flat[static_cast<std::size_t>(j) * n_rows + r] = 0.0;
            for (std::size_t r = n_obs; r < n_rows; ++r) {
                Bw_flat[r] = 0.0;
                Bw_flat[n_rows + r] = 0.0;
            }
            const double pen = std::sqrt(ridge_cubic * (total_w / static_cast<double>(n_patches)));
            for (int m = 0; m < 6; ++m) {
                Aw_flat[static_cast<std::size_t>(3 * m + 2) * n_rows + n_obs + static_cast<std::size_t>(m)] = pen;
            }
        }

        std::string qr_reason;
        if (!detail::solveQRFlat(Aw_flat, Bw_flat, n_rows, 18, 2, new_theta_flat, qr_reason)) {
            if (it == 0) {
                res.reason = qr_reason;
                return res;
            }
            // Keep previous converged iterate if a later IRLS reweight became singular.
            break;
        }
        theta_flat.swap(new_theta_flat);

        // Recover optimal per-patch nuisance intercepts c_p = mean_y - mean_a^T * theta.
        for (std::size_t g = 0; g < n_patches; ++g) {
            double wg = 0.0;
            double sx_r = 0.0, sy_r = 0.0;
            for (std::size_t i : groups[g]) {
                double fx = 0.0, fy = 0.0;
                const auto &ai = A[i];
                for (int j = 0; j < 18; ++j) {
                    fx += ai[j] * theta_flat[j];
                    fy += ai[j] * theta_flat[18 + j];
                }
                const double wi = w[i];
                wg += wi;
                sx_r += wi * (obs[i].x - fx);
                sy_r += wi * (obs[i].y - fy);
            }
            patch_nuisance[g][0] = sx_r / wg;
            patch_nuisance[g][1] = sy_r / wg;
        }

        // Compute joint 2D radial nuisance-adjusted residuals.
        double max_r = 0.0;
        for (std::size_t i = 0; i < n_obs; ++i) {
            double fx = 0.0, fy = 0.0;
            const auto &ai = A[i];
            for (int j = 0; j < 18; ++j) {
                fx += ai[j] * theta_flat[j];
                fy += ai[j] * theta_flat[18 + j];
            }
            const int g = obs_group[i];
            const double rx = obs[i].x - fx - patch_nuisance[g][0];
            const double ry = obs[i].y - fy - patch_nuisance[g][1];
            const double r = std::sqrt(rx * rx + ry * ry);
            r_mag[i] = r;
            if (r > max_r) max_r = r;
        }

        // Robust scale estimate via MAD of 2D residual magnitudes.
        // Note: for isotropic 2D Gaussian noise with std s per axis, median(r) = 1.1774*s,
        // so 0.8493 * median(r) estimates per-axis sigma (or 1.4826 * MAD for 1D).
        // Using max(sigma_floor, median(r) / 1.1774) avoids rejecting near-exact fits.
        const double med_r = detail::medianCopy(r_mag);
        const double sigma = std::max(sigma_floor_px, med_r / 1.1774100225154747);
        last_sigma = sigma;

        if (!use_irls || max_r <= sigma_floor_px || it + 1 == n_iters) {
            int outliers = 0;
            if (use_irls) {
                const double thresh = huber_k * sigma;
                for (double r : r_mag) {
                    if (r > thresh) ++outliers;
                }
            }
            last_outliers = outliers;
            break;
        }

        const double thresh = huber_k * sigma;
        int outliers = 0;
        double max_dw = 0.0;
        for (std::size_t i = 0; i < n_obs; ++i) {
            double hw = 1.0;
            if (r_mag[i] > thresh) {
                hw = thresh / r_mag[i];
                ++outliers;
            }
            const double new_wi = w_conf[i] * hw;
            max_dw = std::max(max_dw, std::abs(new_wi - w[i]));
            w[i] = new_wi;
        }
        last_outliers = outliers;
        if (max_dw < 1e-4)
            break;
    }

    // Convert theta (in tau = z / T) back to original z coordinates.
    const double invT = 1.0 / T;
    const double invT2 = invT * invT;
    const double invT3 = invT2 * invT;
    for (int m = 0; m < 6; ++m) {
        res.coeff_x[3 * m + 0] = theta_flat[3 * m + 0] * invT;
        res.coeff_x[3 * m + 1] = theta_flat[3 * m + 1] * invT2;
        res.coeff_x[3 * m + 2] = theta_flat[3 * m + 2] * invT3;
        res.coeff_y[3 * m + 0] = theta_flat[18 + 3 * m + 0] * invT;
        res.coeff_y[3 * m + 1] = theta_flat[18 + 3 * m + 1] * invT2;
        res.coeff_y[3 * m + 2] = theta_flat[18 + 3 * m + 2] * invT3;
    }

    // Compute diagnostics across all observations in obs_in (nuisance=0 for any dropped patch).
    res.nuisance.assign(obs_in.size(), {0.0, 0.0});
    double ss_raw_x = 0.0, ss_raw_y = 0.0;
    double ss_nui_x = 0.0, ss_nui_y = 0.0;
    double ss_w_x = 0.0, ss_w_y = 0.0;
    double sum_w = 0.0;
    for (std::size_t i = 0; i < n_obs; ++i) {
        double fx = 0.0, fy = 0.0;
        const auto &ai = A[i];
        for (int j = 0; j < 18; ++j) {
            fx += ai[j] * theta_flat[j];
            fy += ai[j] * theta_flat[18 + j];
        }
        const int g = obs_group[i];
        res.nuisance[orig_indices[i]] = patch_nuisance[g];
        const double rrx = obs[i].x - fx;
        const double rry = obs[i].y - fy;
        const double rnx = rrx - patch_nuisance[g][0];
        const double rny = rry - patch_nuisance[g][1];
        ss_raw_x += rrx * rrx;
        ss_raw_y += rry * rry;
        ss_nui_x += rnx * rnx;
        ss_nui_y += rny * rny;
        ss_w_x += w[i] * rnx * rnx;
        ss_w_y += w[i] * rny * rny;
        sum_w += w[i];
    }
    res.rms_raw_x = std::sqrt(ss_raw_x / static_cast<double>(n_obs));
    res.rms_raw_y = std::sqrt(ss_raw_y / static_cast<double>(n_obs));
    res.rms_nuisance_x = std::sqrt(ss_nui_x / static_cast<double>(n_obs));
    res.rms_nuisance_y = std::sqrt(ss_nui_y / static_cast<double>(n_obs));
    res.rms_weighted_x = std::sqrt(ss_w_x / std::max(1e-30, sum_w));
    res.rms_weighted_y = std::sqrt(ss_w_y / std::max(1e-30, sum_w));
    res.robust_sigma_px = last_sigma;
    res.n_outliers_downweighted = last_outliers;
    res.irls_iters = last_iter;
    res.ok = true;
    return res;
}

inline LocalFitResultV2 fitLocalModelB2IRLS(const std::vector<LocalObsV2> &obs_in,
                                            int n_frames,
                                            int max_irls_iters = 8,
                                            double huber_k = 2.4477,
                                            double sigma_floor_px = 0.05,
                                            double small_n_cubic_ridge = -1.0) {
    return fitLocalModelV2(obs_in, n_frames, FIT_HUBER, max_irls_iters,
                           huber_k, sigma_floor_px, small_n_cubic_ridge);
}

} // namespace MotionEngineV2

#endif // MOTION_ENGINE_V2_H_
