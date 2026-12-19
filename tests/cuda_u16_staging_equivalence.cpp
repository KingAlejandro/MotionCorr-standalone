// CUDA hardware control for Issue #85 lane C (and #194 for the signed widths).
//
// applyGainDefectsAndSumU8/U16/S8/S16 stage a movie in its native sample type and
// expand it on the device; applyGainDefectsAndSum takes the same movie already
// widened to float on the host. The claim is that the two produce bit-identical
// device state, so this compares BOTH outputs of the preprocessing stage -- the
// unaligned sum and the resident frame buffer -- as raw bytes.
//
// Downloading the frames is the part that matters and the part no other test covers.
// The float kernel writes back to d_Iframes only when a gain is applied; without one
// the H2D copy is the sole writer. The native paths have no such copy, so a missing
// unconditional store would leave d_Iframes uninitialised while the sum stayed
// correct -- invisible to any sum-based check, and consumed by the FFT.
//
// Case 3 uses a gain containing zero, a negative entry and a subnormal entry. The
// negative entry is there for the zero-sample product: 0.0f * -1.5f is -0.0f. The
// reference accumulator starts at +0.0f, and +0.0f + (-0.0f) is +0.0f, so each native
// path must memset d_Isum rather than seed it with frame 0's value -- a seeded store
// would keep -0.0f. That distinction is only observable if the fixture actually
// contains a zero sample under a negative gain entry, which assertFixture() checks.

#include "src/acc/cuda/cuda_movie_session.h"
#include "src/image.h"
#include "src/multidim_array.h"

#include <cuda_runtime.h>
#include <cmath>
#include <cstring>
#include <iostream>
#include <limits>
#include <sstream>
#include <type_traits>
#include <vector>

namespace {

const int NX = 61;   // deliberately not a multiple of the 256-thread block
const int NY = 47;
const int NFRAMES = 5;

// Pixels whose gain entry is pinned below. Chosen so each lands on a distinct pixel.
const long int PIX_GAIN_ZERO     = 101;
const long int PIX_GAIN_NEGATIVE = 103;
const long int PIX_GAIN_SUBNORMAL = 107;

template <typename T>
T sample(int iframe, long int pixel) {
    // Pin 0/max/midpoint for both unsigned widths: the uint8 case observes
    // 255 (and values above 127), so signed reinterpretation cannot pass. For the
    // signed widths the third pin is the most negative value and the pseudo-random
    // body wraps into negatives, so unsigned expansion cannot pass either.
    using U = typename std::make_unsigned<T>::type;
    const unsigned long range = (unsigned long)std::numeric_limits<U>::max() + 1;
    if (pixel == 0) return 0;
    if (pixel == 1) return std::numeric_limits<T>::max();
    if (pixel == 2) return std::is_signed<T>::value ? std::numeric_limits<T>::min()
                                                    : (T)(range / 2);
    // A zero sample on the negative-gain pixel, so the -0.0f product exists.
    if (pixel == PIX_GAIN_NEGATIVE) return 0;
    return (T)((pixel * 7919 + iframe * 104729) % range);
}

bool poisonFrames(CudaMovieSession &s);

struct Arm {
    MultidimArray<float> sum;
    std::vector<Image<float> > frames;
};

bool runFloatArm(const std::vector<Image<float> > &in, const MultidimArray<float> *gain,
                 Arm &out, std::ostream &log) {
    CudaMovieSession s(NX, NY, NFRAMES, 0, log);
    if (!s.initialize()) return false;
    if (!poisonFrames(s)) return false;
    if (!s.applyGainDefectsAndSum(in, gain, out.sum, true)) return false;
    return s.downloadRealFrames(out.frames);
}

// Both arms poison the resident frame buffer before running. Without this the frame
// comparison can be vacuous: the two arms run back to back, cudaMalloc does not zero
// reused memory, and the native arm's d_Iframes is likely to come back holding the
// float arm's just-freed contents -- which are exactly the expected answer. Dropping
// the native kernel's unconditional store would then still pass. 0xA5A5A5A5 is a
// finite float that no legitimate value here can equal.
bool poisonFrames(CudaMovieSession &s) {
    return cudaMemset(s.getDeviceRealFrames(), 0xA5,
                      (size_t)NX * NY * NFRAMES * sizeof(float)) == cudaSuccess &&
           cudaMemset(s.getDeviceUnalignedSum(), 0xA5,
                      (size_t)NX * NY * sizeof(float)) == cudaSuccess;
}

// Overloads select the actual public production entry point for each width.
bool applyNative(CudaMovieSession &s, const std::vector<Image<unsigned short> > &in,
                 const MultidimArray<float> *gain, MultidimArray<float> &sum) {
    return s.applyGainDefectsAndSumU16(in, gain, sum, true);
}
bool applyNative(CudaMovieSession &s, const std::vector<Image<unsigned char> > &in,
                 const MultidimArray<float> *gain, MultidimArray<float> &sum) {
    return s.applyGainDefectsAndSumU8(in, gain, sum, true);
}
bool applyNative(CudaMovieSession &s, const std::vector<Image<short> > &in,
                 const MultidimArray<float> *gain, MultidimArray<float> &sum) {
    return s.applyGainDefectsAndSumS16(in, gain, sum, true);
}
bool applyNative(CudaMovieSession &s, const std::vector<Image<signed char> > &in,
                 const MultidimArray<float> *gain, MultidimArray<float> &sum) {
    return s.applyGainDefectsAndSumS8(in, gain, sum, true);
}

template <typename T>
bool runNativeArm(const std::vector<Image<T> > &in, const MultidimArray<float> *gain,
                  Arm &out, std::ostream &log) {
    CudaMovieSession s(NX, NY, NFRAMES, 0, log);
    if (!s.initialize()) return false;
    if (!poisonFrames(s)) return false;
    if (!applyNative(s, in, gain, out.sum)) return false;
    return s.downloadRealFrames(out.frames);
}

// Raw bytes, not a tolerance: the whole point of the change is that nothing moves.
bool identical(const Arm &a, const Arm &b, std::string &why) {
    const size_t n = (size_t)NX * NY;
    if (a.sum.nzyxdim != b.sum.nzyxdim) { why = "sum size differs"; return false; }
    if (std::memcmp(a.sum.data, b.sum.data, n * sizeof(float)) != 0) {
        why = "unaligned sum differs";
        return false;
    }
    if (a.frames.size() != b.frames.size()) { why = "frame count differs"; return false; }
    for (size_t f = 0; f < a.frames.size(); f++) {
        if (std::memcmp(a.frames[f]().data, b.frames[f]().data, n * sizeof(float)) != 0) {
            std::ostringstream os;
            os << "resident frame " << f << " differs";
            why = os.str();
            return false;
        }
    }
    return true;
}

} // namespace

