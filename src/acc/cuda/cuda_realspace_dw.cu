#include "src/acc/cuda/cuda_hermitian.cuh"
#ifdef _CUDA_ENABLED

#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/acc/cuda/cuda_settings.h"
#include "src/error.h"
#include "src/local_interp.h"
#include "src/warp_floor.h"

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
// Frame polynomial coefficients stay in double, as the CPU's RFLOAT sums do (#259); the
// kernel narrows them itself where it needs float. Narrowed here they would perturb the
// fitted shift by ~1e-6 px and flip the border branch of a pixel that close to nx-1 / ny-1.
struct FramePolynomial {
    double x[6];
    double y[6];
};

FramePolynomial polynomialForFrame(const ThirdOrderPolynomialModel &model, int iframe) {
    const double z = (double)iframe, z2 = z * z, z3 = z * z2;
    FramePolynomial result;
    for (int i = 0; i < 6; ++i) {
        const int c = 3 * i;
        result.x[i] = model.coeffX(c) * z + model.coeffX(c + 1) * z2 + model.coeffX(c + 2) * z3;
        result.y[i] = model.coeffY(c) * z + model.coeffY(c + 1) * z2 + model.coeffY(c + 2) * z3;
    }
    return result;
}
} // namespace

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

// Polynomial real-space bilinear interpolation & accumulation kernel.
//
// The border decision (x0, y0 and the validity tests) is made from coordinates, a
// polynomial and frame coefficients evaluated in double, as on the CPU (#259): a float
// evaluation is off by ~1e-6 px, enough to send a pixel whose source lies that close to
// nx-1 / ny-1 to the other branch. The interpolation weights and the sum stay in float,
// byte for byte as before, because the dose-weighting oracles freeze that arithmetic; a
// double weight would move every interior pixel by float rounding.
__global__ void interpolateAndAccumulatePolynomialKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    double x_C0, double x_C1, double x_C2, double x_C3, double x_C4, double x_C5,
    double y_C0, double y_C1, double y_C2, double y_C3, double y_C4, double y_C5)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    // Branch decision: all double.
    const double xd = (double)ix / (double)nx - 0.5;
    const double yd = (double)iy / (double)ny - 0.5;
    const double x_fitted_d = x_C0 + (x_C1 + x_C2 * xd) * xd + (x_C3 + x_C4 * yd + x_C5 * xd) * yd;
    const double y_fitted_d = y_C0 + (y_C1 + y_C2 * xd) * xd + (y_C3 + y_C4 * yd + y_C5 * xd) * yd;
    int x0 = mc_warp::floorToInt((double)ix - x_fitted_d);
    int y0 = mc_warp::floorToInt((double)iy - y_fitted_d);
    int x1 = x0 + 1;
    int y1 = y0 + 1;

    // Weights: the original float arithmetic.
    const float x = (float)ix / (float)nx - 0.5f;
    const float y = (float)iy / (float)ny - 0.5f;
    const float fx_C0 = (float)x_C0, fx_C1 = (float)x_C1, fx_C2 = (float)x_C2,
                fx_C3 = (float)x_C3, fx_C4 = (float)x_C4, fx_C5 = (float)x_C5;
    const float fy_C0 = (float)y_C0, fy_C1 = (float)y_C1, fy_C2 = (float)y_C2,
                fy_C3 = (float)y_C3, fy_C4 = (float)y_C4, fy_C5 = (float)y_C5;
    const float x_fitted = fx_C0 + (fx_C1 + fx_C2 * x) * x + (fx_C3 + fx_C4 * y + fx_C5 * x) * y;
    const float y_fitted = fy_C0 + (fy_C1 + fy_C2 * x) * x + (fy_C3 + fy_C4 * y + fy_C5 * x) * y;
    const float x_target = (float)ix - x_fitted;
    const float y_target = (float)iy - y_fitted;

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

