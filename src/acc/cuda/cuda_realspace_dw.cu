#include "src/acc/cuda/cuda_hermitian.cuh"
#ifdef _CUDA_ENABLED

#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/acc/cuda/cuda_settings.h"
#include "src/local_interp.h"
#include "src/error.h"

#include <cuda_runtime.h>
#include <cufft.h>
#include "src/acc/cuda/cuda_scoped_resources.h"
#include "src/stage_profile.h"
#include <cmath>
#include <iostream>
#include <iomanip>
#include <sstream>
#include <vector>

#undef HANDLE_ERROR
#define HANDLE_ERROR(cmd) do { \
    cudaError_t err = (cmd); \
    if (err != cudaSuccess) { \
        logfile << "CUDA Error in " << __FILE__ << ":" << __LINE__ << " : " \
                << cudaGetErrorString(err) << std::endl; \
        if (failure) failure->record(err, __func__, __LINE__); \
        return false; \
    } \
} while (0)

#undef LAUNCH_HANDLE_ERROR
#define LAUNCH_HANDLE_ERROR(cmd) HANDLE_ERROR(cmd)

#define CUFFT_CHECK(cmd) do { \
    cufftResult result = (cmd); \
    if (result != CUFFT_SUCCESS) { \
        logfile << "cuFFT Error in " << __FILE__ << ":" << __LINE__ \
                << " : code " << result << std::endl; \
        if (failure) failure->recordCufft(result, __func__, __LINE__); \
        return false; \
    } \
} while (0)

namespace {
struct FramePolynomial {
    float x[6];
    float y[6];
};

FramePolynomial polynomialForFrame(const ThirdOrderPolynomialModel &model, int iframe) {
    const float z = (float)iframe, z2 = z * z, z3 = z * z2;
    FramePolynomial result;
    for (int i = 0; i < 6; ++i) {
        const int c = 3 * i;
        // Preserve RFLOAT coefficient arithmetic and cast only the completed sum.
        result.x[i] = (float)(model.coeffX(c) * z + model.coeffX(c + 1) * z2 + model.coeffX(c + 2) * z3);
        result.y[i] = (float)(model.coeffY(c) * z + model.coeffY(c + 1) * z2 + model.coeffY(c + 2) * z3);
    }
    return result;
}
// Double coefficients for the cubic warp: the same RFLOAT arithmetic as the CPU
// realSpaceInterpolation_ThirdOrderPolynomial, without the float cast.
struct FramePolynomialD {
    double x[6];
    double y[6];
};

FramePolynomialD polynomialForFrameD(const ThirdOrderPolynomialModel &model, int iframe) {
    const double z = iframe, z2 = iframe * iframe;
    const double z3 = z * z2;
    FramePolynomialD result;
    for (int i = 0; i < 6; ++i) {
        const int c = 3 * i;
        result.x[i] = model.coeffX(c) * z + model.coeffX(c + 1) * z2 + model.coeffX(c + 2) * z3;
        result.y[i] = model.coeffY(c) * z + model.coeffY(c + 1) * z2 + model.coeffY(c + 2) * z3;
    }
    return result;
}
} // namespace

// Cubic (Keys a = -0.5) variant of interpolateAndAccumulatePolynomialKernel.
// Source coordinates and weights in double; the border branch and its
// nearest-pixel fallback are the bilinear kernel's, so only interior pixels
// change. Accumulates as the CPU does: float += double.
__global__ void interpolateAndAccumulatePolynomialCubicKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    FramePolynomialD c)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    const double x = (double)ix / nx - 0.5;
    const double y = (double)iy / ny - 0.5;
    const double x_fitted = c.x[0] + (c.x[1] + c.x[2] * x) * x + (c.x[3] + c.x[4] * y + c.x[5] * x) * y;
    const double y_fitted = c.y[0] + (c.y[1] + c.y[2] * x) * x + (c.y[3] + c.y[4] * y + c.y[5] * x) * y;
    const double xt = ix - x_fitted, yt = iy - y_fitted;

    int x0 = (int)floor(xt);
    int y0 = (int)floor(yt);
    const int x1 = x0 + 1;
    const int y1 = y0 + 1;
    bool valid = true;
    if (x0 < 0 || x1 < 0) { x0 = 0; valid = false; }
    if (y0 < 0 || y1 < 0) { y0 = 0; valid = false; }
    if (x1 >= nx || x0 >= nx - 1) { x0 = nx - 1; valid = false; }
    if (y1 >= ny || y0 >= ny - 1) { y0 = ny - 1; valid = false; }

    const double val = valid ? keysCubicSample(d_Iframe, nx, ny, x0, y0, xt - x0, yt - y0)
                             : (double)d_Iframe[(size_t)y0 * nx + x0];
    const size_t out_idx = (size_t)iy * nx + ix;
    d_Isum[out_idx] = (float)((double)d_Isum[out_idx] + val);
    if (d_Isum_sub != nullptr)
        d_Isum_sub[out_idx] = (float)((double)d_Isum_sub[out_idx] + val);
}

// Empirical weights (src/empirical_dose.h): GG times exp(lns_f - dB_f k^2/4),
// evaluated in double with the CPU expression for the pixel frequency.
// d_params holds [doses | lns | dB], n_frames doubles each.
__device__ inline double empiricalDinv(int x, int ly, double nfx2, double nfy2, double apix) {
    const double ly2 = (double)ly * ly / nfy2;
    return sqrt(ly2 + (double)x * x / nfx2) / apix;
}

