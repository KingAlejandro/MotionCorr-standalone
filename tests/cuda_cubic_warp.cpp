// SPDX-License-Identifier: GPL-2.0-or-later
// Verify CPU vs CUDA parity for --local_interp cubic in both v1 and v2 warps,
// plus non-finite/border-safe clamping under v2 cubic and v2 bilinear.

#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/local_interp.h"
#include "src/micrograph_model.h"
#include "src/motion_engine_v2.h"
#include "src/warp_floor.h"

#include <cmath>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <sstream>
#include <vector>

static void require(bool cond, const char *msg) {
    if (!cond) {
        std::cerr << "FAIL: " << msg << std::endl;
        std::exit(1);
    }
}

static std::vector<Image<float> > makeTestFrames(int nx, int ny, int n_frames) {
    std::vector<Image<float> > frames(n_frames);
    for (int f = 0; f < n_frames; ++f) {
        frames[f]().reshape(ny, nx);
        for (int y = 0; y < ny; ++y) {
            for (int x = 0; x < nx; ++x) {
                const double v = std::sin(0.27 * x + 0.19 * f) * std::cos(0.23 * y - 0.11 * f)
                               + 0.01 * (x - 0.5 * nx) + 0.005 * (y - 0.5 * ny) + 0.3 * f;
                DIRECT_A2D_ELEM(frames[f](), y, x) = (float)v;
            }
        }
    }
    return frames;
}

static ThirdOrderPolynomialModel makeModel() {
    ThirdOrderPolynomialModel m;
    m.coeffX.resize(18);
    m.coeffY.resize(18);
    m.coeffX.initZeros();
    m.coeffY.initZeros();
    m.coeffX(0) = 0.731; m.coeffX(1) = -0.05; m.coeffX(3) = 1.4; m.coeffX(15) = -0.8;
    m.coeffY(0) = -0.61; m.coeffY(1) = 0.04;  m.coeffY(9) = 1.2; m.coeffY(6) = 0.5;
    return m;
}

static void cpuV1Cubic(const std::vector<Image<float> > &frames, const ThirdOrderPolynomialModel &model, Image<float> &out) {
    const int n_frames = (int)frames.size();
    const int nx = XSIZE(frames[0]()), ny = YSIZE(frames[0]());
    out().reshape(ny, nx);
    out().initZeros();
    for (int f = 0; f < n_frames; ++f) {
        const double z = f, z2 = z * z, z3 = z * z2;
        double cx[6], cy[6];
        for (int i = 0; i < 6; ++i) {
            const int c = 3 * i;
            cx[i] = model.coeffX(c) * z + model.coeffX(c + 1) * z2 + model.coeffX(c + 2) * z3;
            cy[i] = model.coeffY(c) * z + model.coeffY(c + 1) * z2 + model.coeffY(c + 2) * z3;
        }
        for (int iy = 0; iy < ny; ++iy) {
            const double y = (double)iy / ny - 0.5;
            for (int ix = 0; ix < nx; ++ix) {
                const double x = (double)ix / nx - 0.5;
                const double xf = cx[0] + (cx[1] + cx[2] * x) * x + (cx[3] + cx[4] * y + cx[5] * x) * y;
                const double yf = cy[0] + (cy[1] + cy[2] * x) * x + (cy[3] + cy[4] * y + cy[5] * x) * y;
                const double xt = (double)ix - xf, yt = (double)iy - yf;
                int x0 = mc_warp::floorToInt(xt);
                int y0 = mc_warp::floorToInt(yt);
                const int x1 = x0 + 1, y1 = y0 + 1;
                bool valid = true;
                if (x0 < 0 || x1 < 0) { x0 = 0; valid = false; }
                if (y0 < 0 || y1 < 0) { y0 = 0; valid = false; }
                if (x1 >= nx || x0 >= nx - 1) { x0 = nx - 1; valid = false; }
                if (y1 >= ny || y0 >= ny - 1) { y0 = ny - 1; valid = false; }
                const double val = valid
                    ? keysCubicSample(MULTIDIM_ARRAY(frames[f]()), nx, ny, x0, y0, xt - x0, yt - y0)
                    : (double)DIRECT_A2D_ELEM(frames[f](), y0, x0);
                DIRECT_A2D_ELEM(out(), iy, ix) = (float)((double)DIRECT_A2D_ELEM(out(), iy, ix) + val);
            }
        }
    }
}

