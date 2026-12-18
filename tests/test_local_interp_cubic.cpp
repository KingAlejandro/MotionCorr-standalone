// --local_interp cubic (Keys a = -0.5) on the CPU local warp.
//
// 1. Kernel: weights sum to one and reproduce quadratics.
// 2. Production warp (realSpaceInterpolation_ThirdOrderPolynomial and the
//    _withoutsum variant used for unweighted sums): with a constant sub-pixel
//    model shift, a quadratic image is reproduced exactly by cubic at interior
//    pixels, while bilinear is not -- so the test fails if the flag does not
//    reach the warp. Border pixels take the unchanged nearest-pixel fallback.
// 3. Default path: with the flag off, the warp equals an independent double
//    bilinear oracle bit for bit, so the default product is unchanged.
// 4. Transfer: for a periodic sinusoid at 0.25 cycles/px shifted by half a
//    pixel, cubic keeps amplitude 0.884 where bilinear keeps 0.707.
#include "src/motioncorr_runner.h"
#include "src/local_interp.h"
#include <cmath>
#include <cstdio>
#include <cstring>
#include <sstream>
#include <stdexcept>
#include <vector>

struct MotioncorrRunnerTestAccess {
    static void sum(MotioncorrRunner &r, Image<float> &out, std::vector<Image<float>> &frames,
                    MotionModel *model, std::ostream &log) {
        r.realSpaceInterpolation(out, frames, model, log);
    }
    static void materialize(MotioncorrRunner &r, std::vector<Image<float>> &out,
                            std::vector<Image<float>> &frames, MotionModel *model, std::ostream &log) {
        r.realSpaceInterpolation_withoutsum(out, frames, model, log, 0);
    }
};

static int failures = 0;
static void check(bool ok, const char *what) {
    std::printf("%s: %s\n", ok ? "PASS" : "FAIL", what);
    if (!ok) failures++;
}

// Frame 0 has zero model shift; frame 1 is shifted by (sx, sy) everywhere.
static ThirdOrderPolynomialModel constantShift(double sx, double sy) {
    ThirdOrderPolynomialModel m;
    m.coeffX.initZeros(18);
    m.coeffY.initZeros(18);
    m.coeffX(0) = sx;
    m.coeffY(0) = sy;
    return m;
}

// Warp of `img` as frame 1 (frame 0 zero), via the summing entry point.
static std::vector<float> warp(bool cubic, const std::vector<float> &img, int nx, int ny,
                               ThirdOrderPolynomialModel &model, bool withoutsum) {
    MotioncorrRunner r;
    r.n_threads = 2;
    r.local_interp_cubic = cubic;
    std::vector<Image<float>> frames(2);
    frames[0]().initZeros(ny, nx);
    frames[1]().initZeros(ny, nx);
    std::memcpy(frames[1]().data, img.data(), img.size() * sizeof(float));
    std::ostringstream log;
    std::vector<float> out(img.size());
    if (withoutsum) {
        std::vector<Image<float>> aligned(2);
        aligned[0]().initZeros(ny, nx);
        aligned[1]().initZeros(ny, nx);
        MotioncorrRunnerTestAccess::materialize(r, aligned, frames, &model, log);
        std::memcpy(out.data(), aligned[1]().data, out.size() * sizeof(float));
    } else {
        Image<float> sum;
        sum().initZeros(ny, nx);
        MotioncorrRunnerTestAccess::sum(r, sum, frames, &model, log);
        std::memcpy(out.data(), sum().data, out.size() * sizeof(float));
    }
    return out;
}

