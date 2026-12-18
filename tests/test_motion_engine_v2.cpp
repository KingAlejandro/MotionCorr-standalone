// SPDX-License-Identifier: GPL-2.0-or-later
#include "src/motion_engine_v2.h"

#include <array>
#include <cassert>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <random>
#include <vector>

static void expectNear(double actual, double expected, double tol, const char *label) {
    if (!std::isfinite(actual) || std::abs(actual - expected) > tol) {
        std::cerr << "FAIL [" << label << "]: actual=" << actual
                  << " expected=" << expected << " tol=" << tol << std::endl;
        std::exit(1);
    }
}

static void expectTrue(bool cond, const char *label) {
    if (!cond) {
        std::cerr << "FAIL [" << label << "]" << std::endl;
        std::exit(1);
    }
}

static double evalPoly(const std::array<double, 18> &c, double u, double v, double z) {
    const double s[6] = {1.0, u, u * u, v, v * v, u * v};
    const double z2 = z * z, z3 = z2 * z;
    double out = 0.0;
    for (int m = 0; m < 6; ++m) {
        out += s[m] * (c[3 * m + 0] * z + c[3 * m + 1] * z2 + c[3 * m + 2] * z3);
    }
    return out;
}

static void testIsotropicGeometry() {
    // Square 4096x4096 with B=150: both axes should reach <= 1e-8 cleanly.
    const auto g = MotionEngineV2::isotropicCcfGeometry(4096, 4096, 150.0, 0.0);
    expectTrue(g.ccf_nx == g.ccf_ny, "square ccf_nx == ccf_ny");
    expectTrue(g.ccf_nx == 2048, "4096 B=150 gives ccf_nx=2048 (no 1% Y Gibbs cutoff)");
    const double kx_max = (g.ccf_nx / 2.0) / 4096.0;
    const double ky_max = (g.ccf_ny / 2.0) / 4096.0;
    const double wx = std::exp(-2.0 * 150.0 * kx_max * kx_max);
    const double wy = std::exp(-2.0 * 150.0 * ky_max * ky_max);
    expectTrue(wx <= 1e-8 && wy <= 1e-8, "both X and Y boundaries attenuate to <= 1e-8");
    expectNear(wx, wy, 1e-15, "isotropic boundary attenuation X == Y");

    // Non-square 5760x4092: both X and Y attenuate cleanly to <= 1e-8.
    const auto ns = MotionEngineV2::isotropicCcfGeometry(5760, 4092, 150.0, 0.0);
    const double nkx = (ns.ccf_nx / 2.0) / 5760.0;
    const double nky = (ns.ccf_ny / 2.0) / 4092.0;
    expectTrue(std::exp(-2.0 * 150.0 * nkx * nkx) <= 1e-8, "nonsquare X <= 1e-8");
    expectTrue(std::exp(-2.0 * 150.0 * nky * nky) <= 1e-8, "nonsquare Y <= 1e-8");

    // Full-window coarse capture geometry covers nearly half detector width.
    const auto fw = MotionEngineV2::isotropicCcfGeometry(512, 512, 150.0, 1.0, 50, true);
    expectTrue(fw.search_range == 255, "full_window search_range=255 for 512");
}

static void testSubpixelGuard() {
    // Clean symmetric parabola centered at +0.25.
    const double vc = 10.0 - 0.25 * 0.25;
    const double vn = 10.0 - (-1.25) * (-1.25);
    const double vp = 10.0 - (0.75) * (0.75);
    expectNear(MotionEngineV2::guardedSubpixelOffset(vn, vc, vp), 0.25, 1e-12, "exact +0.25 parabola");

    // Non-concave (flat / upward bowl) must return 0.0.
    expectNear(MotionEngineV2::guardedSubpixelOffset(5.0, 5.0, 5.0), 0.0, 1e-15, "flat returns 0");
    expectNear(MotionEngineV2::guardedSubpixelOffset(6.0, 5.0, 7.0), 0.0, 1e-15, "convex returns 0");

    // Out-of-cell jump (|delta| > 0.5) must return 0.0.
    // vn=8.0, vc=10.0, vp=10.2 -> denom=-1.8 < 0, delta = -0.5*(2.2)/(-1.8) = +0.6111 > 0.5
    expectNear(MotionEngineV2::guardedSubpixelOffset(8.0, 10.0, 10.2), 0.0, 1e-15, "out-of-cell returns 0");
    // Symmetric negative out-of-cell jump: delta = -0.6111 < -0.5
    expectNear(MotionEngineV2::guardedSubpixelOffset(10.2, 10.0, 8.0), 0.0, 1e-15, "negative out-of-cell returns 0");
}