// Cubic (Keys a = -0.5) variant of interpolateAndAccumulatePolynomialKernel.
// Source coordinates and weights in double; guarded floor via mc_warp::floorToInt;
// the border branch and its nearest-pixel fallback match the bilinear kernel.
__global__ void interpolateAndAccumulatePolynomialCubicKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    FramePolynomial c)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    const double x = (double)ix / nx - 0.5;
    const double y = (double)iy / ny - 0.5;
    const double x_fitted = c.x[0] + (c.x[1] + c.x[2] * x) * x + (c.x[3] + c.x[4] * y + c.x[5] * x) * y;
    const double y_fitted = c.y[0] + (c.y[1] + c.y[2] * x) * x + (c.y[3] + c.y[4] * y + c.y[5] * x) * y;
    const double xt = (double)ix - x_fitted, yt = (double)iy - y_fitted;

    int x0 = mc_warp::floorToInt(xt);
    int y0 = mc_warp::floorToInt(yt);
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
    const bool use_cubic = options && options->cubic;
    if (n_frames == 0) return true;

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
    computeDoseNormalizationKernel<<<gridDW, blockDW>>>(
        d_normalization, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix, d_doses, n_frames
    );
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
        applyDoseWeightKernel<<<gridDW, blockDW>>>(
            src_frame, d_Fframe, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix, d_doses, n_frames, iframe, d_normalization
        );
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
        if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);
            if (use_cubic) {
                interpolateAndAccumulatePolynomialCubicKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, nullptr, d_Iframe, nx, ny, coeff);
            } else {
                interpolateAndAccumulatePolynomialKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, nullptr, d_Iframe, nx, ny,
                    coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                    coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]
                );
            }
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
        (const cufftComplex*)d_Fframes, Isum, nx, ny, n_frames, doses, apix, model, device_id, logfile, failure, 0, nullptr, options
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
    const bool use_cubic = options && options->cubic;
    if (n_frames == 0) return true;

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

        if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);
            if (use_cubic) {
                interpolateAndAccumulatePolynomialCubicKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, d_sub, d_Iframe, nx, ny, coeff);
            } else {
                interpolateAndAccumulatePolynomialKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, d_sub, d_Iframe, nx, ny,
                    coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                    coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]
                );
            }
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

// ============================================================================
// MotionCorr v2 CUDA dose/blur weighting & per-axis border-clamped unwarping
// ============================================================================

__device__ __forceinline__ double devBlurSinc(double u) {
    const double au = fabs(u);
    const double pu = 3.14159265358979323846 * u;
    if (au < 1e-4) {
        return 1.0 - (pu * pu) / 6.0;
    }
    return sinpi(u) / pu;
}

__global__ void computeBlurDoseNormalizationKernel(
    float * __restrict__ d_normalization,
    double * __restrict__ d_inv_Ne,
    int nfx, int nfy, int nfy_half,
    double nx_d, double ny_d, double apix,
    const float * __restrict__ d_doses,
    const double * __restrict__ d_vx,
    const double * __restrict__ d_vy,
    int n_frames, int blur_signed)
{
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= nfx || y >= nfy) return;

    size_t idx = (size_t)y * nfx + x;
    int ly = (y > nfy_half) ? (y - nfy) : y;

    if (x == 0 && ly == 0) {
        d_normalization[idx] = sqrtf((float)n_frames);
        if (d_inv_Ne) d_inv_Ne[idx] = 0.0;
        return;
    }

    double kx = (double)x / nx_d;
    double ky = (double)ly / ny_d;
    double dinv = sqrt(kx * kx + ky * ky) / apix;
    double Ne = (0.245 * pow(dinv, -1.665) + 2.81) * 2.0;
    double inv_Ne = 1.0 / Ne;
    if (d_inv_Ne) d_inv_Ne[idx] = inv_Ne;

    double sum_weight_sq = 0.0;
    for (int j = 0; j < n_frames; j++) {
        double a = exp(-(double)d_doses[j] * inv_Ne);
        double h = devBlurSinc(kx * d_vx[j] + ky * d_vy[j]);
        if (!blur_signed && h < 0.0) h = 0.0;
        double w = a * h;
        sum_weight_sq += w * w;
    }
    d_normalization[idx] = (float)sqrt(sum_weight_sq + 1e-12);
}

