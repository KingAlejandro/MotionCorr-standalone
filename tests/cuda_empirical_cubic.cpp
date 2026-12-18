// CPU/CUDA parity for --local_interp cubic and --empirical_dw. Needs a device.
//
//  stats : cudaCrossFrameShellStats equals empdw::accumulateCrossPower per
//          shell (relative to the shell's noise scale sqrt(V)) and is
//          bit-identical across two runs (no floating-point atomics).
//  cubic : cudaRealSpaceInterpolation with options.cubic equals the CPU cubic
//          warp (realSpaceInterpolation) for a polynomial model with local
//          terms; the bilinear CPU/CUDA difference is printed for reference.
//  dw    : cudaDoseWeightAndInterpolate with empirical weights and the cubic
//          warp equals the CPU path (applyWeights, FFTW inverse, cubic warp).
//          A control with empirical weights switched off on the device must
//          differ, so the comparison sees the weights.
#include "src/motioncorr_runner.h"
#include "src/empirical_dose.h"
#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/jaz/single_particle/new_ft.h"
#include <cuda_runtime.h>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <random>
#include <sstream>
#include <vector>

struct MotioncorrRunnerTestAccess {
    static void sum(MotioncorrRunner &r, Image<float> &out, std::vector<Image<float>> &frames,
                    MotionModel *model, std::ostream &log) {
        r.realSpaceInterpolation(out, frames, model, log);
    }
};

static int failures = 0;
static void check(bool ok, const char *what) {
    std::printf("%s: %s\n", ok ? "PASS" : "FAIL", what);
    if (!ok) failures++;
}

static ThirdOrderPolynomialModel localModel() {
    ThirdOrderPolynomialModel m;
    m.coeffX.initZeros(18);
    m.coeffY.initZeros(18);
    m.coeffX(0) = 0.41; m.coeffX(1) = -0.013; m.coeffX(4) = 0.21; m.coeffX(7) = -0.35;
    m.coeffX(10) = 0.05; m.coeffX(15) = 0.12;
    m.coeffY(0) = -0.33; m.coeffY(2) = 0.0011; m.coeffY(3) = 0.27; m.coeffY(9) = -0.19;
    m.coeffY(13) = 0.08; m.coeffY(16) = -0.06;
    return m;
}

static double maxRel(const Image<float> &a, const Image<float> &b) {
    double d = 0, m = 0;
    for (size_t i = 0; i < a().nzyxdim; i++) {
        d = std::max(d, (double)std::abs(a().data[i] - b().data[i]));
        m = std::max(m, (double)std::abs(a().data[i]));
    }
    return d / m;
}