static void testPerAxisClamp() {
    int x0, x1, y0, y1;
    float fx, fy;
    // Left border out, Y strictly interior: must preserve fy = 0.4!
    MotionEngineV2::clampBilinearCoords(-0.3, 100.4, 256, 256, x0, x1, y0, y1, fx, fy);
    expectTrue(x0 == 0 && x1 == 1, "left clamp x0=0,x1=1");
    expectNear(fx, 0.0, 1e-6, "left clamp fx=0");
    expectTrue(y0 == 100 && y1 == 101, "interior y0=100,y1=101");
    expectNear(fy, 0.4, 1e-6, "interior fy=0.4 preserved");

    // Right border out, Y interior: x0=254, x1=255, fx=1.0, fy=0.7.
    MotionEngineV2::clampBilinearCoords(257.2, 42.7, 256, 256, x0, x1, y0, y1, fx, fy);
    expectTrue(x0 == 254 && x1 == 255, "right clamp x0=254,x1=255");
    expectNear(fx, 1.0, 1e-6, "right clamp fx=1.0");
    expectTrue(y0 == 42 && y1 == 43, "right-border interior y");
    expectNear(fy, 0.7, 1e-6, "right-border interior fy=0.7 preserved");

    // Bottom corner both out.
    MotionEngineV2::clampBilinearCoords(260.0, -5.0, 256, 256, x0, x1, y0, y1, fx, fy);
    expectTrue(x0 == 254 && x1 == 255 && fx == 1.0f, "corner x");
    expectTrue(y0 == 0 && y1 == 1 && fy == 0.0f, "corner y");
}