__global__ void applyBlurDoseWeightKernel(
    const float2 * __restrict__ d_src,
    float2 * __restrict__ d_dst,
    int nfx, int nfy, int nfy_half,
    double nx_d, double ny_d,
    const float * __restrict__ d_doses,
    const double * __restrict__ d_vx,
    const double * __restrict__ d_vy,
    int n_frames, int iframe, int blur_signed,
    const float * __restrict__ d_normalization,
    const double * __restrict__ d_inv_Ne)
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

    double kx = (double)x / nx_d;
    double ky = (double)ly / ny_d;
    double a = exp(-(double)d_doses[iframe] * d_inv_Ne[idx]);
    double h = devBlurSinc(kx * d_vx[iframe] + ky * d_vy[iframe]);
    if (!blur_signed && h < 0.0) h = 0.0;
    float norm_weight = (float)((a * h) / (double)d_normalization[idx]);

    const float2 v = d_src[idx];
    d_dst[idx].x = v.x * norm_weight;
    d_dst[idx].y = v.y * norm_weight;
}

// V2 real-space bilinear interpolation with independent per-axis clamping in double.
__global__ void interpolateAndAccumulatePolynomialV2Kernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    double x_C0, double x_C1, double x_C2, double x_C3, double x_C4, double x_C5,
    double y_C0, double y_C1, double y_C2, double y_C3, double y_C4, double y_C5)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    double x = (double)ix / (double)nx - 0.5;
    double y = (double)iy / (double)ny - 0.5;

    double x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
    double y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;

    double x_src = (double)ix - x_fitted;
    double y_src = (double)iy - y_fitted;

    double max_x = (double)(nx > 1 ? nx - 1 : 0);
    double max_y = (double)(ny > 1 ? ny - 1 : 0);
    // NaN-safe clamp: !(v >= 0.0) catches NaN and negative values.
    if (!(x_src >= 0.0)) x_src = 0.0;
    else if (x_src > max_x) x_src = max_x;
    if (!(y_src >= 0.0)) y_src = 0.0;
    else if (y_src > max_y) y_src = max_y;

    int x0, x1, y0, y1;
    float fx, fy;
    if (nx <= 1) {
        x0 = 0; x1 = 0; fx = 0.0f;
    } else {
        x0 = mc_warp::floorToInt(x_src);
        if (x0 >= nx - 1) x0 = nx - 2;
        x1 = x0 + 1;
        fx = (float)(x_src - (double)x0);
    }
    if (ny <= 1) {
        y0 = 0; y1 = 0; fy = 0.0f;
    } else {
        y0 = mc_warp::floorToInt(y_src);
        if (y0 >= ny - 1) y0 = ny - 2;
        y1 = y0 + 1;
        fy = (float)(y_src - (double)y0);
    }

    float d00 = d_Iframe[(size_t)y0 * nx + x0];
    float d01 = d_Iframe[(size_t)y0 * nx + x1];
    float d10 = d_Iframe[(size_t)y1 * nx + x0];
    float d11 = d_Iframe[(size_t)y1 * nx + x1];

    float dx0 = d00 + (d01 - d00) * fx;
    float dx1 = d10 + (d11 - d10) * fx;
    float val = dx0 + (dx1 - dx0) * fy;

    size_t out_idx = (size_t)iy * nx + ix;
    d_Isum[out_idx] += val;
    if (d_Isum_sub != nullptr) {
        d_Isum_sub[out_idx] += val;
    }
}

// V2 real-space cubic (Keys a = -0.5) interpolation with NaN-safe per-axis clamping
// and guarded mc_warp::floorToInt.
__global__ void interpolateAndAccumulatePolynomialV2CubicKernel(
    float * __restrict__ d_Isum,
    float * __restrict__ d_Isum_sub,
    const float * __restrict__ d_Iframe,
    int nx, int ny,
    FramePolynomial c)
{
    int ix = blockIdx.x * blockDim.x + threadIdx.x;
    int iy = blockIdx.y * blockDim.y + threadIdx.y;
    if (ix >= nx || iy >= ny) return;

    const double x = (double)ix / (double)nx - 0.5;
    const double y = (double)iy / (double)ny - 0.5;
    const double x_fitted = c.x[0] + (c.x[1] + c.x[2] * x) * x + (c.x[3] + c.x[4] * y + c.x[5] * x) * y;
    const double y_fitted = c.y[0] + (c.y[1] + c.y[2] * x) * x + (c.y[3] + c.y[4] * y + c.y[5] * x) * y;
    double x_src = (double)ix - x_fitted;
    double y_src = (double)iy - y_fitted;

    const double max_x = (double)(nx > 1 ? nx - 1 : 0);
    const double max_y = (double)(ny > 1 ? ny - 1 : 0);
    if (!(x_src >= 0.0)) x_src = 0.0;
    else if (x_src > max_x) x_src = max_x;
    if (!(y_src >= 0.0)) y_src = 0.0;
    else if (y_src > max_y) y_src = max_y;

    double val = 0.0;
    if (nx <= 1 || ny <= 1) {
        val = (double)d_Iframe[0];
    } else {
        int x0 = mc_warp::floorToInt(x_src);
        if (x0 >= nx - 1) x0 = nx - 2;
        int y0 = mc_warp::floorToInt(y_src);
        if (y0 >= ny - 1) y0 = ny - 2;
        val = keysCubicSample(d_Iframe, nx, ny, x0, y0, x_src - (double)x0, y_src - (double)y0);
    }

    const size_t out_idx = (size_t)iy * nx + ix;
    d_Isum[out_idx] = (float)((double)d_Isum[out_idx] + val);
    if (d_Isum_sub != nullptr) {
        d_Isum_sub[out_idx] = (float)((double)d_Isum_sub[out_idx] + val);
    }
}