__global__ void computeEmpiricalNormalizationKernel(
    double * __restrict__ d_normalization,
    int nfx, int nfy, int nfy_half,
    double nfx2, double nfy2, double apix,
    const double * __restrict__ d_params,
    int n_frames)
{
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= nfx || y >= nfy) return;
    const int ly = (y > nfy_half) ? (y - nfy) : y;
    const double dinv = empiricalDinv(x, ly, nfx2, nfy2, apix);
    double sum = 0.0;
    for (int f = 0; f < n_frames; f++) {
        const double w = exp(empdw::logWeight(d_params[f], dinv, d_params[n_frames + f], d_params[2 * n_frames + f]));
        sum += w * w;
    }
    d_normalization[(size_t)y * nfx + x] = sqrt(sum);
}

__global__ void applyEmpiricalWeightKernel(
    const float2 * __restrict__ d_src,
    float2 * __restrict__ d_dst,
    int nfx, int nfy, int nfy_half,
    double nfx2, double nfy2, double apix,
    const double * __restrict__ d_params,
    int n_frames, int iframe,
    const double * __restrict__ d_normalization)
{
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= nfx || y >= nfy) return;
    const size_t idx = (size_t)y * nfx + x;
    const int ly = (y > nfy_half) ? (y - nfy) : y;
    const double dinv = empiricalDinv(x, ly, nfx2, nfy2, apix);
    const double w = exp(empdw::logWeight(d_params[iframe], dinv, d_params[n_frames + iframe], d_params[2 * n_frames + iframe]));
    const float s = (float)(w / d_normalization[idx]);
    const float2 v = d_src[idx];
    d_dst[idx].x = v.x * s;
    d_dst[idx].y = v.y * s;
}

// R = sum_f F_f in float, frame order (matches empdw::accumulateCrossPower).
__global__ void sumFourierFramesKernel(const float2 * __restrict__ d_F, float2 * __restrict__ d_R,
                                       size_t plane, int n_frames)
{
    const size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= plane) return;
    float rr = 0.f, ri = 0.f;
    for (int f = 0; f < n_frames; f++) {
        const float2 v = d_F[(size_t)f * plane + idx];
        rr += v.x;
        ri += v.y;
    }
    d_R[idx] = make_float2(rr, ri);
}

// One warp per Fourier row. Along a row the shell index is non-decreasing in x,
// so each 32-pixel chunk spans a few shells; each is reduced with a fixed
// butterfly and added by lane 0 to the warp's shared accumulator in chunk order.
// Every row then writes its 2*n_shells partial sums, reduced over rows in row
// order by crossShellReduceKernel. No floating-point atomics: deterministic.
constexpr int kStatsWarps = 8;
__global__ void crossShellRowKernel(const float2 * __restrict__ d_Ff, const float2 * __restrict__ d_R,
                                    int nx, int ny, int n_shells, double * __restrict__ d_rows)
{
    extern __shared__ double sh_acc[];
    const int warp = threadIdx.x / 32, lane = threadIdx.x % 32;
    const int y = blockIdx.x * kStatsWarps + warp;
    if (y >= ny) return;  // whole warps exit together; no block-wide barrier is used
    const int nfx = nx / 2 + 1;
    double *acc = sh_acc + (size_t)warp * 2 * n_shells;
    for (int i = lane; i < 2 * n_shells; i += 32) acc[i] = 0.0;
    __syncwarp();
    const int ly = y > ny / 2 ? y - ny : y;
    const double fy = __ddiv_rn((double)ly, (double)ny);
    const double fy2 = __dmul_rn(fy, fy);
    const double scale = 2.0 * n_shells;
    const unsigned full = 0xffffffffu;
    for (int xb = 0; xb < nfx; xb += 32) {
        const int x = xb + lane;
        int s = n_shells;
        double c = 0.0;
        if (x < nfx) {
            const double fx = __ddiv_rn((double)x, (double)nx);
            const double r = __dmul_rn(__dsqrt_rn(__dadd_rn(__dmul_rn(fx, fx), fy2)), scale);
            const int si = (int)r;
            if (si < n_shells) {
                s = si;
                const size_t idx = (size_t)y * nfx + x;
                const float2 f = d_Ff[idx], R = d_R[idx];
                const double fr = f.x, fi = f.y;
                const double mult = (x == 0 || x == nfx - 1) ? 1.0 : 2.0;
                const double a = __dmul_rn(fr, __dadd_rn((double)R.x, -fr));
                const double b = __dmul_rn(fi, __dadd_rn((double)R.y, -fi));
                c = __dmul_rn(mult, __dadd_rn(a, b));
            }
        }
        unsigned pending = __ballot_sync(full, s < n_shells);
        while (pending) {
            const int leader = __ffs(pending) - 1;
            const int s0 = __shfl_sync(full, s, leader);
            const bool mine = (s == s0);
            double cv = mine ? c : 0.0;
            double vv = mine ? __dmul_rn(c, c) : 0.0;
            for (int off = 16; off > 0; off >>= 1) {
                cv = __dadd_rn(cv, __shfl_xor_sync(full, cv, off));
                vv = __dadd_rn(vv, __shfl_xor_sync(full, vv, off));
            }
            if (lane == 0) {
                acc[2 * s0] += cv;
                acc[2 * s0 + 1] += vv;
            }
            pending &= ~__ballot_sync(full, mine);
        }
        __syncwarp();
    }
    double *row = d_rows + (size_t)y * 2 * n_shells;
    for (int i = lane; i < 2 * n_shells; i += 32) row[i] = acc[i];
}