static void testB2IRLSExactAndNuissanceAndOutlier() {
    const int n_frames = 40;
    const double T = n_frames - 1;
    std::array<double, 18> true_cx{}, true_cy{};
    // Realistic coefficients in tau = z / T units, converted to z units.
    const double tx[18] = {
        0.0, 0.0, 0.0,
        3.0, 0.9, -0.9,
        4.0, 1.2, -1.2,
       -2.0, -0.6, 0.6,
        0.0, 0.0, 0.0,
        2.0, 0.6, -0.6
    };
    const double ty[18] = {
        0.0, 0.0, 0.0,
       -2.0, 0.4, -0.4,
        0.0, 0.0, 0.0,
       -3.0, 0.6, -0.6,
        3.0, -0.6, 0.6,
       -1.0, 0.2, -0.2
    };
    for (int m = 0; m < 6; ++m) {
        true_cx[3 * m + 0] = tx[3 * m + 0] / T;
        true_cx[3 * m + 1] = tx[3 * m + 1] / (T * T);
        true_cx[3 * m + 2] = tx[3 * m + 2] / (T * T * T);
        true_cy[3 * m + 0] = ty[3 * m + 0] / T;
        true_cy[3 * m + 1] = ty[3 * m + 1] / (T * T);
        true_cy[3 * m + 2] = ty[3 * m + 2] / (T * T * T);
    }

    std::vector<MotionEngineV2::LocalObsV2> obs;
    std::mt19937 rng(42);
    std::uniform_real_distribution<double> nuis_dist(-1.5, 1.5);
    std::vector<double> patch_nuis_x, patch_nuis_y;

    for (int iy = 0; iy < 5; ++iy) {
        for (int ix = 0; ix < 5; ++ix) {
            const double u = (ix + 0.5) / 5.0 - 0.5;
            const double v = (iy + 0.5) / 5.0 - 0.5;
            const double cx = nuis_dist(rng);
            const double cy = nuis_dist(rng);
            patch_nuis_x.push_back(cx);
            patch_nuis_y.push_back(cy);
            for (int f = 0; f < n_frames; ++f) {
                MotionEngineV2::LocalObsV2 o;
                o.u = u; o.v = v; o.z = static_cast<double>(f);
                o.x = evalPoly(true_cx, u, v, o.z) + cx;
                o.y = evalPoly(true_cy, u, v, o.z) + cy;
                o.conf = 1.0;
                obs.push_back(o);
            }
        }
    }

    // 1. Exact recovery in presence of large per-patch nuisance intercepts.
    const auto fit_exact = MotionEngineV2::fitLocalModelB2IRLS(obs, n_frames);
    expectTrue(fit_exact.ok, "B2+IRLS exact fit ok");
    double max_err = 0.0;
    for (int iy = 0; iy < 5; ++iy) {
        for (int ix = 0; ix < 5; ++ix) {
            const double u = (ix + 0.5) / 5.0 - 0.5;
            const double v = (iy + 0.5) / 5.0 - 0.5;
            for (int f = 0; f < n_frames; ++f) {
                const double ex = evalPoly(fit_exact.coeff_x, u, v, f) - evalPoly(true_cx, u, v, f);
                const double ey = evalPoly(fit_exact.coeff_y, u, v, f) - evalPoly(true_cy, u, v, f);
                max_err = std::max(max_err, std::hypot(ex, ey));
            }
        }
    }
    expectTrue(max_err < 1e-9, "B2+IRLS recovers true field despite +/-1.5px patch nuisance");

    // 2. Single 15-px peak-flip outlier must be robustly rejected (< 0.1 px error).
    auto obs_out = obs;
    // Corrupt last frame of corner patch (0,0) by 15 px.
    obs_out[n_frames - 1].x += 15.0;
    obs_out[n_frames - 1].y -= 12.0;
    const auto fit_out = MotionEngineV2::fitLocalModelB2IRLS(obs_out, n_frames);
    expectTrue(fit_out.ok, "B2+IRLS outlier fit ok");
    expectTrue(fit_out.n_outliers_downweighted >= 1, "outlier was downweighted");
    double max_err_out = 0.0;
    for (int iy = 0; iy < 5; ++iy) {
        for (int ix = 0; ix < 5; ++ix) {
            const double u = (ix + 0.5) / 5.0 - 0.5;
            const double v = (iy + 0.5) / 5.0 - 0.5;
            for (int f = 0; f < n_frames; ++f) {
                const double ex = evalPoly(fit_out.coeff_x, u, v, f) - evalPoly(true_cx, u, v, f);
                const double ey = evalPoly(fit_out.coeff_y, u, v, f) - evalPoly(true_cy, u, v, f);
                max_err_out = std::max(max_err_out, std::hypot(ex, ey));
            }
        }
    }
    expectTrue(max_err_out < 0.05, "single 15px outlier perturbs fitted field by < 0.05 px");

    // 3. Small-N (N=5) noisy control with automatic cubic ridge stays bounded.
    std::vector<MotionEngineV2::LocalObsV2> obs_n5;
    std::normal_distribution<double> noise(0.0, 0.3);
    for (int iy = 0; iy < 3; ++iy) {
        for (int ix = 0; ix < 3; ++ix) {
            const double u = (ix + 0.5) / 3.0 - 0.5;
            const double v = (iy + 0.5) / 3.0 - 0.5;
            for (int f = 0; f < 5; ++f) {
                MotionEngineV2::LocalObsV2 o;
                o.u = u; o.v = v; o.z = static_cast<double>(f);
                o.x = noise(rng) + ((ix == 0 && iy == 0 && f == 4) ? 14.0 : 0.0);
                o.y = noise(rng) + ((ix == 0 && iy == 0 && f == 4) ? -8.0 : 0.0);
                o.conf = (ix == 0 && iy == 0 && f == 4) ? 0.1 : 1.0;
                obs_n5.push_back(o);
            }
        }
    }
    const auto fit_n5 = MotionEngineV2::fitLocalModelB2IRLS(obs_n5, 5);
    expectTrue(fit_n5.ok, "N=5 noisy fit ok");
    expectTrue(fit_n5.ridge_cubic > 0.0, "small-N automatic cubic ridge enabled");
    double max_n5 = 0.0;
    for (int iy = 0; iy < 3; ++iy) {
        for (int ix = 0; ix < 3; ++ix) {
            const double u = (ix + 0.5) / 3.0 - 0.5;
            const double v = (iy + 0.5) / 3.0 - 0.5;
            for (int f = 0; f < 5; ++f) {
                max_n5 = std::max(max_n5, std::hypot(evalPoly(fit_n5.coeff_x, u, v, f),
                                                     evalPoly(fit_n5.coeff_y, u, v, f)));
            }
        }
    }
    expectTrue(max_n5 < 2.0, "N=5 noisy outlier stays bounded (< 2 px instead of 15+ px)");
}