bool cudaDoseWeightAndInterpolateDeviceV2(
    const cufftComplex *d_Fframes,
    Image<float> &Isum,
    const int nx, const int ny, const int n_frames,
    const std::vector<RFLOAT> &doses,
    const RFLOAT apix,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    bool use_blur_weighting,
    const std::vector<double> *vel_x,
    const std::vector<double> *vel_y,
    bool blur_signed,
    CudaFailureState *failure,
    cufftHandle borrowed_c2r,
    const DoseWeightScratch *scratch,
    const ReconstructionOptions *options)
{
    const bool use_cubic = options && options->cubic;
    if (n_frames == 0) return true;
    int dev_count = 0;
    cudaError_t count_err = cudaGetDeviceCount(&dev_count);
    if (count_err != cudaSuccess || dev_count == 0) REPORT_ERROR("No CUDA capable devices found");
    if (device_id < 0 || device_id >= dev_count) {
        REPORT_ERROR_STR("Invalid CUDA device ID: " << device_id);
    }
    HANDLE_ERROR(cudaSetDevice(device_id));

    mc_cuda::ScopedDeviceMemory<10> memory_cleanup(failure);
    mc_cuda::ScopedCudaEvents<4> event_cleanup(failure);
    mc_cuda::ScopedCufftPlan plan_cleanup(failure);

    const int nfx = nx / 2 + 1, nfy = ny, nfy_half = nfy / 2;
    const float nfy2 = (float)nfy * (float)nfy;
    const float nfx2 = (float)(nfx - 1) * (float)(nfx - 1) * 4.0f;
    const size_t sz_fframe = (size_t)nfy * nfx * sizeof(float2);
    const size_t sz_iframe = (size_t)ny * nx * sizeof(float);
    const size_t sz_normalization = (size_t)nfy * nfx * sizeof(float);

    const bool use_blur = use_blur_weighting && vel_x && vel_y &&
                          (int)vel_x->size() == n_frames && (int)vel_y->size() == n_frames;

    float2 *d_Ftemp = nullptr;
    float *d_Iframe = nullptr;
    float *d_Isum = nullptr;
    float *d_normalization = nullptr;
    float *d_doses = nullptr;
    double *d_vx = nullptr, *d_vy = nullptr, *d_inv_Ne = nullptr;

    if (scratch && scratch->fourier && scratch->block) {
        const auto lay = mc_cuda::doseScratchLayout(nx, ny, n_frames);
        d_Ftemp = (float2*)scratch->fourier;
        d_Isum = (float*)(scratch->block + lay.accumulator_offset);
        d_Iframe = (float*)(scratch->block + lay.real_offset);
        d_normalization = (float*)(scratch->block + lay.normalization_offset);
        d_doses = (float*)(scratch->block + lay.doses_offset);
    } else {
        if (scratch && scratch->fourier) {
            d_Ftemp = (float2*)scratch->fourier;
        } else {
            HANDLE_ERROR(cudaMalloc((void**)&d_Ftemp, sz_fframe));
            memory_cleanup.add(d_Ftemp);
        }
        HANDLE_ERROR(cudaMalloc((void**)&d_Isum, sz_iframe));
        memory_cleanup.add(d_Isum);
        HANDLE_ERROR(cudaMalloc((void**)&d_Iframe, sz_iframe));
        memory_cleanup.add(d_Iframe);
        HANDLE_ERROR(cudaMalloc((void**)&d_normalization, sz_normalization));
        memory_cleanup.add(d_normalization);
        HANDLE_ERROR(cudaMalloc((void**)&d_doses, (size_t)n_frames * sizeof(float)));
        memory_cleanup.add(d_doses);
    }

    HANDLE_ERROR(cudaMemset(d_Isum, 0, sz_iframe));
    std::vector<float> h_doses(n_frames);
    for (int i = 0; i < n_frames; ++i) h_doses[i] = (float)doses[i];
    HANDLE_ERROR(cudaMemcpy(d_doses, h_doses.data(), (size_t)n_frames * sizeof(float), cudaMemcpyHostToDevice));

    if (use_blur) {
        const size_t sz_vel = (size_t)n_frames * sizeof(double);
        const size_t sz_inv_ne = (size_t)nfy * nfx * sizeof(double);
        HANDLE_ERROR(cudaMalloc((void**)&d_vx, sz_vel)); memory_cleanup.add(d_vx);
        HANDLE_ERROR(cudaMalloc((void**)&d_vy, sz_vel)); memory_cleanup.add(d_vy);
        HANDLE_ERROR(cudaMalloc((void**)&d_inv_Ne, sz_inv_ne)); memory_cleanup.add(d_inv_Ne);
        HANDLE_ERROR(cudaMemcpy(d_vx, vel_x->data(), sz_vel, cudaMemcpyHostToDevice));
        HANDLE_ERROR(cudaMemcpy(d_vy, vel_y->data(), sz_vel, cudaMemcpyHostToDevice));
    }

    cufftHandle plan_c2r = borrowed_c2r;
    if (!plan_c2r) {
        CUFFT_CHECK(cufftPlan2d(&plan_c2r, ny, nx, CUFFT_C2R));
        plan_cleanup.take(plan_c2r);
    }

    cudaEvent_t ev_start, ev_stop;
    HANDLE_ERROR(cudaEventCreate(&ev_start)); event_cleanup.add(ev_start);
    HANDLE_ERROR(cudaEventCreate(&ev_stop)); event_cleanup.add(ev_stop);
    HANDLE_ERROR(cudaEventRecord(ev_start));

    dim3 blockDW(16, 16);
    dim3 gridDW((nfx + 15) / 16, (nfy + 15) / 16);
    dim3 blockInterp(16, 16);
    dim3 gridInterp((nx + 15) / 16, (ny + 15) / 16);

    if (use_blur) {
        computeBlurDoseNormalizationKernel<<<gridDW, blockDW>>>(
            d_normalization, d_inv_Ne, nfx, nfy, nfy_half,
            (double)nx, (double)ny, (double)apix,
            d_doses, d_vx, d_vy, n_frames, blur_signed ? 1 : 0);
    } else {
        computeDoseNormalizationKernel<<<gridDW, blockDW>>>(
            d_normalization, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix, d_doses, n_frames);
    }
    LAUNCH_HANDLE_ERROR(cudaGetLastError());

    for (int iframe = 0; iframe < n_frames; ++iframe) {
        const float2 *d_src = (const float2*)d_Fframes + (size_t)iframe * nfy * nfx;
        if (use_blur) {
            applyBlurDoseWeightKernel<<<gridDW, blockDW>>>(
                d_src, d_Ftemp, nfx, nfy, nfy_half,
                (double)nx, (double)ny,
                d_doses, d_vx, d_vy, n_frames, iframe, blur_signed ? 1 : 0, d_normalization, d_inv_Ne);
        } else {
            applyDoseWeightKernel<<<gridDW, blockDW>>>(
                d_src, d_Ftemp, nfx, nfy, nfy_half, nfx2, nfy2, (float)apix,
                d_doses, n_frames, iframe, d_normalization);
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
        LAUNCH_HANDLE_ERROR(mc_cuda::projectHermitianColumns((cufftComplex*)d_Ftemp, nx, ny, 1));
        CUFFT_CHECK(cufftExecC2R(plan_c2r, (cufftComplex*)d_Ftemp, (cufftReal*)d_Iframe));

        if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);
            if (use_cubic) {
                interpolateAndAccumulatePolynomialV2CubicKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, nullptr, d_Iframe, nx, ny, coeff);
            } else {
                interpolateAndAccumulatePolynomialV2Kernel<<<gridInterp, blockInterp>>>(
                    d_Isum, nullptr, d_Iframe, nx, ny,
                    coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                    coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]);
            }
        } else {
            size_t total_pixels = (size_t)ny * nx;
            int block1D = 256;
            int grid1D = (total_pixels + block1D - 1) / block1D;
            accumulateDirectKernel<<<grid1D, block1D>>>(d_Isum, nullptr, d_Iframe, total_pixels);
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
    }

    HANDLE_ERROR(cudaMemcpy(Isum().data, d_Isum, sz_iframe, cudaMemcpyDeviceToHost));
    HANDLE_ERROR(cudaEventRecord(ev_stop));
    HANDLE_ERROR(cudaEventSynchronize(ev_stop));
    float total_ms = 0.0f;
    HANDLE_ERROR(cudaEventElapsedTime(&total_ms, ev_start, ev_stop));

    logfile << " [CUDA v2 " << (use_blur ? "Blur+Dose" : "Dose") << " Reconstruction] "
            << std::fixed << std::setprecision(2) << total_ms << " ms"
            << (use_blur ? (blur_signed ? " (signed sinc)" : " (positive sinc)") : "") << std::endl;

    const cufftResult plan_release = plan_cleanup.releaseAll();
    const cudaError_t mem_release = memory_cleanup.releaseAll();
    const cudaError_t ev_release = event_cleanup.releaseAll();
    CUFFT_CHECK(plan_release);
    HANDLE_ERROR(mem_release);
    HANDLE_ERROR(ev_release);
    return true;
}