__global__ void crossShellReduceKernel(const double * __restrict__ d_rows, int ny, int n_shells,
                                       double * __restrict__ d_out)
{
    const int j = blockIdx.x * blockDim.x + threadIdx.x;
    if (j >= 2 * n_shells) return;
    double sum = 0.0;
    for (int y = 0; y < ny; y++) sum += d_rows[(size_t)y * 2 * n_shells + j];
    d_out[j] = sum;
}

// Reconstruction-scoped normalization: identical ascending dose sum and sqrt.
__global__ void computeDoseNormalizationKernel(
    float * __restrict__ d_normalization,
    int nfx, int nfy, int nfy_half,
    float nfx2, float nfy2, float apix,
    const float * __restrict__ d_doses,
    int n_frames)
{
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= nfx || y >= nfy) return;

    size_t idx = (size_t)y * nfx + x;
    int ly = (y > nfy_half) ? (y - nfy) : y;

    if (x == 0 && ly == 0) {
        d_normalization[idx] = sqrtf((float)n_frames);
        return;
    }

    float ly2 = (float)ly * (float)ly / nfy2;
    float dinv2 = ly2 + (float)x * (float)x / nfx2;
    float dinv = sqrtf(dinv2) / apix;
    float Ne = (0.245f * powf(dinv, -1.665f) + 2.81f) * 2.0f;

    float sum_weight_sq = 0.0f;
    for (int j = 0; j < n_frames; j++) {
        float w = expf(-d_doses[j] / Ne);
        sum_weight_sq += w * w;
    }

    d_normalization[idx] = sqrtf(sum_weight_sq);
}

// Dose weighting kernel implementing Grant & Grigorieff (2015) model.
// Out of place: reads the resident Fourier frame and writes the weighted frame
// straight into the C2R input scratch, so no per-frame copy of the frame is
// needed. Each output element is exactly the old in-place `x *= w` product
// (one IEEE multiply per component, same weight expression); only the source
// pointer differs. d_src and d_dst must not alias.
__global__ void applyDoseWeightKernel(
    const float2 * __restrict__ d_src,
    float2 * __restrict__ d_dst,
    int nfx, int nfy, int nfy_half,
    float nfx2, float nfy2, float apix,
    const float * __restrict__ d_doses,
    int n_frames, int iframe,
    const float * __restrict__ d_normalization)
{
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= nfx || y >= nfy) return;

    size_t idx = (size_t)y * nfx + x;
    int ly = (y > nfy_half) ? (y - nfy) : y;

    if (x == 0 && ly == 0) {
        float norm_weight = 1.0f / sqrtf((float)n_frames);
        const float2 v = d_src[idx];
        d_dst[idx].x = v.x * norm_weight;
        d_dst[idx].y = v.y * norm_weight;
        return;
    }

    float ly2 = (float)ly * (float)ly / nfy2;
    float dinv2 = ly2 + (float)x * (float)x / nfx2;
    float dinv = sqrtf(dinv2) / apix;
    float Ne = (0.245f * powf(dinv, -1.665f) + 2.81f) * 2.0f;

    float cur_weight = expf(-d_doses[iframe] / Ne);
    float norm_weight = cur_weight / d_normalization[idx];

    const float2 v = d_src[idx];
    d_dst[idx].x = v.x * norm_weight;
    d_dst[idx].y = v.y * norm_weight;
}

// Polynomial real-space bilinear interpolation & accumulation kernel
__global__ void interpolateAndAccumulatePolynomialKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    float x_C0, float x_C1, float x_C2, float x_C3, float x_C4, float x_C5,
    float y_C0, float y_C1, float y_C2, float y_C3, float y_C4, float y_C5)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    float x = (float)ix / (float)nx - 0.5f;
    float y = (float)iy / (float)ny - 0.5f;

    float x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
    float y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;

    float x_target = (float)ix - x_fitted;
    float y_target = (float)iy - y_fitted;

    // Branch decision in double, as on the CPU: near nx-1 a float step is 2.4e-4 px, so a smaller
    // shift rounds away in x_target and sends an interpolable pixel to the border fallback (#259).
    // The weights below keep the float x_target.
    int x0 = (int)floor((double)ix - (double)x_fitted);
    int y0 = (int)floor((double)iy - (double)y_fitted);
    int x1 = x0 + 1;
    int y1 = y0 + 1;

    bool valid = true;
    if (x0 < 0 || x1 < 0) { x0 = 0; valid = false; }
    if (y0 < 0 || y1 < 0) { y0 = 0; valid = false; }
    if (x1 >= nx || x0 >= nx - 1) { x0 = nx - 1; valid = false; }
    if (y1 >= ny || y0 >= ny - 1) { y0 = ny - 1; valid = false; }

    float val;
    if (!valid) {
        val = d_Iframe[(size_t)y0 * nx + x0];
    } else {
        float fx = x_target - (float)x0;
        float fy = y_target - (float)y0;

        float d00 = d_Iframe[(size_t)y0 * nx + x0];
        float d01 = d_Iframe[(size_t)y0 * nx + x1];
        float d10 = d_Iframe[(size_t)y1 * nx + x0];
        float d11 = d_Iframe[(size_t)y1 * nx + x1];

        float dx0 = d00 + (d01 - d00) * fx;
        float dx1 = d10 + (d11 - d10) * fx;
        val = dx0 + (dx1 - dx0) * fy;
    }

    size_t out_idx = (size_t)iy * nx + ix;
    d_Isum[out_idx] += val;
    if (d_Isum_sub != nullptr) {
        d_Isum_sub[out_idx] += val;
    }
}