static void cpuV2Cubic(const std::vector<Image<float> > &frames, const ThirdOrderPolynomialModel &model, Image<float> &out) {
    const int n_frames = (int)frames.size();
    const int nx = XSIZE(frames[0]()), ny = YSIZE(frames[0]());
    out().reshape(ny, nx);
    out().initZeros();
    for (int f = 0; f < n_frames; ++f) {
        const double z = f, z2 = z * z, z3 = z * z2;
        double cx[6], cy[6];
        for (int i = 0; i < 6; ++i) {
            const int c = 3 * i;
            cx[i] = model.coeffX(c) * z + model.coeffX(c + 1) * z2 + model.coeffX(c + 2) * z3;
            cy[i] = model.coeffY(c) * z + model.coeffY(c + 1) * z2 + model.coeffY(c + 2) * z3;
        }
        for (int iy = 0; iy < ny; ++iy) {
            const double y = (double)iy / ny - 0.5;
            for (int ix = 0; ix < nx; ++ix) {
                const double x = (double)ix / nx - 0.5;
                const double xf = cx[0] + (cx[1] + cx[2] * x) * x + (cx[3] + cx[4] * y + cx[5] * x) * y;
                const double yf = cy[0] + (cy[1] + cy[2] * x) * x + (cy[3] + cy[4] * y + cy[5] * x) * y;
                double xs = (double)ix - xf, ys = (double)iy - yf;
                const double mx = (double)(nx - 1), my = (double)(ny - 1);
                if (!(xs >= 0.0)) xs = 0.0; else if (xs > mx) xs = mx;
                if (!(ys >= 0.0)) ys = 0.0; else if (ys > my) ys = my;
                int x0, x1, y0, y1; float fx, fy;
                MotionEngineV2::clampBilinearCoords(xs, ys, nx, ny, x0, x1, y0, y1, fx, fy);
                const double val = keysCubicSample(MULTIDIM_ARRAY(frames[f]()), nx, ny, x0, y0, xs - x0, ys - y0);
                DIRECT_A2D_ELEM(out(), iy, ix) = (float)((double)DIRECT_A2D_ELEM(out(), iy, ix) + val);
            }
        }
    }
}

static double maxAbsDiff(const Image<float> &a, const Image<float> &b) {
    double mx = 0.0;
    for (long i = 0; i < (long)a().nzyxdim; ++i) {
        const double d = std::fabs((double)a().data[i] - (double)b().data[i]);
        if (d > mx) mx = d;
    }
    return mx;
}

int main() {
    const int nx = 48, ny = 40, n_frames = 5;
    auto frames = makeTestFrames(nx, ny, n_frames);
    auto model = makeModel();
    ReconstructionOptions opts;
    opts.cubic = true;
    std::ostringstream log;

    Image<float> cpu1, gpu1, cpu2, gpu2, gpu2_nan;
    gpu1().reshape(ny, nx);
    gpu2().reshape(ny, nx);
    gpu2_nan().reshape(ny, nx);

    cpuV1Cubic(frames, model, cpu1);
    require(cudaRealSpaceInterpolation(gpu1, nullptr, nullptr, frames, &model, 0, log, nullptr, &opts),
            "cudaRealSpaceInterpolation(cubic) succeeded");
    const double d1 = maxAbsDiff(cpu1, gpu1);
    std::cout << "v1 cubic CPU vs CUDA max abs diff = " << d1 << std::endl;
    if (d1 > 1e-6) {
        for (int y = 0; y < ny; ++y)
            for (int x = 0; x < nx; ++x)
                if (std::fabs((double)DIRECT_A2D_ELEM(cpu1(), y, x) - (double)DIRECT_A2D_ELEM(gpu1(), y, x)) > 1e-5) {
                    std::cout << "  first diff at (x=" << x << ",y=" << y << "): cpu="
                              << DIRECT_A2D_ELEM(cpu1(), y, x) << " gpu=" << DIRECT_A2D_ELEM(gpu1(), y, x) << std::endl;
                    goto done_p;
                }
    }
    done_p:
    require(d1 <= 1e-6, "v1 cubic CPU vs CUDA parity <= 1e-6");

    cpuV2Cubic(frames, model, cpu2);
    require(cudaRealSpaceInterpolationV2(gpu2, nullptr, nullptr, frames, &model, 0, log, nullptr, &opts),
            "cudaRealSpaceInterpolationV2(cubic) succeeded");
    const double d2 = maxAbsDiff(cpu2, gpu2);
    std::cout << "v2 cubic CPU vs CUDA max abs diff = " << d2 << std::endl;
    require(d2 <= 1e-6, "v2 cubic CPU vs CUDA parity <= 1e-6");

    // NaN/inf model guard under v2 cubic and v2 bilinear: output must be finite.
    ThirdOrderPolynomialModel nan_model = makeModel();
    nan_model.coeffX(0) = std::numeric_limits<double>::quiet_NaN();
    nan_model.coeffY(0) = std::numeric_limits<double>::infinity();
    require(cudaRealSpaceInterpolationV2(gpu2_nan, nullptr, nullptr, frames, &nan_model, 0, log, nullptr, &opts),
            "v2 cubic NaN/inf model runs cleanly");
    for (long i = 0; i < (long)gpu2_nan().nzyxdim; ++i)
        require(std::isfinite(gpu2_nan().data[i]), "v2 cubic NaN/inf output is finite");

    ReconstructionOptions bi_opts;
    bi_opts.cubic = false;
    require(cudaRealSpaceInterpolationV2(gpu2_nan, nullptr, nullptr, frames, &nan_model, 0, log, nullptr, &bi_opts),
            "v2 bilinear NaN/inf model runs cleanly");
    for (long i = 0; i < (long)gpu2_nan().nzyxdim; ++i)
        require(std::isfinite(gpu2_nan().data[i]), "v2 bilinear NaN/inf output is finite");

    std::cout << "cuda_cubic_warp: ALL PASSED" << std::endl;
    return 0;
}