template <typename T>
int runContract(const char *width) {
    std::cout << "Native staging contract: " << width << "\n";
    std::ostringstream log;
    const long int n = (long int)NX * NY;

    std::vector<Image<T> > native(NFRAMES);
    std::vector<Image<float> > f32(NFRAMES);
    for (int i = 0; i < NFRAMES; i++) {
        native[i]().reshape(NY, NX);
        f32[i]().reshape(NY, NX);
        for (long int p = 0; p < n; p++) {
            const T v = sample<T>(i, p);
            DIRECT_MULTIDIM_ELEM(native[i](), p) = v;
            // Exactly the host reader's conversion to float for T.
            DIRECT_MULTIDIM_ELEM(f32[i](), p) = (float)v;
        }
    }

    MultidimArray<float> gain_plain(NY, NX), gain_hostile(NY, NX);
    for (long int p = 0; p < n; p++) {
        DIRECT_MULTIDIM_ELEM(gain_plain, p) = 0.5f + (float)(p % 17) / 32.0f;
        float g = 1.0f + (float)(p % 9) / 8.0f;
        if (p == PIX_GAIN_ZERO)      g = 0.0f;      // dead pixel, as a real gain has
        if (p == PIX_GAIN_NEGATIVE)  g = -1.5f;     // sign change: 0 * g == -0.0f
        if (p == PIX_GAIN_SUBNORMAL) g = 1.0e-44f;  // every product is subnormal
        DIRECT_MULTIDIM_ELEM(gain_hostile, p) = g;
    }

    // A fixture that does not contain the cases the comment claims makes every
    // assertion below vacuous for those cases. Count them rather than assume them.
    {
        long int neg_zero_products = 0, zero_gain = 0, subnormal_products = 0;
        for (int i = 0; i < NFRAMES; i++) {
            for (long int p = 0; p < n; p++) {
                const float v = (float)DIRECT_MULTIDIM_ELEM(native[i](), p);
                const float g = DIRECT_MULTIDIM_ELEM(gain_hostile, p);
                const float prod = v * g;
                if (prod == 0.0f && std::signbit(prod)) neg_zero_products++;
                if (g == 0.0f) zero_gain++;
                if (prod != 0.0f && std::fabs(prod) < 1.17549435e-38f) subnormal_products++;
            }
        }
        std::cout << width << " fixture: " << neg_zero_products << " negative-zero products, "
                  << zero_gain << " zero-gain pixels, "
                  << subnormal_products << " subnormal products\n";
        if (neg_zero_products == 0 || zero_gain == 0 || subnormal_products == 0) {
            std::cerr << "FAIL fixture does not contain the cases the hostile-gain arm "
                         "exists to exercise; that arm would prove nothing\n";
            return 1;
        }
    }

    // The signed fixtures must really contain negative samples, or the sign
    // extension this control exists for is never exercised.
    if (std::is_signed<T>::value) {
        long int negatives = 0;
        for (int i = 0; i < NFRAMES; i++)
            for (long int p = 0; p < n; p++)
                if (DIRECT_MULTIDIM_ELEM(native[i](), p) < 0) negatives++;
        std::cout << width << " fixture: " << negatives << " negative samples\n";
        if (negatives == 0) {
            std::cerr << "FAIL signed fixture contains no negative samples\n";
            return 1;
        }
    }

    struct Case { const char *name; const MultidimArray<float> *gain; };
    const Case cases[] = {
        {"no gain",      nullptr},
        {"plain gain",   &gain_plain},
        {"hostile gain", &gain_hostile},
    };

    int failures = 0;
    for (const Case &c : cases) {
        Arm a, b;
        if (!runFloatArm(f32, c.gain, a, log)) {
            std::cerr << "FAIL " << width << " " << c.name << ": float arm did not complete\n" << log.str();
            return 1;
        }
        if (!runNativeArm(native, c.gain, b, log)) {
            std::cerr << "FAIL " << width << " " << c.name << ": native arm did not complete\n" << log.str();
            return 1;
        }
        std::string why;
        if (identical(a, b, why)) {
            std::cout << "PASS " << width << " " << c.name << ": sum and all " << NFRAMES
                      << " resident frames are byte-identical\n";
        } else {
            std::cerr << "FAIL " << width << " " << c.name << ": " << why << "\n";
            failures++;
        }
    }

    // Negative control. A comparison that cannot fail proves nothing, so perturb one
    // sample of one frame by one count and require the same comparison to report it.
    {
        std::vector<Image<T> > tampered = native;
        T &v = DIRECT_MULTIDIM_ELEM(tampered[NFRAMES / 2](), n / 2);
        v = (T)(v ^ 1u);
        Arm a, b;
        if (!runFloatArm(f32, &gain_plain, a, log) ||
            !runNativeArm(tampered, &gain_plain, b, log)) {
            std::cerr << "FAIL negative control: an arm did not complete\n" << log.str();
            return 1;
        }
        std::string why;
        if (identical(a, b, why)) {
            std::cerr << "FAIL negative control: a one-count change was not detected, "
                         "so the comparison above is vacuous\n";
            failures++;
        } else {
            std::cout << "PASS negative control: one-count change detected (" << why << ")\n";
        }
    }

    // Signedness control: expand the same bits as the unsigned type of that width.
    // (float)(unsigned char)0xFF is 255.0f where the host reader gives -1.0f, so the
    // identity comparison has to fail; if it passed, the signed comparisons above
    // could not tell a sign-extending expansion from a zero-extending one.
    if (std::is_signed<T>::value) {
        using U = typename std::make_unsigned<T>::type;
        std::vector<Image<U> > as_unsigned(NFRAMES);
        for (int i = 0; i < NFRAMES; i++) {
            as_unsigned[i]().reshape(NY, NX);
            for (long int p = 0; p < n; p++)
                DIRECT_MULTIDIM_ELEM(as_unsigned[i](), p) =
                    (U)DIRECT_MULTIDIM_ELEM(native[i](), p);
        }
        Arm a, b;
        if (!runFloatArm(f32, &gain_plain, a, log) ||
            !runNativeArm(as_unsigned, &gain_plain, b, log)) {
            std::cerr << "FAIL signedness control: an arm did not complete\n" << log.str();
            return 1;
        }
        std::string why;
        if (identical(a, b, why)) {
            std::cerr << "FAIL signedness control: unsigned expansion of a signed fixture "
                         "was not detected, so the signed comparisons above are vacuous\n";
            failures++;
        } else {
            std::cout << "PASS signedness control: unsigned expansion of a signed fixture "
                         "detected (" << why << ")\n";
        }
    }

    // Second negative control, for the other oracle. The check above short-circuits
    // on the sum, so it never demonstrated that the per-frame comparison can fail.
    // Perturb one downloaded frame value directly and require that branch to report it.
    {
        Arm a, b;
        if (!runFloatArm(f32, &gain_plain, a, log) || !runNativeArm(native, &gain_plain, b, log)) {
            std::cerr << "FAIL frame-oracle control: an arm did not complete\n" << log.str();
            return 1;
        }
        std::string why;
        if (!identical(a, b, why)) {
            std::cerr << "FAIL frame-oracle control: the unperturbed pair already differs ("
                      << why << ")\n";
            failures++;
        } else {
            const int k = NFRAMES - 1;
            float &v = DIRECT_MULTIDIM_ELEM(b.frames[k](), n / 3);
            v = -v - 1.0f;   // changes the bits for every finite value, including 0
            if (identical(a, b, why)) {
                std::cerr << "FAIL frame-oracle control: a changed resident frame was not "
                             "detected, so the frame comparison above is vacuous\n";
                failures++;
            } else {
                std::cout << "PASS frame-oracle control: changed resident frame detected ("
                          << why << ")\n";
            }
        }
    }

    if (failures) {
        std::cerr << failures << " check(s) failed\n";
        return 1;
    }
    std::cout << "All " << width << " staging equivalence checks passed\n";
    return 0;
}