// Direct accumulation kernel for MOTION_MODEL_NULL
__global__ void accumulateDirectKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    size_t total_pixels)
{
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (idx < total_pixels) {
        float val = d_Iframe[idx];
        d_Isum[idx] += val;
        if (d_Isum_sub != nullptr) {
            d_Isum_sub[idx] += val;
        }
    }
}

bool cudaDoseWeightAndInterpolateDevice(
    const cufftComplex *d_Fframes,
    Image<float> &Isum,
    const int nx, const int ny, const int n_frames,
    const std::vector<RFLOAT> &doses,
    const RFLOAT apix,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    CudaFailureState *failure,
    cufftHandle borrowed_c2r,
    const DoseWeightScratch *scratch,
    const ReconstructionOptions *options)
{
    if (n_frames == 0) return true;
    const bool cubic = options != nullptr && options->cubic;
    const empdw::Fit *empirical = options != nullptr ? options->empirical : nullptr;
    if (empirical != nullptr &&
        ((int)empirical->log_scale.size() != n_frames || (int)empirical->delta_B.size() != n_frames)) {
        logfile << "Empirical dose weights do not match the frame count" << std::endl;
        return false;
    }

    int dev_count = 0;
    cudaError_t count_err = cudaGetDeviceCount(&dev_count);
    if (count_err != cudaSuccess || dev_count == 0) {
        REPORT_ERROR("No CUDA capable devices found");
    }
    if (device_id < 0 || device_id >= dev_count) {
        REPORT_ERROR_STR("Invalid CUDA device ID: " << device_id << " (system has " << dev_count << " devices)");
    }
    HANDLE_ERROR(cudaSetDevice(device_id));

    mc_cuda::ScopedDeviceMemory<8> memory_cleanup(failure);
    mc_cuda::ScopedCudaEvents<8> event_cleanup(failure);
    mc_cuda::ScopedCufftPlan plan_cleanup(failure);

    const int nfx = nx / 2 + 1, nfy = ny;
    const int nfy_half = nfy / 2;
    const float nfy2 = (float)nfy * (float)nfy;
    const float nfx2 = (float)(nfx - 1) * (float)(nfx - 1) * 4.0f;
    const size_t sz_fframe = (size_t)nfy * nfx * sizeof(float2);
    const size_t sz_iframe = (size_t)ny * nx * sizeof(float);
    const size_t sz_normalization = (size_t)nfy * nfx * sizeof(float);

    cudaEvent_t ev_start_total, ev_stop_total;
    cudaEvent_t ev_start_dw, ev_stop_dw;
    cudaEvent_t ev_start_cufft, ev_stop_cufft;
    cudaEvent_t ev_start_interp, ev_stop_interp;

    HANDLE_ERROR(cudaEventCreate(&ev_start_total));
    event_cleanup.add(ev_start_total);
    HANDLE_ERROR(cudaEventCreate(&ev_stop_total));
    event_cleanup.add(ev_stop_total);
    HANDLE_ERROR(cudaEventCreate(&ev_start_dw));
    event_cleanup.add(ev_start_dw);
    HANDLE_ERROR(cudaEventCreate(&ev_stop_dw));
    event_cleanup.add(ev_stop_dw);
    HANDLE_ERROR(cudaEventCreate(&ev_start_cufft));
    event_cleanup.add(ev_start_cufft);
    HANDLE_ERROR(cudaEventCreate(&ev_stop_cufft));
    event_cleanup.add(ev_stop_cufft);
    HANDLE_ERROR(cudaEventCreate(&ev_start_interp));
    event_cleanup.add(ev_start_interp);
    HANDLE_ERROR(cudaEventCreate(&ev_stop_interp));
    event_cleanup.add(ev_stop_interp);

    HANDLE_ERROR(cudaEventRecord(ev_start_total));

    float2 *d_Fframe = nullptr;
    float *d_Iframe = nullptr;
    float *d_Isum = nullptr;
    float *d_doses = nullptr;
    float *d_normalization = nullptr;

    size_t total_vram_allocated = 0;
    if (scratch == nullptr) {
        // Reconstruction-owned buffers, one allocation each (the fallback path).
        HANDLE_ERROR(cudaMalloc((void**)&d_Fframe, sz_fframe));
        memory_cleanup.add(d_Fframe);
        total_vram_allocated += sz_fframe;

        HANDLE_ERROR(cudaMalloc((void**)&d_Iframe, sz_iframe));
        memory_cleanup.add(d_Iframe);
        total_vram_allocated += sz_iframe;

        HANDLE_ERROR(cudaMalloc((void**)&d_Isum, sz_iframe));
        memory_cleanup.add(d_Isum);
        total_vram_allocated += sz_iframe;

        HANDLE_ERROR(cudaMalloc((void**)&d_doses, n_frames * sizeof(float)));
        memory_cleanup.add(d_doses);
        total_vram_allocated += n_frames * sizeof(float);

        HANDLE_ERROR(cudaMalloc((void**)&d_normalization, sz_normalization));
        memory_cleanup.add(d_normalization);
        total_vram_allocated += sz_normalization;
    } else {
        // Session mode: the C2R input frame is the caller's existing scratch
        // tile, and the other four buffers share one allocation (one cudaMalloc
        // and one checked cudaFree instead of four of each).
        d_Fframe = (float2*)scratch->fourier;
        const mc_cuda::DoseScratchLayout layout = mc_cuda::doseScratchLayout(nx, ny, n_frames);
        char *block = scratch->block;
        if (!block) {
            HANDLE_ERROR(cudaMalloc((void**)&block, layout.total_bytes));
            memory_cleanup.add(block);
            total_vram_allocated += layout.total_bytes;
        }
        d_Isum = (float*)(block + layout.accumulator_offset);
        d_Iframe = (float*)(block + layout.real_offset);
        d_normalization = (float*)(block + layout.normalization_offset);
        d_doses = (float*)(block + layout.doses_offset);
    }
    HANDLE_ERROR(cudaMemset(d_Isum, 0, sz_iframe));

    std::vector<float> h_doses(n_frames);
    for (int i = 0; i < n_frames; i++) h_doses[i] = (float)doses[i];
    HANDLE_ERROR(cudaMemcpy(d_doses, h_doses.data(), n_frames * sizeof(float), cudaMemcpyHostToDevice));

    // Empirical weights need [doses | lns | dB] in double and a double
    // normalization plane; both are extra allocations, made only when enabled.
    double *d_emp_params = nullptr, *d_emp_normalization = nullptr;
    if (empirical != nullptr) {
        std::vector<double> h_params(3 * (size_t)n_frames);
        for (int i = 0; i < n_frames; i++) {
            h_params[i] = doses[i];
            h_params[n_frames + i] = empirical->log_scale[i];
            h_params[2 * n_frames + i] = empirical->delta_B[i];
        }
        HANDLE_ERROR(cudaMalloc((void**)&d_emp_params, h_params.size() * sizeof(double)));
        memory_cleanup.add(d_emp_params);
        total_vram_allocated += h_params.size() * sizeof(double);
        HANDLE_ERROR(cudaMemcpy(d_emp_params, h_params.data(), h_params.size() * sizeof(double), cudaMemcpyHostToDevice));
        HANDLE_ERROR(cudaMalloc((void**)&d_emp_normalization, (size_t)nfy * nfx * sizeof(double)));
        memory_cleanup.add(d_emp_normalization);
        total_vram_allocated += (size_t)nfy * nfx * sizeof(double);
    }
    const double nfx2_d = (double)(nfx - 1) * (nfx - 1) * 4, nfy2_d = (double)nfy * nfy;

    // The resident session already owns the same geometry/type/batch plan.
    // All executions and their completion events use stream0, so borrowing its
    // live shared work area cannot overlap another session transform. Only the
    // zero-handle fallback creates an owner; borrowed handles never enter RAII.
    cufftHandle plan_c2r = borrowed_c2r;
    if (plan_c2r == 0) {
        int n[2] = {ny, nx};
        CUFFT_CHECK(cufftCreate(&plan_c2r));
        plan_cleanup.take(plan_c2r);
        size_t plan_work_bytes = 0;
        CUFFT_CHECK(cufftMakePlanMany(plan_c2r, 2, n, NULL, 1, 0, NULL, 1, 0, CUFFT_C2R, 1, &plan_work_bytes));
        size_t cufft_work_size = 0;
        CUFFT_CHECK(cufftGetSize(plan_c2r, &cufft_work_size));
        total_vram_allocated += cufft_work_size;
    }

    dim3 blockDW(16, 16);
    dim3 gridDW((nfx + 15) / 16, (nfy + 15) / 16);

    dim3 blockInterp(16, 16);
    dim3 gridInterp((nx + 15) / 16, (ny + 15) / 16);

    // Complete normalization before any frame consumes its plane. This stays
    // inside setup-inclusive reconstruction timing and dose-kernel telemetry.
    HANDLE_ERROR(cudaEventRecord(ev_start_dw));
    if (empirical != nullptr) {
        computeEmpiricalNormalizationKernel<<<gridDW, blockDW>>>(
            d_emp_normalization, nfx, nfy, nfy_half, nfx2_d, nfy2_d, (double)apix, d_emp_params, n_frames
        );
    } else {
        computeDoseNormalizationKernel<<<gridDW, blockDW>>>(
            d_normalization, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix, d_doses, n_frames
        );
    }
    LAUNCH_HANDLE_ERROR(cudaGetLastError());
    HANDLE_ERROR(cudaEventRecord(ev_stop_dw));
    HANDLE_ERROR(cudaEventSynchronize(ev_stop_dw));
    float total_dw_ms = 0.0f;
    HANDLE_ERROR(cudaEventElapsedTime(&total_dw_ms, ev_start_dw, ev_stop_dw));
    float total_cufft_ms = 0.0f;
    float total_interp_ms = 0.0f;
    // Per-frame event timing exists only for the log; each timed stage forces a
    // host wait. Without --profile the frames queue in order on stream 0: the
    // weight, C2R and accumulate are stream-ordered, the checked
    // normalization completion above still precedes the first frame, and the
    // final blocking download is the completion point. #139 measured this shape
    // at -2.31 ms/movie (161/168 movies faster) with bit-exact products.
    const bool timed = StageProfile::instance().deviceTiming();

    for (int iframe = 0; iframe < n_frames; iframe++) {
        // The weight kernel reads the resident frame and writes the weighted
        // frame into the C2R input scratch: no per-frame device copy, and the
        // resident Fourier frame is never written.
        const float2 *src_frame = (const float2*)d_Fframes + (size_t)iframe * nfy * nfx;

        // Dose weighting
        if (timed) HANDLE_ERROR(cudaEventRecord(ev_start_dw));
        if (empirical != nullptr) {
            applyEmpiricalWeightKernel<<<gridDW, blockDW>>>(
                src_frame, d_Fframe, nfx, nfy, nfy_half, nfx2_d, nfy2_d, (double)apix, d_emp_params, n_frames, iframe, d_emp_normalization
            );
        } else {
            applyDoseWeightKernel<<<gridDW, blockDW>>>(
                src_frame, d_Fframe, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix, d_doses, n_frames, iframe, d_normalization
            );
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
        if (timed) {
            HANDLE_ERROR(cudaEventRecord(ev_stop_dw));
            HANDLE_ERROR(cudaEventSynchronize(ev_stop_dw));
            float dw_ms = 0.0f;
            HANDLE_ERROR(cudaEventElapsedTime(&dw_ms, ev_start_dw, ev_stop_dw));
            total_dw_ms += dw_ms;
        }

        // Inverse FFT
        if (timed) HANDLE_ERROR(cudaEventRecord(ev_start_cufft));
        LAUNCH_HANDLE_ERROR(mc_cuda::projectHermitianColumns((cufftComplex*)d_Fframe, nx, ny));
        CUFFT_CHECK(cufftExecC2R(plan_c2r, (cufftComplex*)d_Fframe, (cufftReal*)d_Iframe));
        if (timed) {
            HANDLE_ERROR(cudaEventRecord(ev_stop_cufft));
            HANDLE_ERROR(cudaEventSynchronize(ev_stop_cufft));
            float cufft_ms = 0.0f;
            HANDLE_ERROR(cudaEventElapsedTime(&cufft_ms, ev_start_cufft, ev_stop_cufft));
            total_cufft_ms += cufft_ms;
        }

        // Interpolate and accumulate
        if (timed) HANDLE_ERROR(cudaEventRecord(ev_start_interp));
        if (model != nullptr && cubic) {
            interpolateAndAccumulatePolynomialCubicKernel<<<gridInterp, blockInterp>>>(
                d_Isum, nullptr, d_Iframe, nx, ny, polynomialForFrameD(*model, iframe));
        } else if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);

            interpolateAndAccumulatePolynomialKernel<<<gridInterp, blockInterp>>>(
                d_Isum, nullptr, d_Iframe, nx, ny,
                coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]
            );
        } else {
            size_t total_pixels = (size_t)ny * nx;
            int block1D = 256;
            int grid1D = (total_pixels + block1D - 1) / block1D;
            accumulateDirectKernel<<<grid1D, block1D>>>(d_Isum, nullptr, d_Iframe, total_pixels);
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
        if (timed) {
            HANDLE_ERROR(cudaEventRecord(ev_stop_interp));
            HANDLE_ERROR(cudaEventSynchronize(ev_stop_interp));
            float interp_ms = 0.0f;
            HANDLE_ERROR(cudaEventElapsedTime(&interp_ms, ev_start_interp, ev_stop_interp));
            total_interp_ms += interp_ms;
        }
    }

    // Single D2H download of reconstructed image. Staging it through a pinned
    // buffer was measured and rejected (docs/host_device_overheads.md): the
    // extra 57 MB host copy costs more than the faster PCIe transfer saves.
    HANDLE_ERROR(cudaMemcpy(Isum().data, d_Isum, sz_iframe, cudaMemcpyDeviceToHost));

    HANDLE_ERROR(cudaEventRecord(ev_stop_total));
    HANDLE_ERROR(cudaEventSynchronize(ev_stop_total));
    float total_ms = 0.0f;
    HANDLE_ERROR(cudaEventElapsedTime(&total_ms, ev_start_total, ev_stop_total));

    logfile << " [CUDA Dose-Weighted Reconstruction Profile (Resident VRAM)]" << std::endl;
    logfile << "  Device: " << device_id << ", Frames: " << n_frames << ", Size: " << nx << "x" << ny << std::endl;
    logfile << "  Peak VRAM: " << std::fixed << std::setprecision(2)
            << (total_vram_allocated / (1024.0 * 1024.0)) << " MiB" << std::endl;
    if (timed) {
        logfile << "  Dose Weighting Kernel: " << total_dw_ms << " ms" << std::endl;
        logfile << "  cuFFT C2R Execution:   " << total_cufft_ms << " ms" << std::endl;
        logfile << "  Interpolation & Accum: " << total_interp_ms << " ms" << std::endl;
    } else {
        logfile << "  Per-stage timing:      not measured (enable with --profile)" << std::endl;
    }
    logfile << "  Total DW Reconstruction Time: " << total_ms << " ms" << std::endl;

    const cufftResult plan_release = plan_cleanup.releaseAll();
    const cudaError_t memory_release = memory_cleanup.releaseAll();
    const cudaError_t event_release = event_cleanup.releaseAll();
    CUFFT_CHECK(plan_release);
    HANDLE_ERROR(memory_release);
    HANDLE_ERROR(event_release);
    return true;
}