static void testVelocityAndBlurSinc() {
    expectNear(MotionEngineV2::blurSinc(0.0), 1.0, 1e-15, "sinc(0)=1");
    expectNear(MotionEngineV2::blurSinc(1e-6), 1.0 - (M_PI * M_PI * 1e-12) / 6.0, 1e-15, "sinc small");
    expectNear(MotionEngineV2::blurSinc(1.0), 0.0, 1e-15, "sinc(1)=0");
    expectNear(MotionEngineV2::blurSinc(0.5), 2.0 / M_PI, 1e-14, "sinc(0.5)=2/pi");
    expectTrue(MotionEngineV2::blurSinc(1.5) < 0.0, "sinc(1.5) < 0 (phase flip lobe)");

    std::vector<double> sx = {0.0, 4.0, 6.0, 7.0};
    std::vector<double> sy = {0.0, -2.0, -3.0, -3.5};
    std::vector<double> vx, vy;
    MotionEngineV2::computeFrameVelocities(sx, sy, vx, vy);
    expectNear(vx[0], 4.0, 1e-12, "vx[0] forward diff");
    expectNear(vx[1], 3.0, 1e-12, "vx[1] central diff");
    expectNear(vx[2], 1.5, 1e-12, "vx[2] central diff");
    expectNear(vx[3], 1.0, 1e-12, "vx[3] backward diff");
    expectNear(vy[1], -1.5, 1e-12, "vy[1] central diff");
}

static void testSliceNormAndSolveQRFlat() {
    const std::vector<double> normal = {3.0, 4.0};
    expectNear(MotionEngineV2::detail::sliceNorm(normal.data(), normal.size()), 5.0, 1e-14, "sliceNorm normal");
    const std::vector<double> tiny = {3e-200, 4e-200};
    expectNear(MotionEngineV2::detail::sliceNorm(tiny.data(), tiny.size()), 5e-200, 1e-214, "sliceNorm underflow-safe");
    const std::vector<double> huge = {3e200, 4e200};
    expectNear(MotionEngineV2::detail::sliceNorm(huge.data(), huge.size()), 5e200, 1e186, "sliceNorm overflow-safe");
    const std::vector<double> zeros = {0.0, 0.0, 0.0};
    expectNear(MotionEngineV2::detail::sliceNorm(zeros.data(), zeros.size()), 0.0, 0.0, "sliceNorm zeros");

    // Rank-deficient column must be rejected cleanly.
    std::vector<double> a = {1.0, 2.0, 3.0, 2.0, 4.0, 6.0};
    std::vector<double> b = {1.0, 2.0, 3.0};
    std::vector<double> out;
    std::string reason;
    expectTrue(!MotionEngineV2::detail::solveQRFlat(a, b, 3, 2, 1, out, reason), "solveQRFlat rejects rank-deficient matrix");
}

