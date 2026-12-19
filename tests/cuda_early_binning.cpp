// CUDA hardware control for GPU-resident early binning (--bin_factor > 1).
//
// A binned CudaMovieSession transforms every frame at the movie's own size and
// Fourier-crops the spectrum to the binned size on the device. Three claims, each
// checked against an independent reference:
//
//   1. Crop identity. The binned spectrum is, bit for bit, cropInFourierSpace()
//      applied on the host to the spectrum an UNBINNED session produces from the
//      same movie. Both sessions use the same cuFFT plan and the same float scale
//      multiply, so any difference is the crop kernel's index map or scaling.
//   2. CPU agreement. The same spectrum matches what the CPU early-binning path
//      builds (FFTW forward transform, then cropInFourierSpace), to a float-FFT
//      tolerance. This is what ties the device path to the product main produces.
//   3. Round trip and geometry. After the binned inverse transform the real-space
//      frames match the CPU inverse of the cropped spectrum, the session reports
//      the binned size only once the forward transform succeeded, and the stale raw
//      movie cannot be read back in between.
//
// Sizes cover non-square movies, an odd raw width, and a fractional factor (1.5).
// The fixture has a large DC and strong content at the edges so a wrong row map,
// a missing wrap, or a missing 1/(nx*ny) scale cannot match.
//
// Run with --expect-mismatch, the same executable built from a mutated
// cuda_movie_session.cu must FAIL; the mutants in CMakeLists.txt do that.

#include "src/acc/cuda/cuda_movie_session.h"
#include "src/fftw.h"
#include "src/jaz/single_particle/new_ft.h"
#include "src/image.h"
#include "src/multidim_array.h"

#include <cuda_runtime.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <sstream>
#include <vector>