bool cudaDoseWeightAndInterpolate(
    const std::vector<MultidimArray<fComplex> > &Fframes,
    Image<float> &Isum,
    const std::vector<RFLOAT> &doses,
    const RFLOAT apix,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    CudaFailureState *failure,
    const ReconstructionOptions *options)
{
    const int n_frames = Fframes.size();
    if (n_frames == 0) return true;

    const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
    const int nx = (nfx - 1) * 2, ny = nfy;
    const size_t sz_fframes = (size_t)n_frames * nfy * nfx * sizeof(float2);

    mc_cuda::ScopedDeviceMemory<8> memory_cleanup(failure);
    float2 *d_Fframes = nullptr;
    HANDLE_ERROR(cudaSetDevice(device_id));
    HANDLE_ERROR(cudaMalloc((void**)&d_Fframes, sz_fframes));
    memory_cleanup.add(d_Fframes);

    for (int iframe = 0; iframe < n_frames; iframe++) {
        HANDLE_ERROR(cudaMemcpy(
            d_Fframes + (size_t)iframe * nfy * nfx,
            Fframes[iframe].data,
            (size_t)nfy * nfx * sizeof(float2),
            cudaMemcpyHostToDevice
        ));
    }

    bool res = cudaDoseWeightAndInterpolateDevice(
        (const cufftComplex*)d_Fframes, Isum, nx, ny, n_frames, doses, apix, model, device_id, logfile, failure,
        0, nullptr, options
    );

    const cudaError_t memory_release = memory_cleanup.releaseAll();
    HANDLE_ERROR(memory_release);
    return res;
}