bool cudaDoseWeightAndInterpolateV2(
    const std::vector<MultidimArray<fComplex> > &Fframes,
    Image<float> &Isum,
    const std::vector<RFLOAT> &doses,
    const RFLOAT apix,
    const ThirdOrderPolynomialModel *model,
    const int device_id,
    std::ostream &logfile,
    bool use_blur_weighting,
    const std::vector<double> *vel_x,
    const std::vector<double> *vel_y,
    bool blur_signed,
    CudaFailureState *failure,
    const ReconstructionOptions *options)
{
    const int n_frames = (int)Fframes.size();
    if (n_frames == 0) return true;
    const int nx = XSIZE(Isum()), ny = YSIZE(Isum());
    const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
    const size_t sz_fframes = (size_t)n_frames * nfy * nfx * sizeof(float2);

    mc_cuda::ScopedDeviceMemory<1> mem(failure);
    cufftComplex *d_Fframes = nullptr;
    HANDLE_ERROR(cudaSetDevice(device_id));
    HANDLE_ERROR(cudaMalloc((void**)&d_Fframes, sz_fframes));
    mem.add(d_Fframes);

    for (int i = 0; i < n_frames; ++i) {
        HANDLE_ERROR(cudaMemcpy(d_Fframes + (size_t)i * nfy * nfx, Fframes[i].data,
            (size_t)nfy * nfx * sizeof(float2), cudaMemcpyHostToDevice));
    }

    bool res = cudaDoseWeightAndInterpolateDeviceV2(d_Fframes, Isum, nx, ny, n_frames, doses, apix,
        model, device_id, logfile, use_blur_weighting, vel_x, vel_y, blur_signed, failure, 0, nullptr, options);
    HANDLE_ERROR(mem.releaseAll());
    return res;
}