namespace {

struct Case {
    int nx, ny, frames, bin_nx, bin_ny;
    const char *name;
};

// Deterministic, non-periodic content: nothing here is symmetric under the
// transposes or flips a wrong crop map could apply.
float pixelValue(int frame, int x, int y) {
    uint32_t h = (uint32_t)(x * 73856093u) ^ (uint32_t)(y * 19349663u) ^ (uint32_t)(frame * 83492791u);
    h ^= h >> 13; h *= 0x5bd1e995u; h ^= h >> 15;
    const float noise = (h & 0xFFFF) / 65535.0f;
    const float ramp = 0.37f * x - 0.21f * y + 3.0f * frame;
    return 100.0f + ramp + 40.0f * noise + ((x * 5 + y * 3) % 17 == 0 ? 250.0f : 0.0f);
}

std::vector<Image<float> > makeFrames(const Case &c) {
    std::vector<Image<float> > frames(c.frames);
    for (int f = 0; f < c.frames; f++) {
        frames[f]().reshape(c.ny, c.nx);
        for (int y = 0; y < c.ny; y++)
            for (int x = 0; x < c.nx; x++)
                DIRECT_A2D_ELEM(frames[f](), y, x) = pixelValue(f, x, y);
    }
    return frames;
}

bool fail(const std::string &what) {
    std::cout << "FAIL " << what << std::endl;
    return false;
}

// Uploads the movie through the production preprocessing entry point, so the
// session reaches the same state it has when the runner calls the forward FFT.
bool preprocess(CudaMovieSession &s, const std::vector<Image<float> > &frames) {
    MultidimArray<float> sum;
    return s.initialize() && s.applyGainDefectsAndSum(frames, nullptr, sum, false) &&
           s.releasePreprocessingBuffers();
}

double maxAbs(const std::vector<MultidimArray<fComplex> > &F) {
    double m = 0;
    for (const auto &frame : F)
        for (long int n = 0; n < frame.nzyxdim; n++)
            m = std::max(m, (double)std::abs(DIRECT_MULTIDIM_ELEM(frame, n)));
    return m;
}

bool runCase(const Case &c, std::ostream &log) {
    const std::vector<Image<float> > frames = makeFrames(c);
    const int bnfx = c.bin_nx / 2 + 1;
    std::ostringstream label;
    label << c.name << " " << c.nx << "x" << c.ny << "x" << c.frames << " -> "
          << c.bin_nx << "x" << c.bin_ny;

    // Reference 1: the unbinned device spectrum, cropped on the host.
    std::vector<MultidimArray<fComplex> > unbinned;
    {
        CudaMovieSession u(c.nx, c.ny, c.frames, 0, log);
        if (!preprocess(u, frames) || !u.computeGlobalForwardFFT() ||
            !u.downloadFourierFrames(unbinned))
            return fail(label.str() + ": unbinned session failed");
    }

    // Reference 2: the CPU early-binning path.
    std::vector<MultidimArray<fComplex> > cpu_cropped(c.frames);
    for (int f = 0; f < c.frames; f++) {
        MultidimArray<fComplex> F;
        Image<float> copy = frames[f];
        NewFFT::FourierTransform(copy(), F);
        cpu_cropped[f].reshape(c.bin_ny, bnfx);
        cropInFourierSpace(F, cpu_cropped[f]);
    }

    CudaMovieSession b(c.nx, c.ny, c.frames, 0, log, c.bin_nx, c.bin_ny);
    if (!preprocess(b, frames)) return fail(label.str() + ": binned preprocessing failed");
    if (b.getNx() != c.nx || b.getNy() != c.ny)
        return fail(label.str() + ": the session reported the binned size before its forward FFT");
    const size_t expected_bytes = std::max(
        (size_t)c.frames * c.bin_ny * bnfx * sizeof(cufftComplex),
        std::min((size_t)c.frames * c.ny * (c.nx / 2 + 1) * sizeof(cufftComplex),
                 (size_t)3 * c.nx * c.ny * sizeof(float)));
    if (b.getFourierFramesBytes() != expected_bytes)
        return fail(label.str() + ": unexpected spectrum buffer size " +
                    std::to_string(b.getFourierFramesBytes()) + " vs " + std::to_string(expected_bytes));
    if (!b.computeGlobalForwardFFT()) return fail(label.str() + ": binned forward FFT failed");
    if (b.getNx() != c.bin_nx || b.getNy() != c.bin_ny || b.getNfx() != bnfx ||
        !b.binnedGeometryActive())
        return fail(label.str() + ": the session did not switch to the binned geometry");

    std::vector<MultidimArray<fComplex> > got;
    if (!b.downloadFourierFrames(got)) return fail(label.str() + ": spectrum download failed");
    if ((int)got.size() != c.frames) return fail(label.str() + ": wrong frame count");

    // 1. Bit identity with the host crop of the unbinned device spectrum.
    size_t differing = 0;
    for (int f = 0; f < c.frames; f++) {
        MultidimArray<fComplex> expect(c.bin_ny, bnfx);
        cropInFourierSpace(unbinned[f], expect);
        if (got[f].ydim != c.bin_ny || got[f].xdim != bnfx)
            return fail(label.str() + ": binned spectrum has the wrong shape");
        differing += std::memcmp(got[f].data, expect.data, (size_t)c.bin_ny * bnfx * sizeof(fComplex)) != 0;
    }
    if (differing) return fail(label.str() + ": " + std::to_string(differing) +
                               " frame(s) differ from the host crop of the unbinned device spectrum");

    // 2. Agreement with the CPU early-binning spectrum.
    const double peak = maxAbs(cpu_cropped);
    double worst = 0;
    for (int f = 0; f < c.frames; f++)
        for (long int n = 0; n < got[f].nzyxdim; n++)
            worst = std::max(worst, (double)std::abs(DIRECT_MULTIDIM_ELEM(got[f], n) -
                                                      DIRECT_MULTIDIM_ELEM(cpu_cropped[f], n)));
    const double rel = worst / peak;
    std::cout << label.str() << ": spectrum max|device-CPU|/max|CPU| = " << rel << std::endl;
    if (!(rel <= 1e-6)) return fail(label.str() + ": spectrum differs from the CPU crop");

    // 3. The raw movie is gone from the device's point of view until the inverse
    //    transform rewrites it.
    std::vector<Image<float> > stale;
    if (b.downloadRealFrames(stale))
        return fail(label.str() + ": the stale raw movie was readable at the binned size");
    if (!b.computeGlobalInverseFFT()) return fail(label.str() + ": binned inverse FFT failed");
    std::vector<Image<float> > real;
    if (!b.downloadRealFrames(real)) return fail(label.str() + ": real-space download failed");
    double err2 = 0, ref2 = 0, rmax = 0;
    for (int f = 0; f < c.frames; f++) {
        Image<float> expect;
        NewFFT::inverseFourierTransform(cpu_cropped[f], expect());
        if (real[f]().ydim != c.bin_ny || real[f]().xdim != c.bin_nx ||
            expect().ydim != c.bin_ny || expect().xdim != c.bin_nx)
            return fail(label.str() + ": binned real frame has the wrong shape");
        for (long int n = 0; n < expect().nzyxdim; n++) {
            const double r = DIRECT_MULTIDIM_ELEM(expect(), n);
            const double e = DIRECT_MULTIDIM_ELEM(real[f](), n) - r;
            err2 += e * e; ref2 += r * r; rmax = std::max(rmax, std::abs(r));
        }
    }
    const double rmse = std::sqrt(err2 / ref2);
    std::cout << label.str() << ": binned real-space relative RMSE vs CPU = " << rmse
              << " (max|ref| " << rmax << ")" << std::endl;
    if (!(rmse <= 2e-6)) return fail(label.str() + ": binned real frames differ from the CPU inverse");

    b.release();
    if (b.getNx() != c.nx || b.getNy() != c.ny || b.binnedGeometryActive())
        return fail(label.str() + ": release() did not restore the movie's own geometry");
    return true;
}

} // namespace

int main(int argc, char **argv) {
    const bool expect_mismatch = argc > 1 && std::string(argv[1]) == "--expect-mismatch";
    int devices = 0;
    if (cudaGetDeviceCount(&devices) != cudaSuccess || devices < 1) {
        std::cout << "no CUDA device" << std::endl;
        return 2;
    }
    std::ostringstream log;
    const Case cases[] = {
        {96, 64, 5, 48, 32, "bin2 even non-square"},
        {128, 96, 3, 64, 48, "bin2 4:3"},
        {120, 84, 3, 60, 42, "bin2 rows not a power of two"},
        {90, 60, 4, 60, 40, "bin1.5"},
        {99, 66, 3, 66, 44, "bin1.5 odd raw width"},
        {80, 100, 3, 40, 50, "bin2 portrait"},
        {96, 64, 24, 48, 32, "bin2 24 frames"},
    };
    bool ok = true;
    for (const Case &c : cases) ok = runCase(c, log) && ok;
    if (!ok) log.flush();
    if (expect_mismatch) {
        if (ok) { std::cout << "FAIL the mutant was not detected" << std::endl; return 1; }
        std::cout << "PASS mutant detected" << std::endl;
        return 0;
    }
    if (!ok) { std::cout << log.str() << std::endl; return 1; }
    std::cout << "PASS" << std::endl;
    return 0;
}