// Discriminating check for the 2-stream pinned double-buffered native upload path
// (activated for frames >= 1 MiB and n_frames >= 2). Verifies byte-identical sum
// and resident frames vs the float path, and that d_Fframes is cleanly released
// back to ReadyForFFT before computeGlobalForwardFFT().
int runPipelinedU16Check() {
    const int pnx = 1024, pny = 600, pframes = 5;
    const size_t npix = (size_t)pnx * pny;
    std::vector<Image<unsigned short> > u16(pframes);
    std::vector<Image<float> > f32(pframes);
    MultidimArray<float> gain(pny, pnx);
    for (size_t p = 0; p < npix; ++p) {
        gain.data[p] = (p == 103) ? -1.5f : (0.85f + 0.001f * (float)(p % 251));
    }
    for (int f = 0; f < pframes; ++f) {
        u16[f]().reshape(pny, pnx);
        f32[f]().reshape(pny, pnx);
        for (size_t p = 0; p < npix; ++p) {
            const unsigned short v = (p == 103) ? 0 : (unsigned short)((p * 7919u + (size_t)f * 104729u) & 0xFFFFu);
            u16[f]().data[p] = v;
            f32[f]().data[p] = (float)v;
        }
    }
    std::ostringstream log_ref, log_pipe;
    MultidimArray<float> sum_ref, sum_pipe;
    std::vector<Image<float> > frames_ref, frames_pipe;
    {
        CudaMovieSession s(pnx, pny, pframes, 0, log_ref);
        if (!s.initialize() || !s.applyGainDefectsAndSum(f32, &gain, sum_ref, true) ||
            !s.downloadRealFrames(frames_ref)) {
            std::cerr << "FAIL pipelined uint16 reference arm\n" << log_ref.str();
            return 1;
        }
    }
    {
        CudaMovieSession s(pnx, pny, pframes, 0, log_pipe);
        if (!s.initialize() ||
            cudaMemset(s.getDeviceRealFrames(), 0xA5, npix * pframes * sizeof(float)) != cudaSuccess ||
            cudaMemset(s.getDeviceUnalignedSum(), 0xA5, npix * sizeof(float)) != cudaSuccess ||
            !s.applyGainDefectsAndSumU16(u16, &gain, sum_pipe, true) ||
            !s.lastNativeIngestUsedPipeline() ||
            !s.downloadRealFrames(frames_pipe) ||
            !s.releasePreprocessingBuffers() ||
            !s.computeGlobalForwardFFT()) {
            std::cerr << "FAIL pipelined uint16 arm (pipelined="
                      << (s.lastNativeIngestUsedPipeline() ? "true" : "false") << ")\n"
                      << log_pipe.str();
            return 1;
        }
    }
    if (std::memcmp(sum_ref.data, sum_pipe.data, npix * sizeof(float)) != 0) {
        std::cerr << "FAIL pipelined uint16: unaligned sum differs\n";
        return 1;
    }
    for (int f = 0; f < pframes; ++f) {
        if (std::memcmp(frames_ref[f]().data, frames_pipe[f]().data, npix * sizeof(float)) != 0) {
            std::cerr << "FAIL pipelined uint16: frame " << f << " differs\n";
            return 1;
        }
    }
    std::cout << "PASS pipelined uint16 (" << pnx << "x" << pny << "x" << pframes
              << "): sum, resident frames bit-identical, forward FFT clean\n";
    return 0;
}

int main() {
    if (cudaSetDevice(0) != cudaSuccess || cudaFree(nullptr) != cudaSuccess) {
        std::cerr << "CUDA device 0 is required for this control\n";
        return 1;
    }
    const int u16 = runContract<unsigned short>("uint16");
    const int u8 = runContract<unsigned char>("uint8");
    const int s16 = runContract<short>("int16");
    const int s8 = runContract<signed char>("int8");
    const int pipe = runPipelinedU16Check();
    return u16 || u8 || s16 || s8 || pipe ? 1 : 0;
}