int main() {
    const int nx = 400, ny = 360, nf = 12;
    const double apix = 1.1;
    std::mt19937 eng(7);
    std::normal_distribution<float> g(0.f, 1.f);
    // Real frames: a shared smooth structure plus independent noise.
    std::vector<float> structure((size_t)nx * ny);
    for (int y = 0; y < ny; y++)
        for (int x = 0; x < nx; x++)
            structure[(size_t)y * nx + x] = 3.f * std::sin(0.21f * x) * std::cos(0.17f * y) + 2.f * std::sin(0.53f * x + 0.37f * y);
    std::vector<Image<float>> real(nf);
    std::vector<MultidimArray<fComplex>> F(nf);
    for (int f = 0; f < nf; f++) {
        real[f]().reshape(ny, nx);
        for (size_t i = 0; i < structure.size(); i++) real[f]().data[i] = structure[i] + 2.f * g(eng);
        MultidimArray<float> copy = real[f]();
        NewFFT::FourierTransform(copy, F[f]);
    }
    const int nfx = nx / 2 + 1;
    const size_t plane = (size_t)ny * nfx;
    cufftComplex *d_F = nullptr;
    if (cudaSetDevice(0) != cudaSuccess || cudaMalloc((void **)&d_F, nf * plane * sizeof(cufftComplex)) != cudaSuccess) {
        std::printf("FAIL: no device\n");
        return 1;
    }
    for (int f = 0; f < nf; f++)
        cudaMemcpy(d_F + f * plane, F[f].data, plane * sizeof(cufftComplex), cudaMemcpyHostToDevice);

    // Stats parity and determinism.
    {
        empdw::ShellStats cpu, gpu1, gpu2;
        empdw::initShellGeometry(cpu, nx, ny, nf, apix);
        empdw::initShellGeometry(gpu1, nx, ny, nf, apix);
        empdw::initShellGeometry(gpu2, nx, ny, nf, apix);
        empdw::accumulateCrossPower(F, cpu, 4);
        std::ostringstream log;
        const bool ok1 = cudaCrossFrameShellStats(d_F, nx, ny, nf, gpu1, nullptr, 0, log);
        const bool ok2 = cudaCrossFrameShellStats(d_F, nx, ny, nf, gpu2, nullptr, 0, log);
        check(ok1 && ok2, "device statistics run");
        check(std::memcmp(gpu1.C.data(), gpu2.C.data(), gpu1.C.size() * 8) == 0 &&
              std::memcmp(gpu1.V.data(), gpu2.V.data(), gpu1.V.size() * 8) == 0,
              "device statistics are bit-identical across runs");
        double worst_c = 0, worst_v = 0;
        for (size_t i = 0; i < cpu.C.size(); i++) {
            if (cpu.V[i] <= 0) continue;
            worst_c = std::max(worst_c, std::abs(cpu.C[i] - gpu1.C[i]) / std::sqrt(cpu.V[i]));
            worst_v = std::max(worst_v, std::abs(cpu.V[i] - gpu1.V[i]) / cpu.V[i]);
        }
        std::printf("  stats: max |dC|/sqrt(V) %.3g, max |dV|/V %.3g\n", worst_c, worst_v);
        check(worst_c < 1e-9 && worst_v < 1e-9, "device statistics equal the CPU statistics");
    }

    ThirdOrderPolynomialModel model = localModel();
    MotioncorrRunner runner;
    runner.n_threads = 4;

    // Cubic warp parity (unweighted entry point).
    {
        for (int cubic = 0; cubic < 2; cubic++) {
            runner.local_interp_cubic = cubic;
            Image<float> cpu, gpu;
            cpu().initZeros(ny, nx);
            gpu().initZeros(ny, nx);
            std::ostringstream log;
            MotioncorrRunnerTestAccess::sum(runner, cpu, real, &model, log);
            ReconstructionOptions opts;
            opts.cubic = cubic;
            const bool ok = cudaRealSpaceInterpolation(gpu, nullptr, nullptr, real, &model, 0, log, nullptr, &opts);
            const double rel = maxRel(cpu, gpu);
            std::printf("  warp %s: CPU/CUDA max |diff| / max |value| = %.3g\n", cubic ? "cubic" : "bilinear", rel);
            if (cubic) check(ok && rel < 1e-6, "cubic warp: CUDA equals CPU (< 1e-6 relative)");
        }
    }

    // Empirical DW + cubic reconstruction parity.
    {
        std::vector<double> doses(nf);
        for (int f = 0; f < nf; f++) doses[f] = 2.0 * (f + 1);
        empdw::Fit fit = empdw::identityFit(nf);
        fit.ok = true;
        for (int f = 0; f < nf; f++) {
            fit.log_scale[f] = 0.05 * std::sin(f);
            fit.delta_B[f] = f < 3 ? 60.0 : -10.0 * (f - 3);
        }
        runner.local_interp_cubic = true;
        // CPU: weights, FFTW inverse (unnormalised, as in the runner), cubic warp.
        std::vector<MultidimArray<fComplex>> Fw = F;
        empdw::applyWeights(Fw, doses, apix, fit, 4);
        std::vector<Image<float>> frames(nf);
        for (int f = 0; f < nf; f++) {
            frames[f]().reshape(ny, nx);
            NewFFT::inverseFourierTransform(Fw[f], frames[f](), NewFFT::FwdOnly, false);
        }
        Image<float> cpu, gpu, gpu_gg;
        cpu().initZeros(ny, nx);
        gpu().initZeros(ny, nx);
        gpu_gg().initZeros(ny, nx);
        std::ostringstream log;
        MotioncorrRunnerTestAccess::sum(runner, cpu, frames, &model, log);
        ReconstructionOptions opts;
        opts.cubic = true;
        opts.empirical = &fit;
        std::vector<RFLOAT> rdoses(doses.begin(), doses.end());
        const bool ok = cudaDoseWeightAndInterpolate(F, gpu, rdoses, apix, &model, 0, log, nullptr, &opts);
        ReconstructionOptions gg_opts;
        gg_opts.cubic = true;
        const bool ok_gg = cudaDoseWeightAndInterpolate(F, gpu_gg, rdoses, apix, &model, 0, log, nullptr, &gg_opts);
        const double rel = maxRel(cpu, gpu), rel_gg = maxRel(cpu, gpu_gg);
        std::printf("  empirical DW + cubic: CPU/CUDA max rel %.3g; control (GG on device) %.3g\n", rel, rel_gg);
        check(ok && rel < 1e-4, "empirical DW reconstruction: CUDA equals CPU (< 1e-4 relative)");
        check(ok_gg && rel_gg > 100 * rel, "control: device GG weights differ from the empirical CPU product");
    }
    cudaFree(d_F);
    std::printf("%s\n", failures ? "CUDA_EMPIRICAL_CUBIC FAILED" : "CUDA_EMPIRICAL_CUBIC OK");
    return failures ? 1 : 0;
}