bool cudaRealSpaceInterpolationDevice(
    const float *d_Iframes,
    Image<float> &Isum,
    Image<float> *Isum_even,
    Image<float> *Isum_odd,
    const int nx, const int ny, const int n_frames,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    CudaFailureState *failure,
    const ReconstructionOptions *options)
{
    if (n_frames == 0) return true;
    const bool cubic = options != nullptr && options->cubic;

    int dev_count = 0;
    cudaError_t count_err = cudaGetDeviceCount(&dev_count);
    if (count_err != cudaSuccess || dev_count == 0) {
        REPORT_ERROR("No CUDA capable devices found");
    }
    if (device_id < 0 || device_id >= dev_count) {
        REPORT_ERROR_STR("Invalid CUDA device ID: " << device_id << " (system has " << dev_count << " devices)");
    }
    HANDLE_ERROR(cudaSetDevice(device_id));

    mc_cuda::ScopedDeviceMemory<8> memory_cleanup(failure);
    mc_cuda::ScopedCudaEvents<8> event_cleanup(failure);

    const size_t sz_iframe = (size_t)ny * nx * sizeof(float);

    cudaEvent_t ev_start_total, ev_stop_total;
    HANDLE_ERROR(cudaEventCreate(&ev_start_total));
    event_cleanup.add(ev_start_total);
    HANDLE_ERROR(cudaEventCreate(&ev_stop_total));
    event_cleanup.add(ev_stop_total);
    HANDLE_ERROR(cudaEventRecord(ev_start_total));

    float *d_Isum = nullptr;
    float *d_Isum_even = nullptr;
    float *d_Isum_odd = nullptr;

    size_t total_vram_allocated = 0;
    HANDLE_ERROR(cudaMalloc((void**)&d_Isum, sz_iframe));
    memory_cleanup.add(d_Isum);
    total_vram_allocated += sz_iframe;
    HANDLE_ERROR(cudaMemset(d_Isum, 0, sz_iframe));

    if (Isum_even != nullptr && Isum_odd != nullptr) {
        HANDLE_ERROR(cudaMalloc((void**)&d_Isum_even, sz_iframe));
        memory_cleanup.add(d_Isum_even);
        total_vram_allocated += sz_iframe;
        HANDLE_ERROR(cudaMemset(d_Isum_even, 0, sz_iframe));

        HANDLE_ERROR(cudaMalloc((void**)&d_Isum_odd, sz_iframe));
        memory_cleanup.add(d_Isum_odd);
        total_vram_allocated += sz_iframe;
        HANDLE_ERROR(cudaMemset(d_Isum_odd, 0, sz_iframe));
    }

    dim3 blockInterp(16, 16);
    dim3 gridInterp((nx + 15) / 16, (ny + 15) / 16);

    for (int iframe = 0; iframe < n_frames; iframe++) {
        const float *d_Iframe = d_Iframes + (size_t)iframe * ny * nx;

        float *d_sub = nullptr;
        if (d_Isum_even != nullptr && d_Isum_odd != nullptr) {
            d_sub = (iframe % 2 == 0) ? d_Isum_even : d_Isum_odd;
        }

        if (model != nullptr && cubic) {
            interpolateAndAccumulatePolynomialCubicKernel<<<gridInterp, blockInterp>>>(
                d_Isum, d_sub, d_Iframe, nx, ny, polynomialForFrameD(*model, iframe));
        } else if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);

            interpolateAndAccumulatePolynomialKernel<<<gridInterp, blockInterp>>>(
                d_Isum, d_sub, d_Iframe, nx, ny,
                coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]
            );
        } else {
            size_t total_pixels = (size_t)ny * nx;
            int block1D = 256;
            int grid1D = (total_pixels + block1D - 1) / block1D;
            accumulateDirectKernel<<<grid1D, block1D>>>(d_Isum, d_sub, d_Iframe, total_pixels);
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
    }

    // Download final sum
    HANDLE_ERROR(cudaMemcpy(Isum().data, d_Isum, sz_iframe, cudaMemcpyDeviceToHost));
    if (Isum_even != nullptr && Isum_odd != nullptr) {
        HANDLE_ERROR(cudaMemcpy((*Isum_even)().data, d_Isum_even, sz_iframe, cudaMemcpyDeviceToHost));
        HANDLE_ERROR(cudaMemcpy((*Isum_odd)().data, d_Isum_odd, sz_iframe, cudaMemcpyDeviceToHost));
    }

    HANDLE_ERROR(cudaEventRecord(ev_stop_total));
    HANDLE_ERROR(cudaEventSynchronize(ev_stop_total));
    float total_ms = 0.0f;
    HANDLE_ERROR(cudaEventElapsedTime(&total_ms, ev_start_total, ev_stop_total));

    logfile << " [CUDA Unweighted Reconstruction Profile (Resident VRAM)]" << std::endl;
    logfile << "  Device: " << device_id << ", Frames: " << n_frames << ", Size: " << nx << "x" << ny << std::endl;
    logfile << "  Peak VRAM: " << std::fixed << std::setprecision(2)
            << (total_vram_allocated / (1024.0 * 1024.0)) << " MiB" << std::endl;
    logfile << "  Total Unweighted Reconstruction Time: " << total_ms << " ms" << std::endl;

    const cudaError_t memory_release = memory_cleanup.releaseAll();
    const cudaError_t event_release = event_cleanup.releaseAll();
    HANDLE_ERROR(memory_release);
    HANDLE_ERROR(event_release);
    return true;
}