static void testFitModesAndNaNClamp() {
    // NaN / inf / huge values in clampBilinearCoords must saturate cleanly.
    int x0, x1, y0, y1; float fx, fy;
    MotionEngineV2::clampBilinearCoords(std::numeric_limits<double>::quiet_NaN(),
                                        std::numeric_limits<double>::infinity(),
                                        100, 80, x0, x1, y0, y1, fx, fy);
    expectTrue(x0 == 0 && x1 == 1 && fx == 0.0f, "NaN x clamps to 0");
    expectTrue(y0 == 78 && y1 == 79 && fy == 1.0f, "+inf y clamps to ny-1");
    MotionEngineV2::clampBilinearCoords(-1e30, 1e30, 100, 80, x0, x1, y0, y1, fx, fy);
    expectTrue(x0 == 0 && fx == 0.0f && y0 == 78 && fy == 1.0f, "huge +/- values clamp cleanly");

    // Exact polynomial with zero nuisance: OLS, B2_OLS, and HUBER all recover it exactly.
    std::vector<MotionEngineV2::LocalObsV2> obs;
    std::array<double, 18> true_x{}, true_y{};
    true_x[0] = 0.08; true_x[3] = -0.04; true_x[10] = 0.002;
    true_y[0] = -0.06; true_y[9] = 0.05; true_y[15] = 0.03;
    const std::vector<double> us = {-0.4, -0.2, 0.0, 0.2, 0.4};
    const std::vector<double> vs = {-0.4, -0.2, 0.0, 0.2, 0.4};
    for (double u : us) {
        for (double v : vs) {
            const auto s = MotionEngineV2::detail::spatialBasis(u, v);
            for (int z = 0; z < 16; ++z) {
                const double z2 = (double)z * z, z3 = z2 * z;
                double x = 0.0, y = 0.0;
                for (int m = 0; m < 6; ++m) {
                    x += s[m] * (true_x[3*m]*z + true_x[3*m+1]*z2 + true_x[3*m+2]*z3);
                    y += s[m] * (true_y[3*m]*z + true_y[3*m+1]*z2 + true_y[3*m+2]*z3);
                }
                obs.push_back({u, v, (double)z, x, y, 0.5 + 0.1 * (z % 4)});
            }
        }
    }
    for (auto mode : {MotionEngineV2::FIT_OLS, MotionEngineV2::FIT_B2_OLS, MotionEngineV2::FIT_HUBER}) {
        const auto fit = MotionEngineV2::fitLocalModelV2(obs, 16, mode);
        expectTrue(fit.ok, "fitLocalModelV2 exact ok");
        for (int j = 0; j < 18; ++j) {
            expectNear(fit.coeff_x[j], true_x[j], 1e-10, "exact coeff_x");
            expectNear(fit.coeff_y[j], true_y[j], 1e-10, "exact coeff_y");
        }
        if (mode != MotionEngineV2::FIT_HUBER)
            expectTrue(fit.irls_iters == 1 && fit.n_outliers_downweighted == 0, "non-Huber runs 1 pass with 0 downweighted");
    }

    // Steep edge patch with low conf (mirrors real ice-edge curling on 20170629_00025):
    // OLS retains the measurement more strongly than B2+conf+IRLS.
    auto obs_edge = obs;
    for (auto &o : obs_edge) {
        if (o.u == 0.4 && o.v == -0.4) {
            o.x -= 0.35 * o.z;
            o.conf = 0.4;
        }
    }
    const auto f_ols = MotionEngineV2::fitLocalModelV2(obs_edge, 16, MotionEngineV2::FIT_OLS);
    const auto f_b2 = MotionEngineV2::fitLocalModelV2(obs_edge, 16, MotionEngineV2::FIT_B2_OLS);
    const auto f_hub = MotionEngineV2::fitLocalModelV2(obs_edge, 16, MotionEngineV2::FIT_HUBER);
    expectTrue(f_ols.ok && f_b2.ok && f_hub.ok, "edge fits ok");
    auto evalX = [](const MotionEngineV2::LocalFitResultV2 &f, double u, double v, double z) {
        const auto s = MotionEngineV2::detail::spatialBasis(u, v);
        const double z2 = z * z, z3 = z2 * z;
        double x = 0.0;
        for (int m = 0; m < 6; ++m) x += s[m] * (f.coeff_x[3*m]*z + f.coeff_x[3*m+1]*z2 + f.coeff_x[3*m+2]*z3);
        return x;
    };
    const double x_ols = evalX(f_ols, 0.4, -0.4, 10.0);
    const double x_b2 = evalX(f_b2, 0.4, -0.4, 10.0);
    const double x_hub = evalX(f_hub, 0.4, -0.4, 10.0);
    expectTrue(x_ols < x_hub && x_b2 < x_hub, "OLS/B2_OLS preserve steep edge motion better than Huber");
}

int main() {
    testIsotropicGeometry();
    testSubpixelGuard();
    testPerAxisClamp();
    testB2IRLSExactAndNuissanceAndOutlier();
    testVelocityAndBlurSinc();
    testSliceNormAndSolveQRFlat();
    testFitModesAndNaNClamp();
    std::cout << "test_motion_engine_v2: ALL PASSED" << std::endl;
    return 0;
}