int main() {
    try {
        // 1. Kernel properties.
        double worst_sum = 0, worst_quad = 0;
        for (int i = 0; i <= 100; i++) {
            const double t = i / 100.0 * 0.999;
            double w[4];
            keysCubicWeights(t, w);
            worst_sum = std::max(worst_sum, std::abs(w[0] + w[1] + w[2] + w[3] - 1.0));
            double q = 0;
            for (int k = 0; k < 4; k++) { const double x = k - 1.0; q += w[k] * (x * x - 3 * x + 2); }
            worst_quad = std::max(worst_quad, std::abs(q - (t * t - 3 * t + 2)));
        }
        check(worst_sum < 1e-14, "Keys weights sum to one");
        check(worst_quad < 1e-13, "Keys weights reproduce a quadratic");

        // 2. Production warp on a quadratic image with a constant sub-pixel shift.
        const int nx = 48, ny = 40;
        const double sx = 0.37, sy = -0.29;
        std::vector<float> quad((size_t)nx * ny);
        for (int y = 0; y < ny; y++)
            for (int x = 0; x < nx; x++)
                quad[(size_t)y * nx + x] = (float)(0.01 * x * x + 0.02 * y * y - 0.015 * x * y + 0.3 * x);
        ThirdOrderPolynomialModel model = constantShift(sx, sy);
        for (bool withoutsum : {false, true}) {
            const std::vector<float> c = warp(true, quad, nx, ny, model, withoutsum);
            const std::vector<float> b = warp(false, quad, nx, ny, model, withoutsum);
            double err_c = 0, err_b = 0, border_diff = 0;
            for (int y = 0; y < ny; y++)
                for (int x = 0; x < nx; x++) {
                    // Source coordinate; frame 1 has z = 1, so the shift is (sx, sy).
                    const double xs = x - sx, ys = y - sy;
                    const bool interior = xs >= 1 && xs <= nx - 3 && ys >= 1 && ys <= ny - 3;
                    const bool border = !(std::floor(xs) >= 0 && std::floor(xs) <= nx - 2 &&
                                          std::floor(ys) >= 0 && std::floor(ys) <= ny - 2);
                    const size_t i = (size_t)y * nx + x;
                    if (interior) {
                        const double truth = 0.01 * xs * xs + 0.02 * ys * ys - 0.015 * xs * ys + 0.3 * xs;
                        err_c = std::max(err_c, std::abs(c[i] - truth));
                        err_b = std::max(err_b, std::abs(b[i] - truth));
                    }
                    if (border) border_diff = std::max(border_diff, (double)std::abs(c[i] - b[i]));
                }
            std::printf("  %s: max interior error cubic %.3g, bilinear %.3g\n",
                        withoutsum ? "withoutsum" : "sum", err_c, err_b);
            check(err_c < 2e-5, withoutsum ? "cubic reproduces the quadratic (unweighted warp)" : "cubic reproduces the quadratic (DW warp)");
            check(err_b > 1e-3, withoutsum ? "bilinear does not (flag reaches the unweighted warp)" : "bilinear does not (flag reaches the DW warp)");
            check(border_diff == 0, "border pixels keep the nearest-pixel fallback");
        }

        // 3. Default path equals an independent double bilinear oracle bit for bit.
        {
            std::vector<float> img((size_t)nx * ny);
            for (size_t i = 0; i < img.size(); i++) img[i] = (float)std::sin(0.37 * i) * 100.f + (float)(i % 7);
            const std::vector<float> b = warp(false, img, nx, ny, model, false);
            bool same = true;
            for (int y = 0; y < ny && same; y++)
                for (int x = 0; x < nx; x++) {
                    const double xt = x - sx, yt = y - sy;
                    int x0 = (int)std::floor(xt), y0 = (int)std::floor(yt);
                    float expect;
                    if (x0 < 0 || y0 < 0 || x0 >= nx - 1 || y0 >= ny - 1) {
                        x0 = x0 < 0 ? 0 : (x0 >= nx - 1 ? nx - 1 : x0);
                        y0 = y0 < 0 ? 0 : (y0 >= ny - 1 ? ny - 1 : y0);
                        expect = img[(size_t)y0 * nx + x0];
                    } else {
                        const double fx = xt - x0, fy = yt - y0;
                        const double d00 = img[(size_t)y0 * nx + x0], d01 = img[(size_t)y0 * nx + x0 + 1];
                        const double d10 = img[(size_t)(y0 + 1) * nx + x0], d11 = img[(size_t)(y0 + 1) * nx + x0 + 1];
                        const double dx0 = d00 + (d01 - d00) * fx, dx1 = d10 + (d11 - d10) * fx;
                        expect = (float)(0.0f + (dx0 + (dx1 - dx0) * fy));
                    }
                    if (std::memcmp(&expect, &b[(size_t)y * nx + x], sizeof(float)) != 0) { same = false; break; }
                }
            check(same, "default (bilinear) warp matches the double bilinear oracle bit for bit");
        }

        // 4. Half-pixel transfer of a 0.25 cycles/px sinusoid (periodic in x).
        {
            const int n = 64, m = 16;
            std::vector<float> img((size_t)n * m);
            for (int y = 0; y < m; y++)
                for (int x = 0; x < n; x++) img[(size_t)y * n + x] = (float)std::cos(2 * M_PI * 0.25 * x);
            ThirdOrderPolynomialModel half = constantShift(0.5, 0.0);
            double amp[2];
            for (int k = 0; k < 2; k++) {
                const std::vector<float> o = warp(k == 0, img, n, m, half, false);
                // Projection onto the shifted sinusoid over interior columns.
                double num = 0, den = 0;
                for (int x = 4; x < n - 4; x++) {
                    const double ref = std::cos(2 * M_PI * 0.25 * (x - 0.5));
                    num += o[(size_t)8 * n + x] * ref;
                    den += ref * ref;
                }
                amp[k] = num / den;
            }
            std::printf("  half-pixel amplitude at 0.25 cycles/px: cubic %.4f, bilinear %.4f\n", amp[0], amp[1]);
            check(std::abs(amp[0] - 0.8839) < 2e-3, "cubic half-pixel transfer is 0.884");
            check(std::abs(amp[1] - 0.7071) < 2e-3, "bilinear half-pixel transfer is 0.707");
        }
    } catch (const std::exception &e) {
        std::printf("FAIL: exception %s\n", e.what());
        return 1;
    }
    std::printf("%s\n", failures ? "LOCAL_INTERP_CUBIC FAILED" : "LOCAL_INTERP_CUBIC OK");
    return failures ? 1 : 0;
}