bool cudaRealSpaceInterpolation(
    Image<float> &Isum,
    Image<float> *Isum_even,
    Image<float> *Isum_odd,
    const std::vector<Image<float> > &Iframes,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    CudaFailureState *failure,
    const ReconstructionOptions *options)
{
    const int n_frames = Iframes.size();
    if (n_frames == 0) return true;

    const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
    const size_t sz_iframes = (size_t)n_frames * ny * nx * sizeof(float);

    mc_cuda::ScopedDeviceMemory<8> memory_cleanup(failure);
    float *d_Iframes = nullptr;
    HANDLE_ERROR(cudaSetDevice(device_id));
    HANDLE_ERROR(cudaMalloc((void**)&d_Iframes, sz_iframes));
    memory_cleanup.add(d_Iframes);

    for (int iframe = 0; iframe < n_frames; iframe++) {
        HANDLE_ERROR(cudaMemcpy(
            d_Iframes + (size_t)iframe * ny * nx,
            Iframes[iframe]().data,
            (size_t)ny * nx * sizeof(float),
            cudaMemcpyHostToDevice
        ));
    }

    bool res = cudaRealSpaceInterpolationDevice(
        d_Iframes, Isum, Isum_even, Isum_odd, nx, ny, n_frames, model, device_id, logfile, failure, options
    );

    const cudaError_t memory_release = memory_cleanup.releaseAll();
    HANDLE_ERROR(memory_release);
    return res;
}