bool cudaRealSpaceInterpolationDeviceV2(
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
    const bool use_cubic = options && options->cubic;
    if (n_frames == 0) return true;
    int dev_count = 0;
    cudaError_t count_err = cudaGetDeviceCount(&dev_count);
    if (count_err != cudaSuccess || dev_count == 0) REPORT_ERROR("No CUDA capable devices found");
    if (device_id < 0 || device_id >= dev_count) {
        REPORT_ERROR_STR("Invalid CUDA device ID: " << device_id);
    }
    HANDLE_ERROR(cudaSetDevice(device_id));

    mc_cuda::ScopedDeviceMemory<4> memory_cleanup(failure);
    const size_t sz_iframe = (size_t)ny * nx * sizeof(float);
    float *d_Isum = nullptr, *d_Isum_even = nullptr, *d_Isum_odd = nullptr;

    HANDLE_ERROR(cudaMalloc((void**)&d_Isum, sz_iframe)); memory_cleanup.add(d_Isum);
    HANDLE_ERROR(cudaMemset(d_Isum, 0, sz_iframe));
    if (Isum_even && Isum_odd) {
        HANDLE_ERROR(cudaMalloc((void**)&d_Isum_even, sz_iframe)); memory_cleanup.add(d_Isum_even);
        HANDLE_ERROR(cudaMemset(d_Isum_even, 0, sz_iframe));
        HANDLE_ERROR(cudaMalloc((void**)&d_Isum_odd, sz_iframe)); memory_cleanup.add(d_Isum_odd);
        HANDLE_ERROR(cudaMemset(d_Isum_odd, 0, sz_iframe));
    }

    dim3 blockInterp(16, 16);
    dim3 gridInterp((nx + 15) / 16, (ny + 15) / 16);
    for (int iframe = 0; iframe < n_frames; ++iframe) {
        const float *d_Iframe = d_Iframes + (size_t)iframe * ny * nx;
        float *d_sub = (d_Isum_even && d_Isum_odd) ? ((iframe % 2 == 0) ? d_Isum_even : d_Isum_odd) : nullptr;
        if (model != nullptr) {
            const FramePolynomial coeff = polynomialForFrame(*model, iframe);
            if (use_cubic) {
                interpolateAndAccumulatePolynomialV2CubicKernel<<<gridInterp, blockInterp>>>(
                    d_Isum, d_sub, d_Iframe, nx, ny, coeff);
            } else {
                interpolateAndAccumulatePolynomialV2Kernel<<<gridInterp, blockInterp>>>(
                    d_Isum, d_sub, d_Iframe, nx, ny,
                    coeff.x[0], coeff.x[1], coeff.x[2], coeff.x[3], coeff.x[4], coeff.x[5],
                    coeff.y[0], coeff.y[1], coeff.y[2], coeff.y[3], coeff.y[4], coeff.y[5]);
            }
        } else {
            size_t total_pixels = (size_t)ny * nx;
            int block1D = 256;
            int grid1D = (total_pixels + block1D - 1) / block1D;
            accumulateDirectKernel<<<grid1D, block1D>>>(d_Isum, d_sub, d_Iframe, total_pixels);
        }
        LAUNCH_HANDLE_ERROR(cudaGetLastError());
    }

    HANDLE_ERROR(cudaMemcpy(Isum().data, d_Isum, sz_iframe, cudaMemcpyDeviceToHost));
    if (Isum_even && Isum_odd) {
        HANDLE_ERROR(cudaMemcpy((*Isum_even)().data, d_Isum_even, sz_iframe, cudaMemcpyDeviceToHost));
        HANDLE_ERROR(cudaMemcpy((*Isum_odd)().data, d_Isum_odd, sz_iframe, cudaMemcpyDeviceToHost));
    }
    HANDLE_ERROR(memory_cleanup.releaseAll());
    logfile << " [CUDA v2 Unweighted Reconstruction] done" << std::endl;
    return true;
}

bool cudaRealSpaceInterpolationV2(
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
    const int n_frames = (int)Iframes.size();
    if (n_frames == 0) return true;
    const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
    const size_t sz_iframes = (size_t)n_frames * ny * nx * sizeof(float);

    mc_cuda::ScopedDeviceMemory<1> mem(failure);
    float *d_Iframes = nullptr;
    HANDLE_ERROR(cudaSetDevice(device_id));
    HANDLE_ERROR(cudaMalloc((void**)&d_Iframes, sz_iframes));
    mem.add(d_Iframes);

    for (int i = 0; i < n_frames; ++i) {
        HANDLE_ERROR(cudaMemcpy(d_Iframes + (size_t)i * ny * nx, Iframes[i]().data,
            (size_t)ny * nx * sizeof(float), cudaMemcpyHostToDevice));
    }
    bool res = cudaRealSpaceInterpolationDeviceV2(d_Iframes, Isum, Isum_even, Isum_odd,
        nx, ny, n_frames, model, device_id, logfile, failure, options);
    HANDLE_ERROR(mem.releaseAll());
    return res;
}

#endif // _CUDA_ENABLED
