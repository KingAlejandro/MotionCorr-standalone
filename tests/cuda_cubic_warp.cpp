// SPDX-License-Identifier: GPL-2.0-or-later
// Verify CPU vs CUDA parity for --local_interp cubic in both v1 and v2 warps
// by calling the PRODUCTION MotioncorrRunner methods via MotioncorrRunnerTestAccess,
// plus non-finite/border-safe clamping under v2 cubic and v2 bilinear.

#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/micrograph_model.h"
#include "src/motioncorr_runner.h"

#include <cmath>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <sstream>
#include <vector>

struct MotioncorrRunnerTestAccess {
    static void v1Poly(MotioncorrRunner &r, Image<float> &sum,
                       std::vector<Image<float> > &frames,
                       ThirdOrderPolynomialModel &model, std::ostream &log) {
        r.realSpaceInterpolation_ThirdOrderPolynomial(sum, frames, model, log);
    }
    static void v2Poly(MotioncorrRunner &r, Image<float> &sum,
                       std::vector<Image<float> > &frames,
                       ThirdOrderPolynomialModel &model, std::ostream &log) {
        r.realSpaceInterpolation_ThirdOrderPolynomial_V2(sum, frames, model, log);
    }
};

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

    MotioncorrRunner runner;
    runner.n_threads = 1;
    runner.local_interp_cubic = true;

    Image<float> cpu1, gpu1, cpu2, gpu2, cpu2_nan, gpu2_nan;
    cpu1().reshape(ny, nx); cpu1().initZeros();
    cpu2().reshape(ny, nx); cpu2().initZeros();
    cpu2_nan().reshape(ny, nx); cpu2_nan().initZeros();
    gpu1().reshape(ny, nx);
    gpu2().reshape(ny, nx);
    gpu2_nan().reshape(ny, nx);

    MotioncorrRunnerTestAccess::v1Poly(runner, cpu1, frames, model, log);
    require(cudaRealSpaceInterpolation(gpu1, nullptr, nullptr, frames, &model, 0, log, nullptr, &opts),
            "cudaRealSpaceInterpolation(cubic) succeeded");
    const double d1 = maxAbsDiff(cpu1, gpu1);
    std::cout << "v1 cubic production CPU vs CUDA max abs diff = " << d1 << std::endl;
    require(d1 <= 1e-6, "v1 cubic production CPU vs CUDA parity <= 1e-6");

    MotioncorrRunnerTestAccess::v2Poly(runner, cpu2, frames, model, log);
    require(cudaRealSpaceInterpolationV2(gpu2, nullptr, nullptr, frames, &model, 0, log, nullptr, &opts),
            "cudaRealSpaceInterpolationV2(cubic) succeeded");
    const double d2 = maxAbsDiff(cpu2, gpu2);
    std::cout << "v2 cubic production CPU vs CUDA max abs diff = " << d2 << std::endl;
    require(d2 <= 1e-6, "v2 cubic production CPU vs CUDA parity <= 1e-6");

    // NaN/inf model guard under BOTH production CPU and CUDA v2 cubic & bilinear.
    ThirdOrderPolynomialModel nan_model = makeModel();
    nan_model.coeffX(0) = std::numeric_limits<double>::quiet_NaN();
    nan_model.coeffY(0) = std::numeric_limits<double>::infinity();

    MotioncorrRunnerTestAccess::v2Poly(runner, cpu2_nan, frames, nan_model, log);
    for (long i = 0; i < (long)cpu2_nan().nzyxdim; ++i)
        require(std::isfinite(cpu2_nan().data[i]), "CPU v2 cubic NaN/inf output is finite");

    require(cudaRealSpaceInterpolationV2(gpu2_nan, nullptr, nullptr, frames, &nan_model, 0, log, nullptr, &opts),
            "CUDA v2 cubic NaN/inf model runs cleanly");
    for (long i = 0; i < (long)gpu2_nan().nzyxdim; ++i)
        require(std::isfinite(gpu2_nan().data[i]), "CUDA v2 cubic NaN/inf output is finite");
    require(maxAbsDiff(cpu2_nan, gpu2_nan) <= 1e-6, "v2 cubic NaN/inf CPU vs CUDA match");

    runner.local_interp_cubic = false;
    cpu2_nan().initZeros();
    MotioncorrRunnerTestAccess::v2Poly(runner, cpu2_nan, frames, nan_model, log);
    for (long i = 0; i < (long)cpu2_nan().nzyxdim; ++i)
        require(std::isfinite(cpu2_nan().data[i]), "CPU v2 bilinear NaN/inf output is finite");

    ReconstructionOptions bi_opts;
    bi_opts.cubic = false;
    require(cudaRealSpaceInterpolationV2(gpu2_nan, nullptr, nullptr, frames, &nan_model, 0, log, nullptr, &bi_opts),
            "CUDA v2 bilinear NaN/inf model runs cleanly");
    for (long i = 0; i < (long)gpu2_nan().nzyxdim; ++i)
        require(std::isfinite(gpu2_nan().data[i]), "CUDA v2 bilinear NaN/inf output is finite");
    require(maxAbsDiff(cpu2_nan, gpu2_nan) <= 1e-6, "v2 bilinear NaN/inf CPU vs CUDA match");

    std::cout << "cuda_cubic_warp: ALL PASSED" << std::endl;
    return 0;
}