bool cudaCrossFrameShellStats(
    const cufftComplex *d_Fframes,
    int nx, int ny, int n_frames,
    empdw::ShellStats &stats,
    cufftComplex *r_scratch,
    int device_id,
    std::ostream &logfile,
    CudaFailureState *failure)
{
    if (n_frames == 0) return true;
    if (stats.nx != nx || stats.ny != ny || stats.n_frames != n_frames || stats.n_shells <= 0) {
        logfile << "Cross-frame statistics geometry does not match the resident frames" << std::endl;
        return false;
    }
    HANDLE_ERROR(cudaSetDevice(device_id));
    mc_cuda::ScopedDeviceMemory<8> memory_cleanup(failure);
    const int nfx = nx / 2 + 1, ns = stats.n_shells;
    const size_t plane = (size_t)ny * nfx;
    float2 *d_R = (float2*)r_scratch;
    if (d_R == nullptr) {
        HANDLE_ERROR(cudaMalloc((void**)&d_R, plane * sizeof(float2)));
        memory_cleanup.add(d_R);
    }
    double *d_rows = nullptr, *d_out = nullptr;
    HANDLE_ERROR(cudaMalloc((void**)&d_rows, (size_t)ny * 2 * ns * sizeof(double)));
    memory_cleanup.add(d_rows);
    HANDLE_ERROR(cudaMalloc((void**)&d_out, (size_t)n_frames * 2 * ns * sizeof(double)));
    memory_cleanup.add(d_out);

    const float2 *d_F = (const float2*)d_Fframes;
    sumFourierFramesKernel<<<(unsigned)((plane + 255) / 256), 256>>>(d_F, d_R, plane, n_frames);
    LAUNCH_HANDLE_ERROR(cudaGetLastError());
    const unsigned row_blocks = (unsigned)((ny + kStatsWarps - 1) / kStatsWarps);
    const size_t shared = (size_t)kStatsWarps * 2 * ns * sizeof(double);
    for (int f = 0; f < n_frames; f++) {
        crossShellRowKernel<<<row_blocks, 32 * kStatsWarps, shared>>>(d_F + (size_t)f * plane, d_R, nx, ny, ns, d_rows);
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
        crossShellReduceKernel<<<(2 * ns + 127) / 128, 128>>>(d_rows, ny, ns, d_out + (size_t)f * 2 * ns);
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
    }
    std::vector<double> h_out((size_t)n_frames * 2 * ns);
    HANDLE_ERROR(cudaMemcpy(h_out.data(), d_out, h_out.size() * sizeof(double), cudaMemcpyDeviceToHost));
    for (int f = 0; f < n_frames; f++)
        for (int s = 0; s < ns; s++) {
            stats.C[(size_t)f * ns + s] += h_out[((size_t)f * ns + s) * 2];
            stats.V[(size_t)f * ns + s] += h_out[((size_t)f * ns + s) * 2 + 1];
        }
    const cudaError_t memory_release = memory_cleanup.releaseAll();
    HANDLE_ERROR(memory_release);
    return true;
}

#endif // _CUDA_ENABLED
