// Fused CUDA + cuFFT kernels for nextgen_mc:
// 1. Stage 0 batched pairwise bandpass phase correlation
// 2. Stage 1 GPU-resident tile extraction + batched cuFFT + frequency crop
// 3. Stage 2 fused marginal Fourier log-likelihood + exact analytic gradient (fp64 accum)
// 4. Stage 3 single-pass tiled Fourier-exact warp + blur-aware anisotropic BLUE/Wiener

#include <cuda_runtime.h>
#include <cufft.h>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <cstdint>
#include <vector>
#include <unordered_map>
#include <algorithm>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define CUDA_CHECK(call)                                                       \
    do {                                                                       \
        cudaError_t err = (call);                                              \
        if (err != cudaSuccess) {                                              \
            fprintf(stderr, "CUDA error %s at %s:%d\n",                        \
                    cudaGetErrorString(err), __FILE__, __LINE__);              \
            return -1;                                                         \
        }                                                                      \
    } while (0)

#define CUFFT_CHECK(call)                                                      \
    do {                                                                       \
        cufftResult err = (call);                                              \
        if (err != CUFFT_SUCCESS) {                                            \
            fprintf(stderr, "cuFFT error %d at %s:%d\n",                       \
                    (int)err, __FILE__, __LINE__);                             \
            return -2;                                                         \
        }                                                                      \
    } while (0)

// ---------------------------------------------------------------------------
// Warp & block reduction helpers (double precision)
// ---------------------------------------------------------------------------
__device__ __forceinline__ double warp_reduce_sum(double val) {
    for (int offset = 16; offset > 0; offset >>= 1) {
        val += __shfl_down_sync(0xffffffff, val, offset);
    }
    return val;
}

__device__ __forceinline__ double block_reduce_sum(double val, double* shared) {
    int lane = threadIdx.x & 31;
    int wid = threadIdx.x >> 5;
    val = warp_reduce_sum(val);
    if (lane == 0) shared[wid] = val;
    __syncthreads();
    int n_warps = (blockDim.x + 31) >> 5;
    val = (threadIdx.x < n_warps) ? shared[lane] : 0.0;
    if (wid == 0) val = warp_reduce_sum(val);
    return val;
}

// ---------------------------------------------------------------------------
// 0. GPU box-filter downsampling + Stage 1 GPU cross-frame power spectrum
// ---------------------------------------------------------------------------
__global__ void k_downsample_box(
    const float* __restrict__ frames, // (N, H, W)
    float* __restrict__ out,          // (N, ny_d, nx_d)
    int n_frames, int H, int W, int ny_d, int nx_d, int ds
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane_d = (size_t)ny_d * nx_d;
    size_t total = (size_t)n_frames * plane_d;
    if (idx >= total) return;
    int t = (int)(idx / plane_d);
    size_t rem = idx - (size_t)t * plane_d;
    int yd = (int)(rem / nx_d);
    int xd = (int)(rem - (size_t)yd * nx_d);
    int y0 = yd * ds;
    int x0 = xd * ds;
    const float* fr = frames + (size_t)t * H * W;
    float sum = 0.0f;
    for (int dy = 0; dy < ds; ++dy) {
        const float* row = fr + (size_t)(y0 + dy) * W + x0;
        for (int dx = 0; dx < ds; ++dx) {
            sum += row[dx];
        }
    }
    out[idx] = sum / (float)(ds * ds);
}

__global__ void k_stage1_cross_power(
    const cufftComplex* __restrict__ F_tiles, // (W, N, n_k)
    const float* __restrict__ kx_arr,         // (n_k)
    const float* __restrict__ ky_arr,         // (n_k)
    const float* __restrict__ dose_amp,       // (N, n_k)
    const double* __restrict__ g_shifts,      // (N, 2)
    double* __restrict__ S_acc_out,           // (n_k)
    double* __restrict__ P_acc_out,           // (n_k)
    int n_tiles, int n_frames, int n_k
) {
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= n_k) return;
    float kx = kx_arr[k];
    float ky = ky_arr[k];
    const float two_pi = (float)(2.0 * M_PI);

    double A_k = 0.0;
    double A4_k = 0.0;
    for (int t = 0; t < n_frames; ++t) {
        double a = (double)dose_amp[(size_t)t * n_k + k];
        double a2 = a * a;
        A_k += a2;
        A4_k += a2 * a2;
    }
    double denom_s = fmax(1e-12, A_k * A_k - A4_k);

    double s_sum = 0.0;
    double p_sum = 0.0;
    size_t tile_stride = (size_t)n_frames * n_k;
    if (n_frames <= 48) {
        // Precompute a_t(k) * (cos, sin)(2pi * k.u_t) ONCE per (t, k) instead of W times!
        float ca[48];
        float sa[48];
        for (int t = 0; t < n_frames; ++t) {
            float ph = two_pi * (kx * (float)g_shifts[2 * t] + ky * (float)g_shifts[2 * t + 1]);
            float s, c;
            __sincosf(ph, &s, &c);
            float a = dose_amp[(size_t)t * n_k + k];
            ca[t] = a * c;
            sa[t] = a * s;
        }
        for (int w = 0; w < n_tiles; ++w) {
            const cufftComplex* Fw = F_tiles + (size_t)w * tile_stride;
            double zr = 0.0, zi = 0.0, pw = 0.0, praw = 0.0;
            for (int t = 0; t < n_frames; ++t) {
                cufftComplex fv = Fw[(size_t)t * n_k + k];
                double fr = (double)fv.x, fi = (double)fv.y;
                praw += fr * fr + fi * fi;
                double c = (double)ca[t], s = (double)sa[t];
                double gr = fr * c - fi * s;
                double gi = fr * s + fi * c;
                zr += gr;
                zi += gi;
                pw += gr * gr + gi * gi;
            }
            s_sum += (zr * zr + zi * zi - pw) / denom_s;
            p_sum += praw / (double)n_frames;
        }
    } else {
        for (int w = 0; w < n_tiles; ++w) {
            const cufftComplex* Fw = F_tiles + (size_t)w * tile_stride;
            double zr = 0.0, zi = 0.0, pw = 0.0, praw = 0.0;
            for (int t = 0; t < n_frames; ++t) {
                float ph = two_pi * (kx * (float)g_shifts[2 * t] + ky * (float)g_shifts[2 * t + 1]);
                float s, c;
                __sincosf(ph, &s, &c);
                cufftComplex fv = Fw[(size_t)t * n_k + k];
                double fr = (double)fv.x, fi = (double)fv.y;
                praw += fr * fr + fi * fi;
                double a = (double)dose_amp[(size_t)t * n_k + k];
                double gr = a * (fr * (double)c - fi * (double)s);
                double gi = a * (fr * (double)s + fi * (double)c);
                zr += gr;
                zi += gi;
                pw += gr * gr + gi * gi;
            }
            s_sum += (zr * zr + zi * zi - pw) / denom_s;
            p_sum += praw / (double)n_frames;
        }
    }
    S_acc_out[k] = s_sum / (double)n_tiles;
    P_acc_out[k] = p_sum / (double)n_tiles;
}

// ---------------------------------------------------------------------------
// 1. Stage 0: Batched pairwise bandpass phase correlation
// ---------------------------------------------------------------------------
__global__ void k_apply_preshift(
    cufftComplex* __restrict__ F,
    const double* __restrict__ shifts, // (N, 2)
    int n_frames, int ny, int nfx, double ds
) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    int plane = ny * nfx;
    int total = n_frames * plane;
    if (idx >= total) return;
    int t = idx / plane;
    int rem = idx - t * plane;
    int y = rem / nfx;
    int x = rem - y * nfx;

    int sy = (y < (ny + 1) / 2) ? y : (y - ny);  // NumPy fftfreq sign for odd and even ny
    double ky = ((double)sy / (double)ny) / ds;
    double kx = ((double)x / (double)(2 * (nfx - 1))) / ds; // exact for even nx
    double ux = shifts[2 * t];
    double uy = shifts[2 * t + 1];
    double ph = 2.0 * M_PI * (kx * ux + ky * uy);
    double s, c;
    sincos(ph, &s, &c);
    cufftComplex v = F[idx];
    F[idx].x = (float)((double)v.x * c - (double)v.y * s);
    F[idx].y = (float)((double)v.x * s + (double)v.y * c);
}

__global__ void k_pairwise_cross(
    const cufftComplex* __restrict__ F,
    const float* __restrict__ bp,
    const int* __restrict__ pair_i,
    const int* __restrict__ pair_j,
    cufftComplex* __restrict__ cross_out,
    int n_pairs, int plane, float eps_white
) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    int total = n_pairs * plane;
    if (idx >= total) return;
    int p = idx / plane;
    int k = idx - p * plane;
    int fi = pair_i[p];
    int fj = pair_j[p];
    cufftComplex a = F[(size_t)fj * plane + k];
    cufftComplex b = F[(size_t)fi * plane + k];
    // a * conj(b)
    float re = a.x * b.x + a.y * b.y;
    float im = a.y * b.x - a.x * b.y;
    float mag = hypotf(re, im);
    float w = bp[k] / (mag + eps_white);
    cross_out[idx].x = re * w;
    cross_out[idx].y = im * w;
}

__global__ void k_find_peaks_2d(
    const float* __restrict__ cc,
    int n_pairs, int ny, int nx,
    int r_search, // <=0 means unrestricted
    double* __restrict__ out_dx,
    double* __restrict__ out_dy,
    double* __restrict__ out_psr
) {
    int p = blockIdx.x;
    if (p >= n_pairs) return;
    const float* plane = cc + (size_t)p * ny * nx;
    int n_pix = ny * nx;

    float local_max = -1e30f;
    int local_idx = 0;
    double local_sum = 0.0;
    double local_sum2 = 0.0;
    int r2_lim = (r_search > 0) ? (r_search * r_search) : 0;

    if (r_search <= 0 && (n_pix & 3) == 0 && (((uintptr_t)plane) & 15) == 0) {
        const float4* plane4 = reinterpret_cast<const float4*>(plane);
        int n4 = n_pix >> 2;
        for (int i = threadIdx.x; i < n4; i += blockDim.x) {
            float4 v4 = plane4[i];
            int base = i << 2;
            local_sum += (double)v4.x + (double)v4.y + (double)v4.z + (double)v4.w;
            local_sum2 += (double)v4.x * (double)v4.x + (double)v4.y * (double)v4.y
                        + (double)v4.z * (double)v4.z + (double)v4.w * (double)v4.w;
            if (v4.x > local_max) { local_max = v4.x; local_idx = base; }
            if (v4.y > local_max) { local_max = v4.y; local_idx = base + 1; }
            if (v4.z > local_max) { local_max = v4.z; local_idx = base + 2; }
            if (v4.w > local_max) { local_max = v4.w; local_idx = base + 3; }
        }
    } else {
        for (int i = threadIdx.x; i < n_pix; i += blockDim.x) {
            float v = plane[i];
            local_sum += (double)v;
            local_sum2 += (double)v * (double)v;
            bool allowed = true;
            if (r_search > 0) {
                int y = i / nx;
                int x = i - y * nx;
                int dy = (y <= ny / 2) ? y : (ny - y);
                int dx = (x <= nx / 2) ? x : (nx - x);
                allowed = (dy * dy + dx * dx <= r2_lim);
            }
            if (allowed && v > local_max) {
                local_max = v;
                local_idx = i;
            }
        }
    }

    __shared__ float s_max[512];
    __shared__ int s_idx[512];
    __shared__ double s_sum[512];
    __shared__ double s_sum2[512];

    s_max[threadIdx.x] = local_max;
    s_idx[threadIdx.x] = local_idx;
    s_sum[threadIdx.x] = local_sum;
    s_sum2[threadIdx.x] = local_sum2;
    __syncthreads();

    for (int stride = blockDim.x / 2; stride > 0; stride >>= 1) {
        if (threadIdx.x < stride) {
            if (s_max[threadIdx.x + stride] > s_max[threadIdx.x]) {
                s_max[threadIdx.x] = s_max[threadIdx.x + stride];
                s_idx[threadIdx.x] = s_idx[threadIdx.x + stride];
            }
            s_sum[threadIdx.x] += s_sum[threadIdx.x + stride];
            s_sum2[threadIdx.x] += s_sum2[threadIdx.x + stride];
        }
        __syncthreads();
    }

    if (threadIdx.x == 0) {
        int best = s_idx[0];
        int py = best / nx;
        int px = best - py * nx;
        double peak = (double)plane[best];
        int ym = (py - 1 + ny) % ny;
        int yp = (py + 1) % ny;
        int xm = (px - 1 + nx) % nx;
        int xp = (px + 1) % nx;

        double v_ym = (double)plane[ym * nx + px];
        double v_yp = (double)plane[yp * nx + px];
        double v_xm = (double)plane[py * nx + xm];
        double v_xp = (double)plane[py * nx + xp];

        double denom_y = v_ym - 2.0 * peak + v_yp;
        double denom_x = v_xm - 2.0 * peak + v_xp;
        double dy = (denom_y < -1e-12) ? (0.5 * (v_ym - v_yp) / denom_y) : 0.0;
        double dx = (denom_x < -1e-12) ? (0.5 * (v_xm - v_xp) / denom_x) : 0.0;
        dy = fmax(-0.5, fmin(0.5, dy));
        dx = fmax(-0.5, fmin(0.5, dx));

        double sy = (double)((py > ny / 2) ? (py - ny) : py) + dy;
        double sx = (double)((px > nx / 2) ? (px - nx) : px) + dx;

        double mean = s_sum[0] / (double)n_pix;
        double var = fmax(0.0, s_sum2[0] / (double)n_pix - mean * mean);
        double psr = (peak - mean) / (sqrt(var) + 1e-12);

        out_dx[p] = sx;
        out_dy[p] = sy;
        out_psr[p] = fmax(0.0, psr);
    }
}

// ---------------------------------------------------------------------------
// 1b. Stage 1: Regularized static detector fixed-pattern separation on GPU
// ---------------------------------------------------------------------------
__global__ void k_fp_accum_batch(
    const cufftComplex* __restrict__ F_batch, // (B, ny, nfx)
    const double* __restrict__ shifts,        // (B, 2)
    float2* __restrict__ Y_det,               // (ny, nfx)
    float2* __restrict__ Y_aligned,           // (ny, nfx)
    float* __restrict__ P_sum,                // (ny, nfx)
    float2* __restrict__ M_acc,               // (ny, nfx)
    int B, int ny, int nx, int nfx
) {
    size_t k = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane = (size_t)ny * nfx;
    if (k >= plane) return;
    int y = (int)(k / nfx);
    int x = (int)(k - (size_t)y * nfx);
    int sy = (y < (ny + 1) / 2) ? y : (y - ny);  // NumPy fftfreq sign for odd and even ny
    double ky = (double)sy / (double)ny;
    double kx = (double)x / (double)nx;

    double yd_r = 0.0, yd_i = 0.0;
    double ya_r = 0.0, ya_i = 0.0;
    double ps = 0.0;
    double mr = 0.0, mi = 0.0;

    for (int b = 0; b < B; ++b) {
        cufftComplex fv = F_batch[(size_t)b * plane + k];
        double fr = (double)fv.x;
        double fi = (double)fv.y;
        yd_r += fr;
        yd_i += fi;
        ps += fr * fr + fi * fi;

        double ph = 2.0 * M_PI * (kx * shifts[2 * b] + ky * shifts[2 * b + 1]);
        double s, c;
        sincos(ph, &s, &c);
        // aligned += F * exp(+i*ph)
        ya_r += fr * c - fi * s;
        ya_i += fr * s + fi * c;
        // M += exp(-i*ph)
        mr += c;
        mi -= s;
    }

    Y_det[k].x += (float)yd_r;
    Y_det[k].y += (float)yd_i;
    Y_aligned[k].x += (float)ya_r;
    Y_aligned[k].y += (float)ya_i;
    P_sum[k] += (float)ps;
    M_acc[k].x += (float)mr;
    M_acc[k].y += (float)mi;
}

__global__ void k_fp_solve_wiener(
    const float2* __restrict__ Y_det,
    const float2* __restrict__ Y_aligned,
    const float* __restrict__ P_sum,
    const float2* __restrict__ M_acc,
    cufftComplex* __restrict__ B_hat,
    int n_frames, size_t plane, float wiener_thresh
) {
    size_t k = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= plane) return;
    if (k == 0) {
        B_hat[0].x = 0.0f;
        B_hat[0].y = 0.0f;
        return;
    }
    double inv_n = 1.0 / (double)n_frames;
    double yd_r = (double)Y_det[k].x * inv_n;
    double yd_i = (double)Y_det[k].y * inv_n;
    double ya_r = (double)Y_aligned[k].x * inv_n;
    double ya_i = (double)Y_aligned[k].y * inv_n;
    double mr = (double)M_acc[k].x * inv_n;
    double mi = (double)M_acc[k].y * inv_n;

    double m2 = mr * mr + mi * mi;
    double one_m2 = fmax(0.0, 1.0 - m2);
    double s_pow = ((double)Y_aligned[k].x * (double)Y_aligned[k].x +
                    (double)Y_aligned[k].y * (double)Y_aligned[k].y);
    double n_frame = fmax(((double)n_frames * (double)P_sum[k] - s_pow) /
                          fmax(1.0, (double)n_frames * (double)(n_frames - 1)), 1e-12);

    // num = Y_det - M * Y_aligned
    double num_r = yd_r - (mr * ya_r - mi * ya_i);
    double num_i = yd_i - (mr * ya_i + mi * ya_r);
    double denom = one_m2 * one_m2 + 0.05;
    double scale = one_m2 / denom;
    double br = scale * num_r;
    double bi = scale * num_i;

    double noise_B = (n_frame * inv_n) * (one_m2 / (denom * denom) + 1.0);
    double b_pow = br * br + bi * bi;
    double shrink = fmax(0.0, 1.0 - ((double)wiener_thresh * noise_B) / (b_pow + 1e-18));

    B_hat[k].x = (float)(br * shrink);
    B_hat[k].y = (float)(bi * shrink);
}

__global__ void k_sub_mean_batch(
    float* __restrict__ buf, const float* __restrict__ means, int B, size_t frame_pix
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)B * frame_pix;
    if (idx >= total) return;
    int b = (int)(idx / frame_pix);
    buf[idx] -= means[b];
}

__global__ void k_scale_array(float* __restrict__ arr, float scale, size_t n) {
    size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n) arr[i] *= scale;
}

// ---------------------------------------------------------------------------
// 2. Stage 1: Tile extraction + Tukey window + frequency crop
// ---------------------------------------------------------------------------
__global__ void k_tile_mean(
    const float* __restrict__ frames, // (N, H, W)
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    float* __restrict__ means, // (B_tiles * N)
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    int idx = blockIdx.x; // 0 .. batch_tiles * n_frames - 1
    int b = idx / n_frames;
    int t = idx - b * n_frames;
    int w_idx = tile_offset + b;
    int y0 = y0s[w_idx];
    int x0 = x0s[w_idx];
    const float* frame = frames + (size_t)t * H * W;
    int npix = th * tw;

    double acc = 0.0;
    for (int i = threadIdx.x; i < npix; i += blockDim.x) {
        int dy = i / tw;
        int dx = i - dy * tw;
        acc += (double)frame[(size_t)(y0 + dy) * W + (x0 + dx)];
    }
    __shared__ double sh[32];
    acc = block_reduce_sum(acc, sh);
    if (threadIdx.x == 0) {
        means[idx] = (float)(acc / (double)npix);
    }
}

__global__ void k_extract_windowed_tiles(
    const float* __restrict__ frames,
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    const float* __restrict__ win,
    const float* __restrict__ means,
    float* __restrict__ out_tiles, // (batch_tiles * N, th, tw)
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t npix = (size_t)th * tw;
    size_t total = (size_t)batch_tiles * n_frames * npix;
    if (idx >= total) return;
    size_t plane_id = idx / npix;
    size_t rem = idx - plane_id * npix;
    int dy = (int)(rem / tw);
    int dx = (int)(rem - (size_t)dy * tw);
    int b = (int)(plane_id / n_frames);
    int t = (int)(plane_id - (size_t)b * n_frames);
    int w_idx = tile_offset + b;
    int y0 = y0s[w_idx];
    int x0 = x0s[w_idx];
    float v = frames[((size_t)t * H + (y0 + dy)) * W + (x0 + dx)];
    out_tiles[idx] = (v - means[plane_id]) * win[rem];
}

__global__ void k_crop_tile_spectra(
    const cufftComplex* __restrict__ F_full, // (batch_tiles * N, th, tw/2+1)
    const int* __restrict__ ky_idx,
    const int* __restrict__ kx_idx,
    cufftComplex* __restrict__ F_crop, // (batch_tiles * N, nky, nkx)
    int n_planes, int th, int nfx_full, int nky, int nkx
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t n_crop = (size_t)nky * nkx;
    size_t total = (size_t)n_planes * n_crop;
    if (idx >= total) return;
    size_t p = idx / n_crop;
    size_t rem = idx - p * n_crop;
    int cy = (int)(rem / nkx);
    int cx = (int)(rem - (size_t)cy * nkx);
    int sy = ky_idx[cy];
    int sx = kx_idx[cx];
    F_crop[idx] = F_full[(p * th + sy) * nfx_full + sx];
}

// ---------------------------------------------------------------------------
// 3. Stage 2: Exact marginal Fourier log-likelihood + analytic gradient
// ---------------------------------------------------------------------------
struct Stage2GPUContext {
    int n_tiles;
    int n_frames;
    int nky;
    int nkx;
    int n_k;
    cufftComplex* d_F;    // (W, N, n_k)
    float* d_kx;          // (n_k)
    float* d_ky;          // (n_k)
    float* d_dose_amp;    // (N, n_k)
    float* d_W_eff;       // (n_k)
    float2* d_Z;          // (W, n_k)
    double* d_u_wt;       // (W, N, 2)
    double* d_rho_wt;     // (W, N)
    double* d_obj_tile;   // (W,)
    double* d_grad_u;     // (W, N, 2)
    double* d_scores_wt;  // (W, N)
};

// Kernel 1 (2D grid: x=k_blocks, y=tile w): 10x faster on A100 via full SM saturation
__global__ void k_stage2_build_Z(
    const cufftComplex* __restrict__ F,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const float* __restrict__ dose_amp,
    const float* __restrict__ W_eff,
    const double* __restrict__ u_wt,
    const double* __restrict__ rho_wt,
    float2* __restrict__ Z_out,
    double* __restrict__ obj_tile,
    int n_tiles, int n_frames, int n_k
) {
    int w = blockIdx.y;
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (w >= n_tiles) return;
    double local_obj = 0.0;
    if (k < n_k) {
        const size_t tile_stride = (size_t)n_frames * n_k;
        const cufftComplex* Fw = F + (size_t)w * tile_stride;
        float2* Zw = Z_out + (size_t)w * n_k;
        const double* uw = u_wt + (size_t)w * n_frames * 2;
        const double* rw = rho_wt + (size_t)w * n_frames;

        float kx = kx_arr[k];
        float ky = ky_arr[k];
        double z_re = 0.0;
        double z_im = 0.0;
        double g2_sum = 0.0;
        for (int t = 0; t < n_frames; ++t) {
            float ux = (float)uw[2 * t];
            float uy = (float)uw[2 * t + 1];
            float ph = (float)(2.0 * M_PI) * (kx * ux + ky * uy);
            float s, c;
            __sincosf(ph, &s, &c);
            double scale = rw[t] * (double)dose_amp[(size_t)t * n_k + k];
            cufftComplex fv = Fw[(size_t)t * n_k + k];
            double gr = scale * ((double)fv.x * (double)c - (double)fv.y * (double)s);
            double gi = scale * ((double)fv.x * (double)s + (double)fv.y * (double)c);
            z_re += gr;
            z_im += gi;
            g2_sum += gr * gr + gi * gi;
        }
        Zw[k] = make_float2((float)z_re, (float)z_im);
        local_obj = (double)W_eff[k] * (z_re * z_re + z_im * z_im - g2_sum);
    }

    __shared__ double sh[32];
    double sum_obj = block_reduce_sum(local_obj, sh);
    if (threadIdx.x == 0 && sum_obj != 0.0) {
        atomicAdd(&obj_tile[w], sum_obj);
    }
}

// Kernel 2: One threadblock per (w, t) pair -> coalesced reduction over k
__global__ void k_stage2_grad_scores(
    const cufftComplex* __restrict__ F,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const float* __restrict__ dose_amp,
    const float* __restrict__ W_eff,
    const double* __restrict__ u_wt,
    const double* __restrict__ rho_wt,
    const float2* __restrict__ Z_in,
    double* __restrict__ grad_u,
    double* __restrict__ scores_wt,
    int n_tiles, int n_frames, int n_k
) {
    int wt = blockIdx.x;
    int w = wt / n_frames;
    int t = wt - w * n_frames;
    if (w >= n_tiles) return;

    double ux = u_wt[(size_t)wt * 2];
    double uy = u_wt[(size_t)wt * 2 + 1];
    double r = rho_wt[wt];

    const cufftComplex* Fwt = F + ((size_t)w * n_frames + t) * n_k;
    const float* a_t = dose_amp + (size_t)t * n_k;
    const float2* Zw = Z_in + (size_t)w * n_k;

    double gx = 0.0;
    double gy = 0.0;
    double sc = 0.0;
    const double neg_4pi = -4.0 * M_PI;

    float ux_f = (float)ux;
    float uy_f = (float)uy;
    for (int k = threadIdx.x; k < n_k; k += blockDim.x) {
        float kx = kx_arr[k];
        float ky = ky_arr[k];
        float ph = (float)(2.0 * M_PI) * (kx * ux_f + ky * uy_f);
        float s, c;
        __sincosf(ph, &s, &c);
        double scale = r * (double)a_t[k];
        cufftComplex fv = Fwt[k];
        double gr = scale * ((double)fv.x * (double)c - (double)fv.y * (double)s);
        double gi = scale * ((double)fv.x * (double)s + (double)fv.y * (double)c);
        float2 zv = Zw[k];
        double zr = (double)zv.x;
        double zi = (double)zv.y;

        // G * conj(Z) = (gr*zr + gi*zi) + i*(gi*zr - gr*zi)
        double prod_re = gr * zr + gi * zi;
        double prod_im = gi * zr - gr * zi;
        double w_val = (double)W_eff[k];
        double w_im = neg_4pi * w_val * prod_im;
        gx += w_im * (double)kx;
        gy += w_im * (double)ky;
        sc += w_val * (prod_re - (gr * gr + gi * gi));
    }

    __shared__ double sh[32];
    double sum_gx = block_reduce_sum(gx, sh);
    __syncthreads();
    double sum_gy = block_reduce_sum(gy, sh);
    __syncthreads();
    double sum_sc = block_reduce_sum(sc, sh);

    if (threadIdx.x == 0) {
        grad_u[(size_t)wt * 2] = sum_gx;
        grad_u[(size_t)wt * 2 + 1] = sum_gy;
        scores_wt[wt] = sum_sc;
    }
}

// ---------------------------------------------------------------------------
// 4. Stage 3: Single-pass tiled Fourier-exact warp + blur-aware BLUE/Wiener
// ---------------------------------------------------------------------------
__global__ void k_stage3_extract_tiles(
    const float* __restrict__ frames, // (N, H, W)
    const int* __restrict__ c0y_arr,
    const int* __restrict__ c0x_arr,
    const int* __restrict__ u_int,    // (B, N, 2)
    float* __restrict__ out_stack,    // (B * N, fft_size, fft_size)
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int fft_size, int pad
) {
    int dx = blockIdx.x * blockDim.x + threadIdx.x;
    int dy = blockIdx.y * blockDim.y + threadIdx.y;
    int plane_id = blockIdx.z;
    if (dx >= fft_size || dy >= fft_size || plane_id >= batch_tiles * n_frames) return;
    int b = plane_id / n_frames;
    int t = plane_id - b * n_frames;
    int w_idx = tile_offset + b;

    int ux_i = u_int[(size_t)plane_id * 2];
    int uy_i = u_int[(size_t)plane_id * 2 + 1];

    int sy = c0y_arr[w_idx] - pad + uy_i + dy;
    int sx = c0x_arr[w_idx] - pad + ux_i + dx;
    sy = max(0, min(H - 1, sy));
    sx = max(0, min(W - 1, sx));

    size_t out_idx = ((size_t)plane_id * fft_size + dy) * fft_size + dx;
    out_stack[out_idx] = frames[((size_t)t * H + sy) * W + sx];
}

__global__ void k_stage3_extract_tiles_vec4(
    const float* __restrict__ frames, // (N, H, W)
    const int* __restrict__ c0y_arr,
    const int* __restrict__ c0x_arr,
    const int* __restrict__ u_int,    // (B, N, 2)
    float* __restrict__ out_stack,    // (B * N, fft_size, fft_size), fft_size % 4 == 0
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int fft_size, int pad
) {
    int dx4 = (blockIdx.x * blockDim.x + threadIdx.x) * 4;
    int dy = blockIdx.y * blockDim.y + threadIdx.y;
    int plane_id = blockIdx.z;
    if (dx4 >= fft_size || dy >= fft_size || plane_id >= batch_tiles * n_frames) return;
    int b = plane_id / n_frames;
    int t = plane_id - b * n_frames;
    int w_idx = tile_offset + b;

    int ux_i = u_int[(size_t)plane_id * 2];
    int uy_i = u_int[(size_t)plane_id * 2 + 1];

    int sy = c0y_arr[w_idx] - pad + uy_i + dy;
    sy = max(0, min(H - 1, sy));
    int sx0 = c0x_arr[w_idx] - pad + ux_i + dx4;

    const float* row = frames + ((size_t)t * H + sy) * W;
    float4 v;
    if (sx0 >= 0 && sx0 + 3 < W) {
        if ((((uintptr_t)(row + sx0)) & 15) == 0) {
            v = *reinterpret_cast<const float4*>(row + sx0);
        } else {
            v.x = __ldg(row + sx0);
            v.y = __ldg(row + sx0 + 1);
            v.z = __ldg(row + sx0 + 2);
            v.w = __ldg(row + sx0 + 3);
        }
    } else {
        v.x = __ldg(row + max(0, min(W - 1, sx0)));
        v.y = __ldg(row + max(0, min(W - 1, sx0 + 1)));
        v.z = __ldg(row + max(0, min(W - 1, sx0 + 2)));
        v.w = __ldg(row + max(0, min(W - 1, sx0 + 3)));
    }
    size_t out_idx = ((size_t)plane_id * fft_size + dy) * fft_size + dx4;
    *reinterpret_cast<float4*>(out_stack + out_idx) = v;
}

__global__ void k_stage3_combine_fourier(
    const cufftComplex* __restrict__ F_stack, // (B, N, fft_size, nfx)
    const float* __restrict__ H_dose,         // (N, fft_size, nfx)
    const float* __restrict__ u_frac,         // (B, N, 2)
    const float* __restrict__ vel,            // (B, N, 2)
    const float* __restrict__ cov3,           // (B, N, 3) = (c00, c01, c11)
    cufftComplex* __restrict__ F_out_nodw,    // (B, fft_size, nfx)
    cufftComplex* __restrict__ F_out_dw,      // (B, fft_size, nfx)
    int batch_tiles, int n_frames, int fft_size, int nfx,
    int use_vel, int use_unc
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane = (size_t)fft_size * nfx;
    size_t total = (size_t)batch_tiles * plane;
    if (idx >= total) return;
    int b = (int)(idx / plane);
    size_t k = idx - (size_t)b * plane;
    int ky_i = (int)(k / nfx);
    int kx_i = (int)(k - (size_t)ky_i * nfx);

    int sy = (ky_i < fft_size / 2) ? ky_i : (ky_i - fft_size);
    float ky = (float)sy / (float)fft_size;
    float kx = (float)kx_i / (float)fft_size;

    float nodw_re = 0.0f, nodw_im = 0.0f;
    float dw_re = 0.0f, dw_im = 0.0f;
    float H2_sum = 0.0f;

    const float two_pi = 2.0f * (float)M_PI;
    const float neg_2pi2 = -2.0f * (float)(M_PI * M_PI);

    for (int t = 0; t < n_frames; ++t) {
        size_t bt = (size_t)b * n_frames + t;
        float ux = u_frac[2 * bt];
        float uy = u_frac[2 * bt + 1];
        // Exact Hermitian-symmetric Fourier shift (real cos at Nyquist kx=0.5 or ky=-0.5)
        float sx_p, cx_p, sy_p, cy_p;
        if (kx_i == nfx - 1) {
            cx_p = cosf((float)M_PI * ux);
            sx_p = 0.0f;
        } else {
            sincosf(two_pi * kx * ux, &sx_p, &cx_p);
        }
        if (ky_i == fft_size / 2) {
            cy_p = cosf((float)M_PI * uy);
            sy_p = 0.0f;
        } else {
            sincosf(two_pi * ky * uy, &sy_p, &cy_p);
        }
        float c = cx_p * cy_p - sx_p * sy_p;
        float s = sx_p * cy_p + cx_p * sy_p;
        cufftComplex fv = F_stack[bt * plane + k];
        float sr = fv.x * c - fv.y * s;
        float si = fv.x * s + fv.y * c;

        nodw_re += sr;
        nodw_im += si;

        float H = H_dose[(size_t)t * plane + k];
        if (use_vel) {
            float kv = kx * vel[2 * bt] + ky * vel[2 * bt + 1];
            float pkv = (float)M_PI * kv;
            float sinc_v = (fabsf(pkv) < 1e-6f) ? 1.0f : (sinf(pkv) / pkv);
            H *= sinc_v;
        }
        if (use_unc) {
            float c00 = cov3[3 * bt];
            float c01 = cov3[3 * bt + 1];
            float c11 = cov3[3 * bt + 2];
            float quad = kx * kx * c00 + 2.0f * kx * ky * c01 + ky * ky * c11;
            if (quad > 0.0f) {
                H *= expf(neg_2pi2 * quad);
            }
        }
        dw_re += H * sr;
        dw_im += H * si;
        H2_sum += H * H;
    }

    float norm = sqrtf((float)n_frames) / sqrtf(H2_sum + 1e-12f);
    F_out_nodw[idx].x = nodw_re;
    F_out_nodw[idx].y = nodw_im;
    F_out_dw[idx].x = dw_re * norm;
    F_out_dw[idx].y = dw_im * norm;
}

__global__ void k_stage3_overlap_add(
    const float* __restrict__ tiles_nodw, // (B, fft_size, fft_size) unnormalized C2R
    const float* __restrict__ tiles_dw,   // (B, fft_size, fft_size)
    const int* __restrict__ c0y_arr,
    const int* __restrict__ c0x_arr,
    const float* __restrict__ syn_win,    // (hann_w, hann_w)
    float* __restrict__ out_nodw,
    float* __restrict__ out_dw,
    float* __restrict__ w_sum,
    int tile_offset, int batch_tiles, int H, int W, int fft_size, int pad, int hann_w
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t core_pix = (size_t)hann_w * hann_w;
    size_t total = (size_t)batch_tiles * core_pix;
    if (idx >= total) return;
    int b = (int)(idx / core_pix);
    size_t rem = idx - (size_t)b * core_pix;
    int ly = (int)(rem / hann_w);
    int lx = (int)(rem - (size_t)ly * hann_w);

    int w_idx = tile_offset + b;
    int gy = c0y_arr[w_idx] + ly;
    int gx = c0x_arr[w_idx] + lx;
    if (gy < 0 || gy >= H || gx < 0 || gx >= W) return;

    float inv_n = 1.0f / (float)(fft_size * fft_size);
    size_t src_idx = ((size_t)b * fft_size + (ly + pad)) * fft_size + (lx + pad);
    float wv = syn_win[rem];
    size_t dst_idx = (size_t)gy * W + gx;

    if (out_nodw != nullptr) {
        atomicAdd(&out_nodw[dst_idx], wv * tiles_nodw[src_idx] * inv_n);
    }
    if (out_dw != nullptr) {
        atomicAdd(&out_dw[dst_idx], wv * tiles_dw[src_idx] * inv_n);
    }
    if (w_sum != nullptr) {
        atomicAdd(&w_sum[dst_idx], wv);
    }
}

__global__ void k_divide_by_weight(
    float* __restrict__ out_nodw,
    float* __restrict__ out_dw,
    const float* __restrict__ w_sum,
    size_t n_pix
) {
    size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n_pix) return;
    float w = fmaxf(w_sum[i], 1e-12f);
    if (out_nodw != nullptr) out_nodw[i] /= w;
    if (out_dw != nullptr) out_dw[i] /= w;
}

// ---------------------------------------------------------------------------
// C ABI exports for ctypes
// ---------------------------------------------------------------------------
extern "C" {

int ngmc_set_device(int device_id) {
    CUDA_CHECK(cudaSetDevice(device_id));
    return 0;
}

int ngmc_stage0_pairwise_cuda(
    const float* h_win_frames, // (N, ny, nx) already mean-sub & Tukey-windowed
    const float* h_bp,         // (ny, nfx)
    const double* h_init_shifts, // NULL or (N, 2)
    const int* h_pair_i,
    const int* h_pair_j,
    int n_frames, int ny, int nx, int n_pairs,
    double ds, float eps_white, int r_search,
    double* h_out_dx, double* h_out_dy, double* h_out_psr
) {
    int nfx = nx / 2 + 1;
    size_t frame_pix = (size_t)ny * nx;
    size_t spec_pix = (size_t)ny * nfx;

    float* d_frames = nullptr;
    cufftComplex* d_F = nullptr;
    float* d_bp = nullptr;
    int* d_pi = nullptr;
    int* d_pj = nullptr;

    CUDA_CHECK(cudaMalloc(&d_frames, (size_t)n_frames * frame_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_F, (size_t)n_frames * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_bp, spec_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_pi, (size_t)n_pairs * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_pj, (size_t)n_pairs * sizeof(int)));

    CUDA_CHECK(cudaMemcpy(d_frames, h_win_frames, (size_t)n_frames * frame_pix * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_bp, h_bp, spec_pix * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_pi, h_pair_i, (size_t)n_pairs * sizeof(int), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_pj, h_pair_j, (size_t)n_pairs * sizeof(int), cudaMemcpyHostToDevice));

    cufftHandle plan_r2c;
    int dims[2] = {ny, nx};
    CUFFT_CHECK(cufftPlanMany(&plan_r2c, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_R2C, n_frames));
    CUFFT_CHECK(cufftExecR2C(plan_r2c, d_frames, d_F));
    cufftDestroy(plan_r2c);
    cudaFree(d_frames);

    if (h_init_shifts != nullptr) {
        double* d_shifts = nullptr;
        CUDA_CHECK(cudaMalloc(&d_shifts, (size_t)n_frames * 2 * sizeof(double)));
        CUDA_CHECK(cudaMemcpy(d_shifts, h_init_shifts, (size_t)n_frames * 2 * sizeof(double), cudaMemcpyHostToDevice));
        int total = (int)((size_t)n_frames * spec_pix);
        k_apply_preshift<<<(total + 255) / 256, 256>>>(d_F, d_shifts, n_frames, ny, nfx, ds);
        CUDA_CHECK(cudaGetLastError());
        cudaFree(d_shifts);
    }

    // Process pairs in batches so VRAM stays bounded even at 2048x2048
    int batch_cap = (frame_pix >= 2000000) ? 16 : 64;
    int max_b = std::min(n_pairs, batch_cap);
    cufftComplex* d_cross = nullptr;
    float* d_cc = nullptr;
    double *d_dx = nullptr, *d_dy = nullptr, *d_psr = nullptr;
    CUDA_CHECK(cudaMalloc(&d_cross, (size_t)max_b * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_cc, (size_t)max_b * frame_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_dx, (size_t)n_pairs * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&d_dy, (size_t)n_pairs * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&d_psr, (size_t)n_pairs * sizeof(double)));

    cufftHandle plan_c2r = 0;
    int cur_b_c2r = -1;
    for (int off = 0; off < n_pairs; off += max_b) {
        int b = std::min(max_b, n_pairs - off);
        size_t tot_spec = (size_t)b * spec_pix;
        k_pairwise_cross<<<(int)((tot_spec + 255) / 256), 256>>>(
            d_F, d_bp, d_pi + off, d_pj + off, d_cross, b, (int)spec_pix, eps_white
        );
        CUDA_CHECK(cudaGetLastError());

        if (b != cur_b_c2r) {
            if (cur_b_c2r > 0) cufftDestroy(plan_c2r);
            CUFFT_CHECK(cufftPlanMany(&plan_c2r, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_C2R, b));
            cur_b_c2r = b;
        }
        CUFFT_CHECK(cufftExecC2R(plan_c2r, d_cross, d_cc));

        k_find_peaks_2d<<<b, 256>>>(
            d_cc, b, ny, nx, r_search, d_dx + off, d_dy + off, d_psr + off
        );
        CUDA_CHECK(cudaGetLastError());
    }
    if (cur_b_c2r > 0) cufftDestroy(plan_c2r);

    CUDA_CHECK(cudaMemcpy(h_out_dx, d_dx, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_out_dy, d_dy, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_out_psr, d_psr, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost));

    cudaFree(d_F); cudaFree(d_bp); cudaFree(d_pi); cudaFree(d_pj);
    cudaFree(d_cross); cudaFree(d_cc); cudaFree(d_dx); cudaFree(d_dy); cudaFree(d_psr);
    return 0;
}

int ngmc_fixed_pattern_cuda(
    const float* h_frames,      // (N, ny, nx)
    const double* h_shifts,     // (N, 2)
    const float* h_frame_means, // (N,)
    int n_frames, int ny, int nx,
    float wiener_thresh,
    float* h_b_map              // (ny, nx)
) {
    int nfx = nx / 2 + 1;
    size_t frame_pix = (size_t)ny * nx;
    size_t spec_pix = (size_t)ny * nfx;
    int batch_cap = std::min(n_frames, 8);

    float* d_buf = nullptr;
    cufftComplex* d_F = nullptr;
    float2 *d_yd = nullptr, *d_ya = nullptr, *d_M = nullptr;
    float* d_P = nullptr;
    double* d_sh = nullptr;
    float* d_means = nullptr;

    CUDA_CHECK(cudaMalloc(&d_buf, (size_t)batch_cap * frame_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_F, (size_t)batch_cap * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_yd, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMalloc(&d_ya, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMalloc(&d_M, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMalloc(&d_P, spec_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_sh, (size_t)batch_cap * 2 * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&d_means, (size_t)batch_cap * sizeof(float)));

    CUDA_CHECK(cudaMemset(d_yd, 0, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMemset(d_ya, 0, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMemset(d_M, 0, spec_pix * sizeof(float2)));
    CUDA_CHECK(cudaMemset(d_P, 0, spec_pix * sizeof(float)));

    int dims[2] = {ny, nx};
    cufftHandle plan_r2c = 0;
    int cur_b = -1;

    for (int off = 0; off < n_frames; off += batch_cap) {
        int b = std::min(batch_cap, n_frames - off);
        if (b != cur_b) {
            if (cur_b > 0) cufftDestroy(plan_r2c);
            CUFFT_CHECK(cufftPlanMany(&plan_r2c, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_R2C, b));
            cur_b = b;
        }
        CUDA_CHECK(cudaMemcpy(d_buf, h_frames + (size_t)off * frame_pix, (size_t)b * frame_pix * sizeof(float), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_means, h_frame_means + off, (size_t)b * sizeof(float), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_sh, h_shifts + off * 2, (size_t)b * 2 * sizeof(double), cudaMemcpyHostToDevice));

        size_t tot = (size_t)b * frame_pix;
        k_sub_mean_batch<<<(int)((tot + 255) / 256), 256>>>(d_buf, d_means, b, frame_pix);
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_r2c, d_buf, d_F));

        k_fp_accum_batch<<<(int)((spec_pix + 255) / 256), 256>>>(
            d_F, d_sh, d_yd, d_ya, d_P, d_M, b, ny, nx, nfx
        );
        CUDA_CHECK(cudaGetLastError());
    }
    if (cur_b > 0) cufftDestroy(plan_r2c);

    // Solve Wiener fixed pattern into d_F (slot 0) and C2R into d_buf (slot 0)
    k_fp_solve_wiener<<<(int)((spec_pix + 255) / 256), 256>>>(
        d_yd, d_ya, d_P, d_M, d_F, n_frames, spec_pix, wiener_thresh
    );
    CUDA_CHECK(cudaGetLastError());

    cufftHandle plan_c2r;
    CUFFT_CHECK(cufftPlan2d(&plan_c2r, ny, nx, CUFFT_C2R));
    CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F, d_buf));
    cufftDestroy(plan_c2r);

    k_scale_array<<<(int)((frame_pix + 255) / 256), 256>>>(d_buf, 1.0f / (float)frame_pix, frame_pix);
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaMemcpy(h_b_map, d_buf, frame_pix * sizeof(float), cudaMemcpyDeviceToHost));

    cudaFree(d_buf); cudaFree(d_F); cudaFree(d_yd); cudaFree(d_ya);
    cudaFree(d_M); cudaFree(d_P); cudaFree(d_sh); cudaFree(d_means);
    return 0;
}

int ngmc_extract_tile_spectra_cuda(
    const float* h_frames,
    int n_frames, int H, int W,
    const int* h_y0s, const int* h_x0s, int n_tiles,
    int th, int tw,
    const float* h_win,
    const int* h_ky_idx, int nky,
    const int* h_kx_idx, int nkx,
    float* h_out_F_complex64 // (n_tiles, n_frames, nky, nkx, 2)
) {
    float* d_frames = nullptr;
    int *d_y0 = nullptr, *d_x0 = nullptr, *d_ky = nullptr, *d_kx = nullptr;
    float* d_win = nullptr;

    size_t frame_bytes = (size_t)n_frames * H * W * sizeof(float);
    CUDA_CHECK(cudaMalloc(&d_frames, frame_bytes));
    CUDA_CHECK(cudaMemcpy(d_frames, h_frames, frame_bytes, cudaMemcpyHostToDevice));

    CUDA_CHECK(cudaMalloc(&d_y0, (size_t)n_tiles * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_x0, (size_t)n_tiles * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_win, (size_t)th * tw * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_ky, (size_t)nky * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_kx, (size_t)nkx * sizeof(int)));
    CUDA_CHECK(cudaMemcpy(d_y0, h_y0s, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_x0, h_x0s, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_win, h_win, (size_t)th * tw * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_ky, h_ky_idx, (size_t)nky * sizeof(int), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_kx, h_kx_idx, (size_t)nkx * sizeof(int), cudaMemcpyHostToDevice));

    int nfx_full = tw / 2 + 1;
    int batch_cap = std::max(1, std::min(n_tiles, (int)(1536000000ULL / ((size_t)n_frames * th * tw * sizeof(float) + 1))));
    batch_cap = std::min(batch_cap, 48);

    float* d_means = nullptr;
    float* d_tiles = nullptr;
    cufftComplex* d_F_full = nullptr;
    cufftComplex* d_F_crop = nullptr;

    CUDA_CHECK(cudaMalloc(&d_means, (size_t)batch_cap * n_frames * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_tiles, (size_t)batch_cap * n_frames * th * tw * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_F_full, (size_t)batch_cap * n_frames * th * nfx_full * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_F_crop, (size_t)batch_cap * n_frames * nky * nkx * sizeof(cufftComplex)));

    int dims[2] = {th, tw};
    cufftHandle plan_full = 0;
    int cur_plan_planes = -1;

    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);
        int n_planes = b * n_frames;
        if (n_planes != cur_plan_planes) {
            if (cur_plan_planes > 0) cufftDestroy(plan_full);
            CUFFT_CHECK(cufftPlanMany(&plan_full, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_R2C, n_planes));
            cur_plan_planes = n_planes;
        }

        k_tile_mean<<<n_planes, 256>>>(d_frames, d_y0, d_x0, d_means, off, b, n_frames, H, W, th, tw);
        CUDA_CHECK(cudaGetLastError());

        size_t tot_pix = (size_t)n_planes * th * tw;
        k_extract_windowed_tiles<<<(int)((tot_pix + 255) / 256), 256>>>(
            d_frames, d_y0, d_x0, d_win, d_means, d_tiles, off, b, n_frames, H, W, th, tw
        );
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_full, d_tiles, d_F_full));

        size_t tot_crop = (size_t)n_planes * nky * nkx;
        k_crop_tile_spectra<<<(int)((tot_crop + 255) / 256), 256>>>(
            d_F_full, d_ky, d_kx, d_F_crop, n_planes, th, nfx_full, nky, nkx
        );
        CUDA_CHECK(cudaGetLastError());

        size_t out_offset = (size_t)off * n_frames * nky * nkx * 2;
        CUDA_CHECK(cudaMemcpy(
            h_out_F_complex64 + out_offset,
            d_F_crop,
            tot_crop * sizeof(cufftComplex),
            cudaMemcpyDeviceToHost
        ));
    }

    if (cur_plan_planes > 0) cufftDestroy(plan_full);
    cudaFree(d_frames); cudaFree(d_y0); cudaFree(d_x0); cudaFree(d_win);
    cudaFree(d_ky); cudaFree(d_kx); cudaFree(d_means); cudaFree(d_tiles);
    cudaFree(d_F_full); cudaFree(d_F_crop);
    return 0;
}

void ngmc_stage2_destroy(void* vctx);

void* ngmc_stage2_create(
    const float* h_F_complex64, // (W, N, nky, nkx, 2)
    const float* h_kx_flat,     // (n_k,)
    const float* h_ky_flat,     // (n_k,)
    const float* h_dose_amp,    // (N, n_k)
    const float* h_W_eff,       // (n_k,)
    int n_tiles, int n_frames, int nky, int nkx
) {
    Stage2GPUContext* ctx = new Stage2GPUContext();
    memset(ctx, 0, sizeof(Stage2GPUContext));
    ctx->n_tiles = n_tiles;
    ctx->n_frames = n_frames;
    ctx->nky = nky;
    ctx->nkx = nkx;
    ctx->n_k = nky * nkx;
    int n_k = ctx->n_k;

    auto fail = [&]() -> void* {
        ngmc_stage2_destroy(ctx);
        return nullptr;
    };

    size_t F_bytes = (size_t)n_tiles * n_frames * n_k * sizeof(cufftComplex);
    if (cudaMalloc(&ctx->d_F, F_bytes) != cudaSuccess) return fail();
    if (cudaMemcpy(ctx->d_F, h_F_complex64, F_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return fail();

    if (cudaMalloc(&ctx->d_kx, (size_t)n_k * sizeof(float)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_ky, (size_t)n_k * sizeof(float)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_dose_amp, (size_t)n_frames * n_k * sizeof(float)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_W_eff, (size_t)n_k * sizeof(float)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_Z, (size_t)n_tiles * n_k * sizeof(float2)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_u_wt, (size_t)n_tiles * n_frames * 2 * sizeof(double)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_rho_wt, (size_t)n_tiles * n_frames * sizeof(double)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_obj_tile, (size_t)n_tiles * sizeof(double)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_grad_u, (size_t)n_tiles * n_frames * 2 * sizeof(double)) != cudaSuccess) return fail();
    if (cudaMalloc(&ctx->d_scores_wt, (size_t)n_tiles * n_frames * sizeof(double)) != cudaSuccess) return fail();

    if (cudaMemcpy(ctx->d_kx, h_kx_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice) != cudaSuccess) return fail();
    if (cudaMemcpy(ctx->d_ky, h_ky_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice) != cudaSuccess) return fail();
    if (cudaMemcpy(ctx->d_dose_amp, h_dose_amp, (size_t)n_frames * n_k * sizeof(float), cudaMemcpyHostToDevice) != cudaSuccess) return fail();
    if (cudaMemcpy(ctx->d_W_eff, h_W_eff, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice) != cudaSuccess) return fail();
    return (void*)ctx;
}

int ngmc_stage2_eval(
    void* vctx,
    const double* h_u_wt,
    const double* h_rho_wt,
    double* h_obj_out,
    double* h_grad_u_out,
    double* h_scores_out
) {
    Stage2GPUContext* ctx = (Stage2GPUContext*)vctx;
    if (!ctx) return -1;
    int W = ctx->n_tiles;
    int N = ctx->n_frames;
    int n_k = ctx->n_k;

    CUDA_CHECK(cudaMemcpy(ctx->d_u_wt, h_u_wt, (size_t)W * N * 2 * sizeof(double), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(ctx->d_rho_wt, h_rho_wt, (size_t)W * N * sizeof(double), cudaMemcpyHostToDevice));

    CUDA_CHECK(cudaMemset(ctx->d_obj_tile, 0, (size_t)W * sizeof(double)));
    dim3 grid_z((n_k + 255) / 256, W);
    k_stage2_build_Z<<<grid_z, 256>>>(
        ctx->d_F, ctx->d_kx, ctx->d_ky, ctx->d_dose_amp, ctx->d_W_eff,
        ctx->d_u_wt, ctx->d_rho_wt, ctx->d_Z, ctx->d_obj_tile, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    k_stage2_grad_scores<<<W * N, 256>>>(
        ctx->d_F, ctx->d_kx, ctx->d_ky, ctx->d_dose_amp, ctx->d_W_eff,
        ctx->d_u_wt, ctx->d_rho_wt, ctx->d_Z, ctx->d_grad_u, ctx->d_scores_wt,
        W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    std::vector<double> h_obj_tile(W);
    CUDA_CHECK(cudaMemcpy(h_obj_tile.data(), ctx->d_obj_tile, (size_t)W * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_grad_u_out, ctx->d_grad_u, (size_t)W * N * 2 * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_scores_out, ctx->d_scores_wt, (size_t)W * N * sizeof(double), cudaMemcpyDeviceToHost));

    double obj = 0.0;
    for (int w = 0; w < W; ++w) obj += h_obj_tile[w];
    *h_obj_out = obj;
    return 0;
}

void ngmc_stage2_destroy(void* vctx) {
    Stage2GPUContext* ctx = (Stage2GPUContext*)vctx;
    if (!ctx) return;
    cudaFree(ctx->d_F); cudaFree(ctx->d_kx); cudaFree(ctx->d_ky);
    cudaFree(ctx->d_dose_amp); cudaFree(ctx->d_W_eff); cudaFree(ctx->d_Z);
    cudaFree(ctx->d_u_wt); cudaFree(ctx->d_rho_wt); cudaFree(ctx->d_obj_tile);
    cudaFree(ctx->d_grad_u); cudaFree(ctx->d_scores_wt);
    delete ctx;
}

int ngmc_stage3_reconstruct_cuda(
    const float* h_frames,   // (N, H, W)
    int n_frames, int H, int W,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win,  // (hann_w, hann_w)
    const float* h_H_dose,   // (N, fft_size, nfx)
    const int* h_u_int,      // (n_tiles, N, 2)
    const float* h_u_frac,   // (n_tiles, N, 2)
    const float* h_vel,      // (n_tiles, N, 2)
    const float* h_cov3,     // (n_tiles, N, 3)
    int fft_size, int pad, int use_vel, int use_unc,
    float* h_out_nodw,
    float* h_out_dw
) {
    int hann_w = fft_size - 2 * pad;
    int nfx = fft_size / 2 + 1;
    size_t img_pix = (size_t)H * W;
    size_t spec_pix = (size_t)fft_size * nfx;

    float *d_frames = nullptr, *d_syn = nullptr, *d_H_dose = nullptr;
    float *d_out_nodw = nullptr, *d_out_dw = nullptr, *d_wsum = nullptr;
    int *d_c0y = nullptr, *d_c0x = nullptr;

    CUDA_CHECK(cudaMalloc(&d_frames, (size_t)n_frames * img_pix * sizeof(float)));
    CUDA_CHECK(cudaMemcpy(d_frames, h_frames, (size_t)n_frames * img_pix * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMalloc(&d_c0y, (size_t)n_tiles * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_c0x, (size_t)n_tiles * sizeof(int)));
    CUDA_CHECK(cudaMemcpy(d_c0y, h_c0y, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_c0x, h_c0x, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice));

    CUDA_CHECK(cudaMalloc(&d_syn, (size_t)hann_w * hann_w * sizeof(float)));
    CUDA_CHECK(cudaMemcpy(d_syn, h_syn_win, (size_t)hann_w * hann_w * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMalloc(&d_H_dose, (size_t)n_frames * spec_pix * sizeof(float)));
    CUDA_CHECK(cudaMemcpy(d_H_dose, h_H_dose, (size_t)n_frames * spec_pix * sizeof(float), cudaMemcpyHostToDevice));

    CUDA_CHECK(cudaMalloc(&d_out_nodw, img_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_out_dw, img_pix * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_wsum, img_pix * sizeof(float)));
    CUDA_CHECK(cudaMemset(d_out_nodw, 0, img_pix * sizeof(float)));
    CUDA_CHECK(cudaMemset(d_out_dw, 0, img_pix * sizeof(float)));
    CUDA_CHECK(cudaMemset(d_wsum, 0, img_pix * sizeof(float)));

    int batch_cap = std::min(n_tiles, 64);
    float* d_stack = nullptr;
    cufftComplex *d_F_stack = nullptr, *d_F_nodw = nullptr, *d_F_dw = nullptr;
    float *d_t_nodw = nullptr, *d_t_dw = nullptr;
    int* d_uint = nullptr;
    float *d_ufrac = nullptr, *d_vel = nullptr, *d_cov3 = nullptr;

    CUDA_CHECK(cudaMalloc(&d_stack, (size_t)batch_cap * n_frames * fft_size * fft_size * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_F_stack, (size_t)batch_cap * n_frames * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_F_nodw, (size_t)batch_cap * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_F_dw, (size_t)batch_cap * spec_pix * sizeof(cufftComplex)));
    CUDA_CHECK(cudaMalloc(&d_t_nodw, (size_t)batch_cap * fft_size * fft_size * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_t_dw, (size_t)batch_cap * fft_size * fft_size * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_uint, (size_t)batch_cap * n_frames * 2 * sizeof(int)));
    CUDA_CHECK(cudaMalloc(&d_ufrac, (size_t)batch_cap * n_frames * 2 * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_vel, (size_t)batch_cap * n_frames * 2 * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_cov3, (size_t)batch_cap * n_frames * 3 * sizeof(float)));

    int dims[2] = {fft_size, fft_size};
    cufftHandle plan_r2c = 0, plan_c2r = 0;
    int cur_b = -1;

    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);
        if (b != cur_b) {
            if (cur_b > 0) { cufftDestroy(plan_r2c); cufftDestroy(plan_c2r); }
            CUFFT_CHECK(cufftPlanMany(&plan_r2c, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_R2C, b * n_frames));
            CUFFT_CHECK(cufftPlanMany(&plan_c2r, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_C2R, b));
            cur_b = b;
        }

        CUDA_CHECK(cudaMemcpy(d_uint, h_u_int + (size_t)off * n_frames * 2, (size_t)b * n_frames * 2 * sizeof(int), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_ufrac, h_u_frac + (size_t)off * n_frames * 2, (size_t)b * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_vel, h_vel + (size_t)off * n_frames * 2, (size_t)b * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_cov3, h_cov3 + (size_t)off * n_frames * 3, (size_t)b * n_frames * 3 * sizeof(float), cudaMemcpyHostToDevice));

        dim3 blk_ext(32, 8);
        dim3 grd_ext((fft_size + 31) / 32, (fft_size + 7) / 8, b * n_frames);
        k_stage3_extract_tiles<<<grd_ext, blk_ext>>>(
            d_frames, d_c0y, d_c0x, d_uint, d_stack, off, b, n_frames, H, W, fft_size, pad
        );
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_r2c, d_stack, d_F_stack));

        size_t tot_spec = (size_t)b * spec_pix;
        k_stage3_combine_fourier<<<(int)((tot_spec + 255) / 256), 256>>>(
            d_F_stack, d_H_dose, d_ufrac, d_vel, d_cov3, d_F_nodw, d_F_dw,
            b, n_frames, fft_size, nfx, use_vel, use_unc
        );
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F_nodw, d_t_nodw));
        CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F_dw, d_t_dw));

        size_t tot_core = (size_t)b * hann_w * hann_w;
        k_stage3_overlap_add<<<(int)((tot_core + 255) / 256), 256>>>(
            d_t_nodw, d_t_dw, d_c0y, d_c0x, d_syn, d_out_nodw, d_out_dw, d_wsum,
            off, b, H, W, fft_size, pad, hann_w
        );
        CUDA_CHECK(cudaGetLastError());
    }

    if (cur_b > 0) { cufftDestroy(plan_r2c); cufftDestroy(plan_c2r); }

    k_divide_by_weight<<<(int)((img_pix + 255) / 256), 256>>>(d_out_nodw, d_out_dw, d_wsum, img_pix);
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpy(h_out_nodw, d_out_nodw, img_pix * sizeof(float), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_out_dw, d_out_dw, img_pix * sizeof(float), cudaMemcpyDeviceToHost));

    cudaFree(d_frames); cudaFree(d_c0y); cudaFree(d_c0x); cudaFree(d_syn);
    cudaFree(d_H_dose); cudaFree(d_out_nodw); cudaFree(d_out_dw); cudaFree(d_wsum);
    cudaFree(d_stack); cudaFree(d_F_stack); cudaFree(d_F_nodw); cudaFree(d_F_dw);
    cudaFree(d_t_nodw); cudaFree(d_t_dw); cudaFree(d_uint); cudaFree(d_ufrac);
    cudaFree(d_vel); cudaFree(d_cov3);
    return 0;
}

} // extern "C"

// ---------------------------------------------------------------------------
// 5. GPU-Resident Movie Session (reusable across movies, zero per-movie allocs)
// ---------------------------------------------------------------------------
#include "resident_session.cuh"

__global__ void k_extract_windowed_tiles_fp(
    const float* __restrict__ frames,
    const float* __restrict__ b_map, // NULL or (H, W)
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    const float* __restrict__ win,
    const float* __restrict__ means,
    float* __restrict__ out_tiles,
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    int dx = blockIdx.x * blockDim.x + threadIdx.x;
    int dy = blockIdx.y * blockDim.y + threadIdx.y;
    int plane_id = blockIdx.z;
    if (dx >= tw || dy >= th || plane_id >= batch_tiles * n_frames) return;
    int b = plane_id / n_frames;
    int t = plane_id - b * n_frames;
    int w_idx = tile_offset + b;
    int gy = y0s[w_idx] + dy;
    int gx = x0s[w_idx] + dx;
    size_t pix_off = (size_t)gy * W + gx;
    float v = frames[(size_t)t * H * W + pix_off];
    if (b_map != nullptr) v -= b_map[pix_off];
    size_t rem = (size_t)dy * tw + dx;
    out_tiles[(size_t)plane_id * th * tw + rem] = (v - means[plane_id]) * win[rem];
}

__global__ void k_extract_windowed_tiles_fp_vec4(
    const float* __restrict__ frames,
    const float* __restrict__ b_map, // NULL or (H, W)
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    const float* __restrict__ win,
    const float* __restrict__ means,
    float* __restrict__ out_tiles,
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    int dx4 = (blockIdx.x * blockDim.x + threadIdx.x) * 4;
    int dy = blockIdx.y * blockDim.y + threadIdx.y;
    int plane_id = blockIdx.z;
    if (dx4 >= tw || dy >= th || plane_id >= batch_tiles * n_frames) return;
    int b = plane_id / n_frames;
    int t = plane_id - b * n_frames;
    int w_idx = tile_offset + b;
    int gy = y0s[w_idx] + dy;
    int gx = x0s[w_idx] + dx4;
    size_t pix_off = (size_t)gy * W + gx;
    const float* src = frames + (size_t)t * H * W + pix_off;
    float4 v;
    if ((((uintptr_t)src) & 15) == 0) {
        v = *reinterpret_cast<const float4*>(src);
    } else {
        v.x = __ldg(src);
        v.y = __ldg(src + 1);
        v.z = __ldg(src + 2);
        v.w = __ldg(src + 3);
    }
    if (b_map != nullptr) {
        const float* bm = b_map + pix_off;
        if ((((uintptr_t)bm) & 15) == 0) {
            float4 bv = *reinterpret_cast<const float4*>(bm);
            v.x -= bv.x; v.y -= bv.y; v.z -= bv.z; v.w -= bv.w;
        } else {
            v.x -= __ldg(bm);
            v.y -= __ldg(bm + 1);
            v.z -= __ldg(bm + 2);
            v.w -= __ldg(bm + 3);
        }
    }
    float mu = means[plane_id];
    size_t rem = (size_t)dy * tw + dx4;
    float4 wv = *reinterpret_cast<const float4*>(win + rem);
    float4 out;
    out.x = (v.x - mu) * wv.x;
    out.y = (v.y - mu) * wv.y;
    out.z = (v.z - mu) * wv.z;
    out.w = (v.w - mu) * wv.w;
    *reinterpret_cast<float4*>(out_tiles + (size_t)plane_id * th * tw + rem) = out;
}

__global__ void k_tile_mean_fp(
    const float* __restrict__ frames,
    const float* __restrict__ b_map,
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    float* __restrict__ means,
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    int idx = blockIdx.x;
    int b = idx / n_frames;
    int t = idx - b * n_frames;
    int w_idx = tile_offset + b;
    int y0 = y0s[w_idx];
    int x0 = x0s[w_idx];
    const float* frame = frames + (size_t)t * H * W;
    int npix = th * tw;
    double acc = 0.0;
    for (int i = threadIdx.x; i < npix; i += blockDim.x) {
        int dy = i / tw;
        int dx = i - dy * tw;
        size_t p = (size_t)(y0 + dy) * W + (x0 + dx);
        double v = (double)frame[p];
        if (b_map != nullptr) v -= (double)b_map[p];
        acc += v;
    }
    __shared__ double sh[32];
    acc = block_reduce_sum(acc, sh);
    if (threadIdx.x == 0) means[idx] = (float)(acc / (double)npix);
}

static int compute_session_frame_stats(MovieGPUSession* s) {
    size_t frame_pix = (size_t)s->H * s->W;
    CUDA_CHECK(s->d_frame_sums.ensure((size_t)s->n_frames + 1));
    CUDA_CHECK(s->d_frame_means.ensure((size_t)s->n_frames));
    CUDA_CHECK(s->h_stat_f64.ensure((size_t)s->n_frames + 1));

    CUDA_CHECK(cudaMemsetAsync(s->d_frame_sums.ptr, 0, ((size_t)s->n_frames + 1) * sizeof(double), s->stream));
    int blocks_x = (int)std::min<size_t>(256, (frame_pix + 255) / 256);
    dim3 grid(blocks_x, s->n_frames);
    ngmc_res::k_frame_means_and_f0_stats<<<grid, 256, 0, s->stream>>>(
        s->d_frames().ptr, s->d_frame_sums.ptr, s->d_frame_sums.ptr + s->n_frames, s->n_frames, frame_pix
    );
    CUDA_CHECK(cudaGetLastError());
    ngmc_res::k_finalize_frame_means<<<(s->n_frames + 63) / 64, 64, 0, s->stream>>>(
        s->d_frame_sums.ptr, s->d_frame_means.ptr, s->n_frames, frame_pix
    );
    CUDA_CHECK(cudaGetLastError());

    // Fetch frame0 sum & sum2 for frame0_std
    CUDA_CHECK(cudaMemcpyAsync(s->h_stat_f64.ptr, s->d_frame_sums.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->h_stat_f64.ptr + 1, s->d_frame_sums.ptr + s->n_frames, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    double f0_mean = s->h_stat_f64.ptr[0] / (double)frame_pix;
    double f0_var = fmax(0.0, s->h_stat_f64.ptr[1] / (double)frame_pix - f0_mean * f0_mean);
    s->frame0_std = sqrt(f0_var) + 1e-12;
    return 0;
}

static int ensure_h2d_bounce(MovieGPUSession* s) {
    constexpr size_t kChunkBytes = 16ULL * 1024ULL * 1024ULL;
    for (int i = 0; i < 2; ++i) {
        CUDA_CHECK(s->h_h2d_bounce[i].ensure(kChunkBytes));
        if (!s->h2d_ev[i]) {
            CUDA_CHECK(cudaEventCreateWithFlags(&s->h2d_ev[i], cudaEventDisableTiming));
        }
    }
    return 0;
}

static int ensure_d2h_bounce(MovieGPUSession* s) {
    constexpr size_t kChunkBytes = 16ULL * 1024ULL * 1024ULL;
    for (int i = 0; i < 2; ++i) {
        CUDA_CHECK(s->h_d2h_bounce[i].ensure(kChunkBytes));
        if (!s->d2h_ev[i]) {
            CUDA_CHECK(cudaEventCreateWithFlags(&s->d2h_ev[i], cudaEventDisableTiming));
        }
    }
    return 0;
}

static int chunked_h2d_copy_on_stream(
    MovieGPUSession* s, cudaStream_t st, void* d_dst, const void* h_src, size_t n_bytes
) {
    constexpr size_t kChunkBytes = 16ULL * 1024ULL * 1024ULL;
    if (n_bytes <= 4ULL * 1024ULL * 1024ULL) {
        CUDA_CHECK(cudaMemcpyAsync(d_dst, h_src, n_bytes, cudaMemcpyHostToDevice, st));
        return 0;
    }
    // Direct zero-bounce DMA when caller passes pinned/registered host memory (~22 GB/s PCIe Gen4).
    cudaPointerAttributes attr{};
    if (cudaPointerGetAttributes(&attr, h_src) == cudaSuccess && attr.type == cudaMemoryTypeHost) {
        CUDA_CHECK(cudaMemcpyAsync(d_dst, h_src, n_bytes, cudaMemcpyHostToDevice, st));
        return 0;
    }
    (void)cudaGetLastError();
    const uint8_t* src = reinterpret_cast<const uint8_t*>(h_src);
    uint8_t* dst = reinterpret_cast<uint8_t*>(d_dst);
    size_t off = 0;
    int chunk = 0;
    while (off < n_bytes) {
        size_t len = std::min(kChunkBytes, n_bytes - off);
        int slot = chunk & 1;
        if (chunk >= 2) {
            CUDA_CHECK(cudaEventSynchronize(s->h2d_ev[slot]));
        }
        s->memcpy_pool.copy(s->h_h2d_bounce[slot].ptr, src + off, len);
        CUDA_CHECK(cudaMemcpyAsync(dst + off, s->h_h2d_bounce[slot].ptr, len, cudaMemcpyHostToDevice, st));
        CUDA_CHECK(cudaEventRecord(s->h2d_ev[slot], st));
        off += len;
        ++chunk;
    }
    return 0;
}

static int chunked_d2h_copy_on_stream(
    MovieGPUSession* s, cudaStream_t st, void* h_dst, const void* d_src, size_t n_bytes
) {
    constexpr size_t kChunkBytes = 16ULL * 1024ULL * 1024ULL;
    if (n_bytes <= 4ULL * 1024ULL * 1024ULL) {
        CUDA_CHECK(cudaMemcpyAsync(h_dst, d_src, n_bytes, cudaMemcpyDeviceToHost, st));
        CUDA_CHECK(cudaStreamSynchronize(st));
        return 0;
    }
    if (ensure_d2h_bounce(s) != 0) return -1;
    const uint8_t* src = reinterpret_cast<const uint8_t*>(d_src);
    uint8_t* dst = reinterpret_cast<uint8_t*>(h_dst);
    size_t off = 0;
    int chunk = 0;
    size_t prev_off = 0, prev_len = 0;
    while (off < n_bytes) {
        size_t len = std::min(kChunkBytes, n_bytes - off);
        int slot = chunk & 1;
        CUDA_CHECK(cudaMemcpyAsync(s->h_d2h_bounce[slot].ptr, src + off, len, cudaMemcpyDeviceToHost, st));
        CUDA_CHECK(cudaEventRecord(s->d2h_ev[slot], st));
        if (chunk >= 1) {
            int pslot = (chunk - 1) & 1;
            CUDA_CHECK(cudaEventSynchronize(s->d2h_ev[pslot]));
            s->d2h_memcpy_pool.copy(dst + prev_off, s->h_d2h_bounce[pslot].ptr, prev_len);
        }
        prev_off = off;
        prev_len = len;
        off += len;
        ++chunk;
    }
    if (chunk >= 1) {
        int pslot = (chunk - 1) & 1;
        CUDA_CHECK(cudaEventSynchronize(s->d2h_ev[pslot]));
        s->d2h_memcpy_pool.copy(dst + prev_off, s->h_d2h_bounce[pslot].ptr, prev_len);
    }
    return 0;
}

static int chunked_d2h_copy(MovieGPUSession* s, void* h_dst, const void* d_src, size_t n_bytes) {
    return chunked_d2h_copy_on_stream(s, s->stream, h_dst, d_src, n_bytes);
}

static void d2h_worker_loop(MovieGPUSession* s) {
    (void)cudaSetDevice(s->device_id);
    for (;;) {
        float *p_nodw = nullptr, *p_dw = nullptr, *p_cov = nullptr;
        size_t img_pix = 0;
        int out_mask = 3;
        {
            std::unique_lock<std::mutex> lk(s->d2h_m);
            s->d2h_cv.wait(lk, [&] { return s->d2h_stop || s->d2h_busy; });
            if (s->d2h_stop) return;
            p_nodw = s->d2h_p_nodw;
            p_dw = s->d2h_p_dw;
            p_cov = s->d2h_p_cov;
            img_pix = s->d2h_img_pix;
            out_mask = s->d2h_output_mask;
        }
        int rc = 0;
        cudaError_t err = cudaStreamWaitEvent(s->d2h_stream, s->s3_compute_done_ev, 0);
        if (err != cudaSuccess) {
            rc = -20;
        } else {
            size_t bytes = img_pix * sizeof(float);
            if ((out_mask & 1) && chunked_d2h_copy_on_stream(s, s->d2h_stream, p_nodw, s->d_s3_out_nodw.ptr, bytes) != 0) rc = -8;
            else if ((out_mask & 2) && chunked_d2h_copy_on_stream(s, s->d2h_stream, p_dw, s->d_s3_out_dw.ptr, bytes) != 0) rc = -9;
            else if (chunked_d2h_copy_on_stream(s, s->d2h_stream, p_cov, s->d_s3_cov_mask.ptr, bytes) != 0) rc = -10;
            if (rc == 0) {
                if (out_mask & 1) ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 0, s->h_s3_sv.ptr + 0, s->d2h_stats_nodw);
                if (out_mask & 2) ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 2, s->h_s3_sv.ptr + 3, s->d2h_stats_dw);
                ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 4, s->h_s3_sv.ptr + 6, s->d2h_stats_cov);
            }
        }
        {
            std::lock_guard<std::mutex> lk(s->d2h_m);
            s->d2h_rc = rc;
            s->d2h_busy = false;
        }
        s->d2h_cv.notify_all();
    }
}

static int wait_stage3_d2h_internal(MovieGPUSession* s) {
    if (!s) return 0;
    std::unique_lock<std::mutex> lk(s->d2h_m);
    s->d2h_cv.wait(lk, [&] { return !s->d2h_busy; });
    return s->d2h_rc;
}

static int chunked_h2d_copy_from_fd_on_stream(
    MovieGPUSession* s, cudaStream_t st, void* d_dst, int fd, int64_t file_off, size_t n_bytes
) {
    constexpr size_t kChunkBytes = 16ULL * 1024ULL * 1024ULL;
    uint8_t* dst = reinterpret_cast<uint8_t*>(d_dst);
    size_t off = 0;
    int chunk = 0;
    while (off < n_bytes) {
        size_t len = std::min(kChunkBytes, n_bytes - off);
        int slot = chunk & 1;
        if (chunk >= 2) {
            CUDA_CHECK(cudaEventSynchronize(s->h2d_ev[slot]));
        }
        if (!s->memcpy_pool.pread_parallel(s->h_h2d_bounce[slot].ptr, fd, file_off + (int64_t)off, len)) {
            return -9;
        }
        CUDA_CHECK(cudaMemcpyAsync(dst + off, s->h_h2d_bounce[slot].ptr, len, cudaMemcpyHostToDevice, st));
        CUDA_CHECK(cudaEventRecord(s->h2d_ev[slot], st));
        off += len;
        ++chunk;
    }
    return 0;
}

static int run_h2d_and_unpack(
    MovieGPUSession* s, cudaStream_t st, int target_bank,
    const void* h_raw, int direct_fd, int64_t direct_off,
    int dtype, int n_frames, int H, int W, int apply_gain
) {
    if (st == s->h2d_stream && s->s3_ev_recorded) {
        // Ensure prior movie's Stage 3 has finished reading the alternate frame bank before overwriting it.
        CUDA_CHECK(cudaStreamWaitEvent(st, s->s3_compute_done_ev, 0));
    }
    size_t frame_pix = (size_t)H * W;
    size_t total_pix = (size_t)n_frames * frame_pix;
    size_t elem_sz = 0;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:    elem_sz = 1; break;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:   elem_sz = 2; break;
        case NGMC_DTYPE_FLOAT32: elem_sz = 4; break;
        default: return -4;
    }
    float* d_dst = s->d_frames_bank[target_bank].ptr;
    if (dtype == NGMC_DTYPE_FLOAT32) {
        int rc = (direct_fd >= 0)
            ? chunked_h2d_copy_from_fd_on_stream(s, st, d_dst, direct_fd, direct_off, total_pix * sizeof(float))
            : chunked_h2d_copy_on_stream(s, st, d_dst, h_raw, total_pix * sizeof(float));
        if (rc != 0) return rc;
        if (apply_gain) {
            ngmc_res::k_apply_gain_inplace<<<(int)((total_pix + 255) / 256), 256, 0, st>>>(
                d_dst, s->d_gain.ptr, n_frames, frame_pix
            );
            CUDA_CHECK(cudaGetLastError());
        }
    } else {
        size_t raw_bytes = total_pix * elem_sz;
        int rc = (direct_fd >= 0)
            ? chunked_h2d_copy_from_fd_on_stream(s, st, s->d_raw.ptr, direct_fd, direct_off, raw_bytes)
            : chunked_h2d_copy_on_stream(s, st, s->d_raw.ptr, h_raw, raw_bytes);
        if (rc != 0) return rc;
        ngmc_res::k_unpack_and_gain<<<(int)((total_pix + 255) / 256), 256, 0, st>>>(
            s->d_raw.ptr, dtype, apply_gain ? s->d_gain.ptr : nullptr,
            d_dst, n_frames, frame_pix
        );
        CUDA_CHECK(cudaGetLastError());
    }
    CUDA_CHECK(cudaStreamSynchronize(st));
    return 0;
}

static void h2d_worker_loop(MovieGPUSession* s) {
    (void)cudaSetDevice(s->device_id);
    for (;;) {
        int bank = 0, dtype = 0, nf = 0, H = 0, W = 0, apply_gain = 0, fd = -1;
        int64_t foff = 0;
        const void* src = nullptr;
        {
            std::unique_lock<std::mutex> lk(s->h2d_m);
            s->h2d_cv.wait(lk, [s] { return s->h2d_stop || (s->h2d_busy && !s->h2d_done); });
            if (s->h2d_stop) return;
            bank = s->h2d_target_bank;
            src = s->h2d_src;
            fd = s->h2d_fd;
            foff = s->h2d_file_off;
            dtype = s->h2d_dtype;
            nf = s->h2d_nf;
            H = s->h2d_H;
            W = s->h2d_W;
            apply_gain = s->h2d_apply_gain;
        }
        int rc = run_h2d_and_unpack(s, s->h2d_stream, bank, src, fd, foff, dtype, nf, H, W, apply_gain);
        {
            std::lock_guard<std::mutex> lk(s->h2d_m);
            s->h2d_rc = rc;
            s->h2d_done = true;
        }
        s->h2d_cv.notify_all();
    }
}

static int run_hot_pixel_clean_and_stats(
    MovieGPUSession* s, int clean_hot, float sigma_thresh, float max_fraction, int* h_n_hot_out
) {
    int n_frames = s->n_frames, H = s->H, W = s->W;
    size_t frame_pix = (size_t)H * W;
    int n_bad_total = 0;
    for (int i = 0; i < 6; ++i) s->last_defect_stats[i] = 0;

    if (clean_hot) {
        CUDA_CHECK(s->d_mean_img.ensure(frame_pix));
        CUDA_CHECK(s->d_diff.ensure(frame_pix));
        CUDA_CHECK(s->d_bad_mask.ensure(frame_pix));
        CUDA_CHECK(s->d_bad_count.ensure(1));
        uint32_t max_bad = (uint32_t)std::max<double>(1.0, floor((double)max_fraction * (double)frame_pix));

        ngmc_res::DeviceBuf<uint8_t>& d_gain_bad = s->d_def_gain_bad;
        ngmc_res::DeviceBuf<uint8_t>& d_all_zero = s->d_def_all_zero;
        ngmc_res::DeviceBuf<uint8_t>& d_az_final = s->d_def_az_final;
        ngmc_res::DeviceBuf<uint8_t>& d_next_bad = s->d_def_next_bad;
        ngmc_res::DeviceBuf<unsigned long long>& d_cnts = s->d_def_cnts;
        CUDA_CHECK(d_gain_bad.ensure(frame_pix));
        CUDA_CHECK(d_all_zero.ensure(frame_pix));
        CUDA_CHECK(d_cnts.ensure(4));
        CUDA_CHECK(s->d_stat_f64.ensure(2));
        CUDA_CHECK(cudaMemsetAsync(d_cnts.ptr, 0, 4 * sizeof(unsigned long long), s->stream));
        CUDA_CHECK(cudaMemsetAsync(s->d_stat_f64.ptr, 0, sizeof(double), s->stream));

        const float* gptr = (s->has_gain && s->gain_H == H && s->gain_W == W) ? s->d_gain.ptr : nullptr;
        ngmc_res::k_defect_mean_and_premask<<<512, 256, 0, s->stream>>>(
            s->d_frames().ptr, gptr, s->d_mean_img.ptr,
            d_gain_bad.ptr, d_all_zero.ptr, d_cnts.ptr, s->d_stat_f64.ptr,
            n_frames, frame_pix
        );
        CUDA_CHECK(cudaGetLastError());

        unsigned long long h_cnts[4] = {0, 0, 0, 0};
        CUDA_CHECK(cudaMemcpyAsync(h_cnts, d_cnts.ptr, 4 * sizeof(unsigned long long), cudaMemcpyDeviceToHost, s->stream));
        CUDA_CHECK(cudaStreamSynchronize(s->stream));

        unsigned long long n_gb = h_cnts[0];
        unsigned long long n_raw_az = h_cnts[1];
        unsigned long long has_neg = h_cnts[2];

        // Class 1: gain_bad (gain <= 0, non-finite gain, or non-finite frame pixel).
        // ALWAYS kept and repaired, independent of all_zero or hot_cold overflow.
        int n_gb_kept = (int)n_gb;
        int n_az_kept = 0;
        int ov_az = 0;
        int n_hc_kept = 0;
        int ov_hc = 0;

        // Class 2: all_zero dead pixels via exact 8-connected boundary-ring Poisson test
        // (shared identically with CPU `defects.py:_select_all_zero_boundary_ring`).
        // Transfers ONLY sparse raw_az coords + their unique valid boundary pixels (~20-40 KB).
        int keep_all_zero = 0;
        if (n_frames >= 2 && has_neg == 0 && n_raw_az > 0) {
            size_t max_az_xfer = (size_t)std::max<uint32_t>(max_bad * 8u, 65536u);
            if ((size_t)n_raw_az > max_az_xfer) {
                ov_az = 1; // Far above max_fraction cap; skip all_zero without cancelling others.
            } else {
                CUDA_CHECK(d_az_final.ensure(frame_pix));
                CUDA_CHECK(cudaMemsetAsync(d_az_final.ptr, 0, frame_pix * sizeof(uint8_t), s->stream));
                CUDA_CHECK(s->d_def_az_coords.ensure((size_t)n_raw_az * 2));
                CUDA_CHECK(cudaMemsetAsync(s->d_bad_count.ptr, 0, sizeof(uint32_t), s->stream));
                ngmc_res::k_defect_collect_coords<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                    d_all_zero.ptr, s->d_def_az_coords.ptr, s->d_bad_count.ptr, H, W, (uint32_t)n_raw_az
                );
                CUDA_CHECK(cudaGetLastError());

                // Copy sparse raw_az coords and the single 2D double mean_img + uint8 gain_bad?
                // Even faster: keep only the compact raw_az mask + mean_img rows in bounding box!
                std::vector<int> h_az_yx((size_t)n_raw_az * 2);
                CUDA_CHECK(cudaMemcpyAsync(h_az_yx.data(), s->d_def_az_coords.ptr, (size_t)n_raw_az * 2 * sizeof(int), cudaMemcpyDeviceToHost, s->stream));
                CUDA_CHECK(cudaStreamSynchronize(s->stream));

                // Build sparse pixel->index map for Union-Find 8-connected components.
                std::unordered_map<uint64_t, int> pix_to_i;
                pix_to_i.reserve((size_t)n_raw_az * 2);
                for (int i = 0; i < (int)n_raw_az; ++i) {
                    uint64_t key = (uint64_t)(uint32_t)h_az_yx[2 * i] * (uint64_t)W + (uint64_t)(uint32_t)h_az_yx[2 * i + 1];
                    pix_to_i[key] = i;
                }
                std::vector<int> uf((size_t)n_raw_az);
                for (int i = 0; i < (int)n_raw_az; ++i) uf[i] = i;
                auto uf_find = [&](int a) {
                    while (uf[a] != a) { uf[a] = uf[uf[a]]; a = uf[a]; }
                    return a;
                };
                auto uf_union = [&](int a, int b) {
                    a = uf_find(a); b = uf_find(b);
                    if (a != b) uf[b] = a;
                };
                const int dyo[8] = {-1,-1,-1, 0, 0, 1, 1, 1};
                const int dxo[8] = {-1, 0, 1,-1, 1,-1, 0, 1};
                std::vector<uint8_t> has_core_i((size_t)n_raw_az, 0);
                std::vector<uint64_t> ring_keys_all;
                ring_keys_all.reserve((size_t)n_raw_az * 4);
                for (int i = 0; i < (int)n_raw_az; ++i) {
                    int y = h_az_yx[2 * i];
                    int x = h_az_yx[2 * i + 1];
                    for (int k = 0; k < 8; ++k) {
                        int yy = y + dyo[k], xx = x + dxo[k];
                        if (yy < 0 || yy >= H || xx < 0 || xx >= W) continue;
                        uint64_t nk = (uint64_t)(uint32_t)yy * (uint64_t)W + (uint64_t)(uint32_t)xx;
                        auto it = pix_to_i.find(nk);
                        if (it != pix_to_i.end()) {
                            uf_union(i, it->second);
                        } else {
                            ring_keys_all.push_back(nk);
                        }
                    }
                    // Full interior 7x7 core check in O(49) sparse hash lookups.
                    if (y >= 3 && y + 3 < H && x >= 3 && x + 3 < W) {
                        bool ok7 = true;
                        for (int dy = -3; dy <= 3 && ok7; ++dy) {
                            for (int dx = -3; dx <= 3; ++dx) {
                                uint64_t ck = (uint64_t)(uint32_t)(y + dy) * (uint64_t)W + (uint64_t)(uint32_t)(x + dx);
                                if (pix_to_i.find(ck) == pix_to_i.end()) { ok7 = false; break; }
                            }
                        }
                        if (ok7) has_core_i[i] = 1;
                    }
                }

                // Group pixels by connected component root.
                std::unordered_map<int, std::vector<int>> comps;
                for (int i = 0; i < (int)n_raw_az; ++i) comps[uf_find(i)].push_back(i);

                // Download mean_img + gain_bad ONLY when n_raw_az > 0 (one host copy, or sparse gather).
                // Sparse gather avoids copying 114 MB on 4K images: download row-by-row? Actually
                // unique ring pixels is ~2,000 -> gather into a tiny device buffer!
                std::sort(ring_keys_all.begin(), ring_keys_all.end());
                ring_keys_all.erase(std::unique(ring_keys_all.begin(), ring_keys_all.end()), ring_keys_all.end());

                // Simple fast lookup: gather mean_img and gain_bad for only unique ring pixels on host via one small kernel?
                // Or copy mean_img + gain_bad directly when small, and sparse-gather when large.
                std::unordered_map<uint64_t, double> ring_sum_map;
                std::vector<uint8_t> h_gb_flag;
                if (!ring_keys_all.empty()) {
                    size_t n_ring = ring_keys_all.size();
                    std::vector<int> h_rk_yx(n_ring * 2);
                    for (size_t i = 0; i < n_ring; ++i) {
                        h_rk_yx[2 * i] = (int)(ring_keys_all[i] / (uint64_t)W);
                        h_rk_yx[2 * i + 1] = (int)(ring_keys_all[i] % (uint64_t)W);
                    }
                    // Gather via s->d_bad_coords / s->d_def_tmp_j? Reuse scratch:
                    ngmc_res::DeviceBuf<int> d_rk;
                    ngmc_res::DeviceBuf<double> d_rv;
                    ngmc_res::DeviceBuf<uint8_t> d_rg;
                    // Actually use inline gather via cudaMemcpy or fast full copy?
                    // Note: copying mean_img (114 MB) takes ~4 ms, while a 10-line gather kernel copies 16 KB (~0.01 ms)!
                    // Use d_def_az_coords (already sized to >= n_raw_az*2; ensure n_ring*2) + gather directly!
                    CUDA_CHECK(d_rk.ensure(n_ring * 2));
                    CUDA_CHECK(d_rv.ensure(n_ring));
                    CUDA_CHECK(d_rg.ensure(n_ring));
                    CUDA_CHECK(cudaMemcpyAsync(d_rk.ptr, h_rk_yx.data(), n_ring * 2 * sizeof(int), cudaMemcpyHostToDevice, s->stream));
                    // Read mean_img and gain_bad via tiny lambda kernel? Define k_defect_gather_ring at namespace scope.
                    std::vector<double> h_rv(n_ring);
                    h_gb_flag.assign(n_ring, 0);
                    // Wait: call k_defect_gather_ring (added in resident_session.cuh below).
                    ngmc_res::k_defect_gather_ring<<<(int)((n_ring + 255) / 256), 256, 0, s->stream>>>(
                        s->d_mean_img.ptr, d_gain_bad.ptr, d_rk.ptr, (int)n_ring, W, n_frames, d_rv.ptr, d_rg.ptr
                    );
                    CUDA_CHECK(cudaGetLastError());
                    CUDA_CHECK(cudaMemcpyAsync(h_rv.data(), d_rv.ptr, n_ring * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
                    CUDA_CHECK(cudaMemcpyAsync(h_gb_flag.data(), d_rg.ptr, n_ring * sizeof(uint8_t), cudaMemcpyDeviceToHost, s->stream));
                    CUDA_CHECK(cudaStreamSynchronize(s->stream));
                    ring_sum_map.reserve(n_ring * 2);
                    for (size_t i = 0; i < n_ring; ++i) {
                        if (h_gb_flag[i] == 0u) ring_sum_map[ring_keys_all[i]] = h_rv[i];
                    }
                }

                // Evaluate boundary-ring q25 per component (exact match to defects.py!).
                std::vector<int> kept_yx;
                kept_yx.reserve((size_t)n_raw_az * 2);
                std::vector<double> vals;
                std::vector<uint64_t> comp_ring;
                for (const auto& kv : comps) {
                    const auto& mems = kv.second;
                    comp_ring.clear();
                    bool has_core = false;
                    for (int i : mems) {
                        if (has_core_i[i]) has_core = true;
                        int y = h_az_yx[2 * i], x = h_az_yx[2 * i + 1];
                        for (int k = 0; k < 8; ++k) {
                            int yy = y + dyo[k], xx = x + dxo[k];
                            if (yy < 0 || yy >= H || xx < 0 || xx >= W) continue;
                            uint64_t nk = (uint64_t)(uint32_t)yy * (uint64_t)W + (uint64_t)(uint32_t)xx;
                            if (pix_to_i.find(nk) == pix_to_i.end()) {
                                if (ring_sum_map.find(nk) != ring_sum_map.end()) comp_ring.push_back(nk);
                            }
                        }
                    }
                    if (comp_ring.empty()) continue;
                    std::sort(comp_ring.begin(), comp_ring.end());
                    comp_ring.erase(std::unique(comp_ring.begin(), comp_ring.end()), comp_ring.end());
                    vals.clear();
                    vals.reserve(comp_ring.size());
                    for (uint64_t nk : comp_ring) vals.push_back(ring_sum_map[nk]);
                    std::sort(vals.begin(), vals.end());
                    // Linear interpolation matching numpy.percentile(vals, 25.0).
                    double pos = 0.25 * (double)(vals.size() - 1);
                    size_t lo = (size_t)floor(pos);
                    size_t hi = std::min(vals.size() - 1, lo + 1);
                    double frac = pos - (double)lo;
                    double q25 = vals[lo] * (1.0 - frac) + vals[hi] * frac;
                    // Same 1e-9 tolerance as defects.py: totals rebuilt as mean * n_frames
                    // are inexact for some integer sums (16/49*49 < 16).
                    if ((q25 >= 16.0 - 1e-9) || (has_core && q25 >= 4.0 - 1e-9)) {
                        for (int i : mems) {
                            kept_yx.push_back(h_az_yx[2 * i]);
                            kept_yx.push_back(h_az_yx[2 * i + 1]);
                        }
                    }
                }

                size_t n_az_cand = kept_yx.size() / 2;
                if (n_az_cand > 0) {
                    if (n_az_cand <= (size_t)max_bad) {
                        keep_all_zero = 1;
                        n_az_kept = (int)n_az_cand;
                        CUDA_CHECK(s->d_def_az_coords.ensure(kept_yx.size()));
                        CUDA_CHECK(cudaMemcpyAsync(s->d_def_az_coords.ptr, kept_yx.data(), kept_yx.size() * sizeof(int), cudaMemcpyHostToDevice, s->stream));
                        ngmc_res::k_defect_scatter_mask<<<(int)((n_az_cand + 255) / 256), 256, 0, s->stream>>>(
                            s->d_def_az_coords.ptr, (int)n_az_cand, W, d_az_final.ptr
                        );
                        CUDA_CHECK(cudaGetLastError());
                    } else {
                        ov_az = 1; // Skip all_zero only; NEVER cancel gain_bad or hot_cold.
                    }
                }
            }
        }

        // Build pre_bad = gain_bad | all_zero_kept into s->d_bad_mask.
        int has_prebad = (n_gb_kept > 0 || keep_all_zero) ? 1 : 0;
        if (has_prebad) {
            if (keep_all_zero) {
                CUDA_CHECK(cudaMemsetAsync(d_cnts.ptr, 0, sizeof(unsigned long long), s->stream));
                ngmc_res::k_defect_or_count<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                    d_gain_bad.ptr, d_az_final.ptr, s->d_bad_mask.ptr, frame_pix, d_cnts.ptr
                );
            } else {
                CUDA_CHECK(cudaMemcpyAsync(s->d_bad_mask.ptr, d_gain_bad.ptr, frame_pix * sizeof(uint8_t), cudaMemcpyDeviceToDevice, s->stream));
            }
            CUDA_CHECK(cudaGetLastError());
            ngmc_res::k_hotpx_neighbor_diff_masked<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                s->d_mean_img.ptr, s->d_bad_mask.ptr, s->d_diff.ptr, H, W
            );
            CUDA_CHECK(cudaGetLastError());
        } else {
            CUDA_CHECK(cudaMemsetAsync(s->d_bad_mask.ptr, 0, frame_pix * sizeof(uint8_t), s->stream));
            ngmc_res::k_hotpx_neighbor_diff<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                s->d_mean_img.ptr, s->d_diff.ptr, H, W
            );
            CUDA_CHECK(cudaGetLastError());
        }

        // Class 3: masked 3x3 hot/cold outliers excluding pre_bad (independent overflow cap).
        double med = 0.0, mad = 0.0;
        if (ngmc_res::gpu_exact_median_f64(s->d_diff.ptr, frame_pix, 0, 0.0, s->d_hist, s->h_hist, s->stream, &med) != 0)
            return -5;
        if (ngmc_res::gpu_exact_median_f64(s->d_diff.ptr, frame_pix, 1, med, s->d_hist, s->h_hist, s->stream, &mad) != 0)
            return -6;

        double robust_sigma = 1.4826 * mad;
        if (robust_sigma <= 1e-12) {
            CUDA_CHECK(s->d_stat_f64.ensure(2));
            CUDA_CHECK(s->h_stat_f64.ensure(2));
            CUDA_CHECK(cudaMemsetAsync(s->d_stat_f64.ptr, 0, 2 * sizeof(double), s->stream));
            ngmc_res::k_sum_sum2_f64<<<256, 256, 0, s->stream>>>(s->d_diff.ptr, frame_pix, s->d_stat_f64.ptr);
            CUDA_CHECK(cudaGetLastError());
            CUDA_CHECK(cudaMemcpyAsync(s->h_stat_f64.ptr, s->d_stat_f64.ptr, 2 * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
            CUDA_CHECK(cudaStreamSynchronize(s->stream));
            double m = s->h_stat_f64.ptr[0] / (double)frame_pix;
            double v = fmax(0.0, s->h_stat_f64.ptr[1] / (double)frame_pix - m * m);
            robust_sigma = sqrt(v);
        }

        if (robust_sigma > 1e-12) {
            double thresh = (double)sigma_thresh * robust_sigma;
            CUDA_CHECK(cudaMemsetAsync(d_cnts.ptr, 0, sizeof(unsigned long long), s->stream));
            ngmc_res::k_defect_count_hot_candidates<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                s->d_diff.ptr, s->d_bad_mask.ptr, frame_pix, med, thresh, d_cnts.ptr
            );
            CUDA_CHECK(cudaGetLastError());
            unsigned long long n_hc_cand = 0;
            CUDA_CHECK(cudaMemcpyAsync(&n_hc_cand, d_cnts.ptr, sizeof(unsigned long long), cudaMemcpyDeviceToHost, s->stream));
            CUDA_CHECK(cudaStreamSynchronize(s->stream));
            if (n_hc_cand > 0) {
                if (n_hc_cand <= (unsigned long long)max_bad) {
                    ngmc_res::k_defect_mark_hot_candidates<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                        s->d_diff.ptr, s->d_bad_mask.ptr, frame_pix, med, thresh
                    );
                    CUDA_CHECK(cudaGetLastError());
                    n_hc_kept = (int)n_hc_cand;
                } else {
                    ov_hc = 1; // Skip hot_cold only; NEVER cancel gain_bad or all_zero_kept.
                }
            }
        }

        // Exact total kept defect count across classes (dynamically sized coords buffer).
        uint32_t total_bad = (uint32_t)(n_gb_kept + n_az_kept + n_hc_kept);
        s->last_defect_stats[0] = n_gb_kept;
        s->last_defect_stats[1] = n_az_kept;
        s->last_defect_stats[2] = n_hc_kept;
        s->last_defect_stats[3] = ov_az;
        s->last_defect_stats[4] = ov_hc;
        s->last_defect_stats[5] = (int)total_bad;
        if (total_bad > 0) {
            CUDA_CHECK(s->d_bad_coords.ensure((size_t)total_bad * 2));
            CUDA_CHECK(cudaMemsetAsync(s->d_bad_count.ptr, 0, sizeof(uint32_t), s->stream));
            ngmc_res::k_defect_collect_coords<<<(int)((frame_pix + 255) / 256), 256, 0, s->stream>>>(
                s->d_bad_mask.ptr, s->d_bad_coords.ptr, s->d_bad_count.ptr, H, W, total_bad
            );
            CUDA_CHECK(cudaGetLastError());
            uint32_t h_cnt = 0;
            CUDA_CHECK(cudaMemcpyAsync(&h_cnt, s->d_bad_count.ptr, sizeof(uint32_t), cudaMemcpyDeviceToHost, s->stream));
            CUDA_CHECK(cudaStreamSynchronize(s->stream));
            n_bad_total = (int)std::min(h_cnt, total_bad);
            s->last_defect_stats[5] = n_bad_total;

            if (n_bad_total > 0) {
                int tpb = std::min(256, std::max(32, ((n_frames + 31) / 32) * 32));
                if (!has_prebad) {
                    // Isolated/small hot-pixel path: exact parity with CPU clean_hot_pixels / #320.
                    ngmc_res::k_hotpx_replace<<<n_bad_total, tpb, 0, s->stream>>>(
                        s->d_frames().ptr, s->d_bad_mask.ptr, s->d_bad_coords.ptr,
                        n_bad_total, n_frames, H, W
                    );
                    CUDA_CHECK(cudaGetLastError());
                } else {
                    // Dead-cluster / zero-gain path: sparse peel + harmonic Jacobi inpainting.
                    CUDA_CHECK(d_next_bad.ensure(frame_pix));
                    CUDA_CHECK(cudaMemcpyAsync(d_next_bad.ptr, s->d_bad_mask.ptr, frame_pix * sizeof(uint8_t), cudaMemcpyDeviceToDevice, s->stream));
                    uint32_t total_filled = 0;
                    int peel_passes = 0;
                    for (int iter = 0; iter < 128 && total_filled < (uint32_t)n_bad_total; ++iter) {
                        CUDA_CHECK(cudaMemsetAsync(s->d_bad_count.ptr, 0, sizeof(uint32_t), s->stream));
                        ngmc_res::k_defect_peel_step<<<n_bad_total, tpb, 0, s->stream>>>(
                            s->d_frames().ptr, s->d_bad_mask.ptr, d_next_bad.ptr, s->d_bad_coords.ptr,
                            n_bad_total, n_frames, H, W, s->d_bad_count.ptr
                        );
                        CUDA_CHECK(cudaGetLastError());
                        uint32_t changed = 0;
                        CUDA_CHECK(cudaMemcpyAsync(&changed, s->d_bad_count.ptr, sizeof(uint32_t), cudaMemcpyDeviceToHost, s->stream));
                        CUDA_CHECK(cudaStreamSynchronize(s->stream));
                        if (changed == 0) break;
                        CUDA_CHECK(cudaMemcpyAsync(s->d_bad_mask.ptr, d_next_bad.ptr, frame_pix * sizeof(uint8_t), cudaMemcpyDeviceToDevice, s->stream));
                        total_filled += changed;
                        peel_passes++;
                    }
                    // Guarantee ZERO non-finite pixels survive even for blocks larger than 2*128 px.
                    if (total_filled < (uint32_t)n_bad_total) {
                        ngmc_res::DeviceBuf<double> d_vsum_f;
                        ngmc_res::DeviceBuf<unsigned long long> d_vcnt_f;
                        ngmc_res::DeviceBuf<float> d_fallback;
                        CUDA_CHECK(d_vsum_f.ensure((size_t)n_frames));
                        CUDA_CHECK(d_vcnt_f.ensure((size_t)n_frames));
                        CUDA_CHECK(d_fallback.ensure((size_t)n_frames));
                        CUDA_CHECK(cudaMemsetAsync(d_vsum_f.ptr, 0, (size_t)n_frames * sizeof(double), s->stream));
                        CUDA_CHECK(cudaMemsetAsync(d_vcnt_f.ptr, 0, (size_t)n_frames * sizeof(unsigned long long), s->stream));
                        dim3 vgrid(256, n_frames);
                        ngmc_res::k_defect_valid_frame_means<<<vgrid, 256, 0, s->stream>>>(
                            s->d_frames().ptr, s->d_bad_mask.ptr, d_vsum_f.ptr, d_vcnt_f.ptr, n_frames, frame_pix
                        );
                        CUDA_CHECK(cudaGetLastError());
                        std::vector<double> h_vs((size_t)n_frames);
                        std::vector<unsigned long long> h_vc((size_t)n_frames);
                        CUDA_CHECK(cudaMemcpyAsync(h_vs.data(), d_vsum_f.ptr, (size_t)n_frames * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
                        CUDA_CHECK(cudaMemcpyAsync(h_vc.data(), d_vcnt_f.ptr, (size_t)n_frames * sizeof(unsigned long long), cudaMemcpyDeviceToHost, s->stream));
                        CUDA_CHECK(cudaStreamSynchronize(s->stream));
                        std::vector<float> h_fb((size_t)n_frames, 0.0f);
                        for (int t = 0; t < n_frames; ++t) {
                            if (h_vc[t] > 0) h_fb[t] = (float)(h_vs[t] / (double)h_vc[t]);
                            else return -7; // Entire frame is invalid/non-finite.
                        }
                        CUDA_CHECK(cudaMemcpyAsync(d_fallback.ptr, h_fb.data(), (size_t)n_frames * sizeof(float), cudaMemcpyHostToDevice, s->stream));
                        ngmc_res::k_defect_fill_remaining<<<n_bad_total, tpb, 0, s->stream>>>(
                            s->d_frames().ptr, s->d_bad_mask.ptr, s->d_bad_coords.ptr, d_fallback.ptr,
                            n_bad_total, n_frames, H, W
                        );
                        CUDA_CHECK(cudaGetLastError());
                    }
                    if (peel_passes > 1) {
                        CUDA_CHECK(s->d_def_tmp_j.ensure((size_t)n_bad_total * n_frames));
                        for (int j = 0; j < 8; ++j) {
                            ngmc_res::k_defect_jacobi_step<<<n_bad_total, tpb, 0, s->stream>>>(
                                s->d_frames().ptr, s->d_bad_coords.ptr, n_bad_total, n_frames, H, W, s->d_def_tmp_j.ptr
                            );
                            ngmc_res::k_defect_jacobi_scatter<<<n_bad_total, tpb, 0, s->stream>>>(
                                s->d_frames().ptr, s->d_bad_coords.ptr, n_bad_total, n_frames, H, W, s->d_def_tmp_j.ptr
                            );
                        }
                        CUDA_CHECK(cudaGetLastError());
                    }
                }
            }
        }
    }
    if (h_n_hot_out) *h_n_hot_out = n_bad_total;
    return compute_session_frame_stats(s);
}

extern "C" {

void* ngmc_session_create_empty() {
    MovieGPUSession* s = new MovieGPUSession();
    (void)cudaGetDevice(&s->device_id);
    if (cudaStreamCreateWithFlags(&s->stream, cudaStreamNonBlocking) != cudaSuccess) {
        delete s;
        return nullptr;
    }
    if (cudaStreamCreateWithFlags(&s->h2d_stream, cudaStreamNonBlocking) != cudaSuccess) {
        cudaStreamDestroy(s->stream);
        delete s;
        return nullptr;
    }
    if (cudaStreamCreateWithFlags(&s->d2h_stream, cudaStreamNonBlocking) != cudaSuccess) {
        cudaStreamDestroy(s->h2d_stream);
        cudaStreamDestroy(s->stream);
        delete s;
        return nullptr;
    }
    if (cudaEventCreateWithFlags(&s->s3_compute_done_ev, cudaEventDisableTiming) != cudaSuccess) {
        cudaStreamDestroy(s->d2h_stream);
        cudaStreamDestroy(s->h2d_stream);
        cudaStreamDestroy(s->stream);
        delete s;
        return nullptr;
    }
    return (void*)s;
}

int ngmc_session_set_gain(void* vs, const float* h_gain_or_null, int H, int W) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    if (h_gain_or_null == nullptr || H <= 0 || W <= 0) {
        s->has_gain = false;
        s->gain_H = 0;
        s->gain_W = 0;
        return 0;
    }
    size_t npix = (size_t)H * W;
    CUDA_CHECK(s->d_gain.ensure(npix));
    CUDA_CHECK(cudaMemcpyAsync(s->d_gain.ptr, h_gain_or_null, npix * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    s->gain_H = H;
    s->gain_W = W;
    s->has_gain = true;
    return 0;
}

int ngmc_session_load_raw(
    void* vs,
    const void* h_raw,
    int dtype,
    int n_frames, int H, int W,
    int apply_gain,
    int clean_hot,
    float sigma_thresh,
    float max_fraction,
    int* h_n_hot_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_raw || n_frames <= 0 || H <= 0 || W <= 0) return -1;
    if (apply_gain && (!s->has_gain || s->gain_H != H || s->gain_W != W)) return -3;

    s->n_frames = n_frames;
    s->H = H;
    s->W = W;
    s->has_resident_bmap = false;
    s->s1_bmap_is_ds2 = false;
    s->has_s1_ds2 = false;
    s->s0_F_valid_unpooled = false;

    size_t frame_pix = (size_t)H * W;
    size_t total_pix = (size_t)n_frames * frame_pix;
    size_t elem_sz = 0;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:    elem_sz = 1; break;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:   elem_sz = 2; break;
        case NGMC_DTYPE_FLOAT32: elem_sz = 4; break;
        default: return -4;
    }

    CUDA_CHECK(s->d_frames().ensure(total_pix));
    if (dtype != NGMC_DTYPE_FLOAT32) {
        CUDA_CHECK(s->d_raw.ensure(total_pix * elem_sz));
    }
    if (ensure_h2d_bounce(s) != 0) return -1;

    int rc = run_h2d_and_unpack(s, s->stream, s->cur_bank, h_raw, -1, 0, dtype, n_frames, H, W, apply_gain);
    if (rc != 0) return rc;
    return run_hot_pixel_clean_and_stats(s, clean_hot, sigma_thresh, max_fraction, h_n_hot_out);
}

int ngmc_session_load_fd(
    void* vs,
    int fd,
    int64_t file_off,
    int dtype,
    int n_frames, int H, int W,
    int apply_gain,
    int clean_hot,
    float sigma_thresh,
    float max_fraction,
    int* h_n_hot_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || fd < 0 || n_frames <= 0 || H <= 0 || W <= 0) return -1;
    if (apply_gain && (!s->has_gain || s->gain_H != H || s->gain_W != W)) return -3;

    s->n_frames = n_frames;
    s->H = H;
    s->W = W;
    s->has_resident_bmap = false;
    s->s1_bmap_is_ds2 = false;
    s->has_s1_ds2 = false;
    s->s0_F_valid_unpooled = false;

    size_t frame_pix = (size_t)H * W;
    size_t total_pix = (size_t)n_frames * frame_pix;
    size_t elem_sz = 0;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:    elem_sz = 1; break;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:   elem_sz = 2; break;
        case NGMC_DTYPE_FLOAT32: elem_sz = 4; break;
        default: return -4;
    }

    CUDA_CHECK(s->d_frames().ensure(total_pix));
    if (dtype != NGMC_DTYPE_FLOAT32) {
        CUDA_CHECK(s->d_raw.ensure(total_pix * elem_sz));
    }
    if (ensure_h2d_bounce(s) != 0) return -1;

    int rc = run_h2d_and_unpack(s, s->stream, s->cur_bank, nullptr, fd, file_off, dtype, n_frames, H, W, apply_gain);
    if (rc != 0) return rc;
    return run_hot_pixel_clean_and_stats(s, clean_hot, sigma_thresh, max_fraction, h_n_hot_out);
}

int ngmc_session_begin_async_load(
    void* vs,
    const void* h_raw,
    int dtype,
    int n_frames, int H, int W,
    int apply_gain
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_raw || n_frames <= 0 || H <= 0 || W <= 0) return -1;
    if (apply_gain && (!s->has_gain || s->gain_H != H || s->gain_W != W)) return -3;

    size_t frame_pix = (size_t)H * W;
    size_t total_pix = (size_t)n_frames * frame_pix;
    size_t elem_sz = 0;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:    elem_sz = 1; break;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:   elem_sz = 2; break;
        case NGMC_DTYPE_FLOAT32: elem_sz = 4; break;
        default: return -4;
    }

    int next_bank = s->cur_bank ^ 1;
    CUDA_CHECK(s->d_frames_bank[next_bank].ensure(total_pix));
    if (dtype != NGMC_DTYPE_FLOAT32) {
        CUDA_CHECK(s->d_raw.ensure(total_pix * elem_sz));
    }
    if (ensure_h2d_bounce(s) != 0) return -1;

    {
        std::unique_lock<std::mutex> lk(s->h2d_m);
        if (!s->h2d_thread.joinable()) s->h2d_thread = std::thread(h2d_worker_loop, s);
        s->h2d_cv.wait(lk, [s] { return !s->h2d_busy; });
        s->h2d_target_bank = next_bank;
        s->h2d_src = h_raw;
        s->h2d_fd = -1;
        s->h2d_file_off = 0;
        s->h2d_dtype = dtype;
        s->h2d_nf = n_frames;
        s->h2d_H = H;
        s->h2d_W = W;
        s->h2d_apply_gain = apply_gain;
        s->h2d_done = false;
        s->h2d_busy = true;
    }
    s->h2d_cv.notify_all();
    return 0;
}

int ngmc_session_begin_async_load_fd(
    void* vs,
    int fd,
    int64_t file_off,
    int dtype,
    int n_frames, int H, int W,
    int apply_gain
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || fd < 0 || n_frames <= 0 || H <= 0 || W <= 0) return -1;
    if (apply_gain && (!s->has_gain || s->gain_H != H || s->gain_W != W)) return -3;

    size_t frame_pix = (size_t)H * W;
    size_t total_pix = (size_t)n_frames * frame_pix;
    size_t elem_sz = 0;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:    elem_sz = 1; break;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:   elem_sz = 2; break;
        case NGMC_DTYPE_FLOAT32: elem_sz = 4; break;
        default: return -4;
    }

    int next_bank = s->cur_bank ^ 1;
    CUDA_CHECK(s->d_frames_bank[next_bank].ensure(total_pix));
    if (dtype != NGMC_DTYPE_FLOAT32) {
        CUDA_CHECK(s->d_raw.ensure(total_pix * elem_sz));
    }
    if (ensure_h2d_bounce(s) != 0) return -1;

    {
        std::unique_lock<std::mutex> lk(s->h2d_m);
        if (!s->h2d_thread.joinable()) s->h2d_thread = std::thread(h2d_worker_loop, s);
        s->h2d_cv.wait(lk, [s] { return !s->h2d_busy; });
        s->h2d_target_bank = next_bank;
        s->h2d_src = nullptr;
        s->h2d_fd = fd;
        s->h2d_file_off = file_off;
        s->h2d_dtype = dtype;
        s->h2d_nf = n_frames;
        s->h2d_H = H;
        s->h2d_W = W;
        s->h2d_apply_gain = apply_gain;
        s->h2d_done = false;
        s->h2d_busy = true;
    }
    s->h2d_cv.notify_all();
    return 0;
}

int ngmc_session_finish_async_load(
    void* vs,
    int clean_hot,
    float sigma_thresh,
    float max_fraction,
    int* h_n_hot_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int rc = 0, bank = 0, nf = 0, H = 0, W = 0;
    {
        std::unique_lock<std::mutex> lk(s->h2d_m);
        if (!s->h2d_busy) return -2;
        s->h2d_cv.wait(lk, [s] { return s->h2d_done; });
        rc = s->h2d_rc;
        bank = s->h2d_target_bank;
        nf = s->h2d_nf;
        H = s->h2d_H;
        W = s->h2d_W;
        s->h2d_busy = false;
        s->h2d_done = false;
    }
    s->h2d_cv.notify_all();
    if (rc != 0) return rc;

    s->cur_bank = bank;
    s->n_frames = nf;
    s->H = H;
    s->W = W;
    s->has_resident_bmap = false;
    s->s1_bmap_is_ds2 = false;
    s->has_s1_ds2 = false;
    s->s0_F_valid_unpooled = false;
    // Run hot-pixel cleaning & frame stats on h2d_stream so they overlap with
    // Movie n's Stage 3 on s->stream (touches only d_frames_bank[bank] & defect scratch).
    cudaStream_t saved_stream = s->stream;
    s->stream = s->h2d_stream;
    int clean_rc = run_hot_pixel_clean_and_stats(s, clean_hot, sigma_thresh, max_fraction, h_n_hot_out);
    s->stream = saved_stream;
    return clean_rc;
}

int ngmc_session_get_frames_f32(void* vs, float* h_out) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_out) return -1;
    size_t total_pix = (size_t)s->n_frames * s->H * s->W;
    CUDA_CHECK(cudaMemcpyAsync(h_out, s->d_frames().ptr, total_pix * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    return 0;
}

int ngmc_session_get_defect_stats(void* vs, int* h_out6) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_out6) return -1;
    for (int i = 0; i < 6; ++i) h_out6[i] = s->last_defect_stats[i];
    return 0;
}

int ngmc_session_get_defect_coords(void* vs, int* h_out_yx2) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_out_yx2) return -1;
    int n_bad = s->last_defect_stats[5];
    if (n_bad <= 0) return 0;
    CUDA_CHECK(cudaMemcpyAsync(h_out_yx2, s->d_bad_coords.ptr, (size_t)n_bad * 2 * sizeof(int), cudaMemcpyDeviceToHost, s->h2d_stream));
    CUDA_CHECK(cudaStreamSynchronize(s->h2d_stream));
    return 0;
}

int ngmc_session_get_defect_mask(void* vs, uint8_t* h_out_mask) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_out_mask) return -1;
    size_t frame_pix = (size_t)s->H * s->W;
    if (s->last_defect_stats[5] <= 0 || !s->d_bad_mask.ptr) {
        memset(h_out_mask, 0, frame_pix);
        return 0;
    }
    // Reconstruct exact defect mask from resident coords (peel clears d_bad_mask during fill).
    memset(h_out_mask, 0, frame_pix);
    int n_bad = s->last_defect_stats[5];
    std::vector<int> h_coords((size_t)n_bad * 2);
    CUDA_CHECK(cudaMemcpyAsync(h_coords.data(), s->d_bad_coords.ptr, (size_t)n_bad * 2 * sizeof(int), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    for (int i = 0; i < n_bad; ++i) {
        int y = h_coords[2 * i];
        int x = h_coords[2 * i + 1];
        if (y >= 0 && y < s->H && x >= 0 && x < s->W) {
            h_out_mask[(size_t)y * s->W + x] = 1u;
        }
    }
    return 0;
}

void* ngmc_session_create(const float* h_frames, int n_frames, int H, int W) {
    void* vs = ngmc_session_create_empty();
    if (!vs) return nullptr;
    if (ngmc_session_load_raw(vs, h_frames, NGMC_DTYPE_FLOAT32, n_frames, H, W, 0, 0, 6.0f, 0.01f, nullptr) != 0) {
        delete (MovieGPUSession*)vs;
        return nullptr;
    }
    return vs;
}

void ngmc_session_release_gpu(void* vs) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return;
    wait_stage3_d2h_internal(s);
    {
        std::lock_guard<std::mutex> lk(s->h2d_m);
        s->h2d_stop = true;
    }
    s->h2d_cv.notify_all();
    if (s->h2d_thread.joinable()) s->h2d_thread.join();
    {
        std::lock_guard<std::mutex> lk(s->d2h_m);
        s->d2h_stop = true;
    }
    s->d2h_cv.notify_all();
    if (s->d2h_thread.joinable()) s->d2h_thread.join();
    if (s->stream) cudaStreamSynchronize(s->stream);
    if (s->h2d_stream) cudaStreamSynchronize(s->h2d_stream);
    if (s->d2h_stream) cudaStreamSynchronize(s->d2h_stream);
    for (int i = 0; i < 2; ++i) {
        if (s->h2d_ev[i]) { cudaEventDestroy(s->h2d_ev[i]); s->h2d_ev[i] = nullptr; }
        if (s->d2h_ev[i]) { cudaEventDestroy(s->d2h_ev[i]); s->d2h_ev[i] = nullptr; }
    }
    if (s->s3_compute_done_ev) { cudaEventDestroy(s->s3_compute_done_ev); s->s3_compute_done_ev = nullptr; }
    s->release_gpu_buffers();
    if (s->d2h_stream) { cudaStreamDestroy(s->d2h_stream); s->d2h_stream = nullptr; }
    if (s->h2d_stream) { cudaStreamDestroy(s->h2d_stream); s->h2d_stream = nullptr; }
    if (s->stream) { cudaStreamDestroy(s->stream); s->stream = nullptr; }
}

void ngmc_session_destroy(void* vs) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return;
    ngmc_session_release_gpu(vs);
    delete s;
}

int ngmc_session_downsample(void* vs, int ds, float* h_out_ds) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int ny_d = (s->H / ds) & ~1;
    int nx_d = (s->W / ds) & ~1;
    if (ny_d < 2) ny_d = s->H / ds;
    if (nx_d < 2) nx_d = s->W / ds;
    size_t total = (size_t)s->n_frames * ny_d * nx_d;
    CUDA_CHECK(s->d_s0_ds.ensure(total));
    k_downsample_box<<<(int)((total + 255) / 256), 256, 0, s->stream>>>(
        s->d_frames().ptr, s->d_s0_ds.ptr, s->n_frames, s->H, s->W, ny_d, nx_d, ds
    );
    CUDA_CHECK(cudaGetLastError());
    s->s0_ds_ny = ny_d;
    s->s0_ds_nx = nx_d;
    s->s0_ds_factor = ds;
    if (h_out_ds) {
        CUDA_CHECK(cudaMemcpyAsync(h_out_ds, s->d_s0_ds.ptr, total * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
        CUDA_CHECK(cudaStreamSynchronize(s->stream));
    }
    return 0;
}

static int run_stage0_pairwise_on_device_frames(
    MovieGPUSession* s,
    const float* d_src_ds,
    int n_src, int ny_d, int nx_d, int ny_fft, int nx_fft, int ds,
    double pixel_size,
    const int* h_pair_i,
    const int* h_pair_j,
    int n_pairs,
    const double* h_init_shifts_or_null,
    int r_search,
    int n_med_frames,
    double* h_out_dx,
    double* h_out_dy,
    double* h_out_psr
) {
    int nfx = nx_fft / 2 + 1;
    size_t frame_pix_in = (size_t)ny_d * nx_d;
    size_t frame_pix = (size_t)ny_fft * nx_fft;
    size_t spec_pix = (size_t)ny_fft * nfx;
    size_t tot_pix = (size_t)n_src * frame_pix;

    // Frame means on d_src_ds
    CUDA_CHECK(s->d_frame_sums.ensure((size_t)n_src + 1));
    CUDA_CHECK(s->d_s1_means.ensure((size_t)n_src));
    CUDA_CHECK(cudaMemsetAsync(s->d_frame_sums.ptr, 0, (size_t)n_src * sizeof(double), s->stream));
    int bx = (int)std::min<size_t>(128, (frame_pix_in + 255) / 256);
    ngmc_res::k_frame_means_and_f0_stats<<<dim3(bx, n_src), 256, 0, s->stream>>>(
        d_src_ds, s->d_frame_sums.ptr, s->d_frame_sums.ptr + n_src, n_src, frame_pix_in
    );
    CUDA_CHECK(cudaGetLastError());
    ngmc_res::k_finalize_frame_means<<<(n_src + 63) / 64, 64, 0, s->stream>>>(
        s->d_frame_sums.ptr, s->d_s1_means.ptr, n_src, frame_pix_in
    );
    CUDA_CHECK(cudaGetLastError());

    // Mean-subtract + Tukey(alpha=0.1) (+ optional zero-pad to 2,3,5-smooth FFT dims)
    CUDA_CHECK(s->d_s0_win.ensure(tot_pix));
    if (ny_fft == ny_d && nx_fft == nx_d) {
        ngmc_res::k_s0_sub_mean_tukey<<<(int)((tot_pix + 255) / 256), 256, 0, s->stream>>>(
            d_src_ds, s->d_s1_means.ptr, s->d_s0_win.ptr, n_src, ny_d, nx_d, 0.1f
        );
    } else {
        ngmc_res::k_s0_sub_mean_tukey_pad<<<(int)((tot_pix + 255) / 256), 256, 0, s->stream>>>(
            d_src_ds, s->d_s1_means.ptr, s->d_s0_win.ptr, n_src, ny_d, nx_d, ny_fft, nx_fft, 0.1f
        );
    }
    CUDA_CHECK(cudaGetLastError());

    // Batched R2C FFT (cached plan)
    CUDA_CHECK(s->d_s0_F.ensure((size_t)n_src * spec_pix));
    cufftHandle plan_r2c = 0;
    CUFFT_CHECK(s->plans.get(ny_fft, nx_fft, n_src, CUFFT_R2C, s->stream, &plan_r2c));
    CUFFT_CHECK(cufftExecR2C(plan_r2c, s->d_s0_win.ptr, s->d_s0_F.ptr));

    // Build bandpass filter on GPU + find bp_max
    CUDA_CHECK(s->d_s0_bp.ensure(spec_pix));
    CUDA_CHECK(s->d_s0_bp_max.ensure(1));
    CUDA_CHECK(cudaMemsetAsync(s->d_s0_bp_max.ptr, 0, sizeof(float), s->stream));
    ngmc_res::k_s0_build_bp<<<(int)((spec_pix + 255) / 256), 256, 0, s->stream>>>(
        s->d_s0_bp.ptr, s->d_s0_bp_max.ptr, ny_fft, nx_fft, nfx, (double)ds, pixel_size
    );
    CUDA_CHECK(cudaGetLastError());

    float bp_max = 0.0f;
    CUDA_CHECK(cudaMemcpyAsync(&bp_max, s->d_s0_bp_max.ptr, sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    // Exact median of |F[0..n_med_frames-1, bp > 0.25 * bp_max]| on GPU
    float amp_med = 1.0f;
    if (ngmc_res::gpu_exact_median_f32_passband(
            s->d_s0_F.ptr, s->d_s0_bp.ptr, spec_pix, n_med_frames, 0.25f * bp_max,
            s->d_hist, s->h_hist, s->stream, &amp_med) != 0)
        return -5;
    float eps_white = (0.35f * amp_med) * (0.35f * amp_med) + 1e-12f;

    if (h_init_shifts_or_null != nullptr) {
        CUDA_CHECK(s->d_s0_shifts.ensure((size_t)n_src * 2));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s0_shifts.ptr, h_init_shifts_or_null, (size_t)n_src * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));
        int total = (int)((size_t)n_src * spec_pix);
        k_apply_preshift<<<(total + 255) / 256, 256, 0, s->stream>>>(
            s->d_s0_F.ptr, s->d_s0_shifts.ptr, n_src, ny_fft, nfx, (double)ds
        );
        CUDA_CHECK(cudaGetLastError());
    }

    CUDA_CHECK(s->d_s0_pi.ensure((size_t)n_pairs));
    CUDA_CHECK(s->d_s0_pj.ensure((size_t)n_pairs));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0_pi.ptr, h_pair_i, (size_t)n_pairs * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0_pj.ptr, h_pair_j, (size_t)n_pairs * sizeof(int), cudaMemcpyHostToDevice, s->stream));

    int batch_cap = (frame_pix >= 2000000) ? 16 : 64;
    int max_b = std::min(n_pairs, batch_cap);
    CUDA_CHECK(s->d_s0_cross.ensure((size_t)max_b * spec_pix));
    CUDA_CHECK(s->d_s0_cc.ensure((size_t)max_b * frame_pix));
    CUDA_CHECK(s->d_s0_dx.ensure((size_t)n_pairs));
    CUDA_CHECK(s->d_s0_dy.ensure((size_t)n_pairs));
    CUDA_CHECK(s->d_s0_psr.ensure((size_t)n_pairs));

    cufftHandle plan_c2r = 0;
    CUFFT_CHECK(s->plans.get(ny_fft, nx_fft, max_b, CUFFT_C2R, s->stream, &plan_c2r));

    for (int off = 0; off < n_pairs; off += max_b) {
        int b = std::min(max_b, n_pairs - off);
        size_t tot_spec = (size_t)b * spec_pix;
        k_pairwise_cross<<<(int)((tot_spec + 255) / 256), 256, 0, s->stream>>>(
            s->d_s0_F.ptr, s->d_s0_bp.ptr, s->d_s0_pi.ptr + off, s->d_s0_pj.ptr + off,
            s->d_s0_cross.ptr, b, (int)spec_pix, eps_white
        );
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_s0_cross.ptr, s->d_s0_cc.ptr));

        k_find_peaks_2d<<<b, 512, 0, s->stream>>>(
            s->d_s0_cc.ptr, b, ny_fft, nx_fft, r_search,
            s->d_s0_dx.ptr + off, s->d_s0_dy.ptr + off, s->d_s0_psr.ptr + off
        );
        CUDA_CHECK(cudaGetLastError());
    }

    CUDA_CHECK(cudaMemcpyAsync(h_out_dx, s->d_s0_dx.ptr, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(h_out_dy, s->d_s0_dy.ptr, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(h_out_psr, s->d_s0_psr.ptr, (size_t)n_pairs * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    return 0;
}

// Full GPU Stage 0 Level 1 with optional 2,3,5-smooth FFT padding
int ngmc_session_stage0_pairwise_ex(
    void* vs,
    int ds,
    double pixel_size,
    const int* h_pair_i,
    const int* h_pair_j,
    int n_pairs,
    const double* h_init_shifts_or_null,
    int r_search,
    int smooth_pad,
    double* h_out_dx,
    double* h_out_dy,
    double* h_out_psr,
    int* h_ny_d_out,
    int* h_nx_d_out,
    int* h_ny_fft_out,
    int* h_nx_fft_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || n_pairs <= 0) return -1;
    int N = s->n_frames;
    int ny_d, nx_d;
    const float* d_src_ds = nullptr;

    if (ds > 1) {
        ny_d = (s->H / ds) & ~1;
        nx_d = (s->W / ds) & ~1;
        if (ny_d < 2) ny_d = s->H / ds;
        if (nx_d < 2) nx_d = s->W / ds;
        size_t tot_ds = (size_t)N * ny_d * nx_d;
        CUDA_CHECK(s->d_s0_ds.ensure(tot_ds));
        k_downsample_box<<<(int)((tot_ds + 255) / 256), 256, 0, s->stream>>>(
            s->d_frames().ptr, s->d_s0_ds.ptr, N, s->H, s->W, ny_d, nx_d, ds
        );
        CUDA_CHECK(cudaGetLastError());
        d_src_ds = s->d_s0_ds.ptr;
    } else {
        ny_d = s->H;
        nx_d = s->W;
        d_src_ds = s->d_frames().ptr;
    }
    int ny_fft = smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(ny_d) : ny_d;
    int nx_fft = smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(nx_d) : nx_d;
    s->s0_ds_ny = ny_d;
    s->s0_ds_nx = nx_d;
    s->s0_fft_ny = ny_fft;
    s->s0_fft_nx = nx_fft;
    s->s0_ds_factor = ds;
    s->s0_smooth_pad = smooth_pad ? 1 : 0;
    s->s0_F_valid_unpooled = false;
    if (h_ny_d_out) *h_ny_d_out = ny_d;
    if (h_nx_d_out) *h_nx_d_out = nx_d;
    if (h_ny_fft_out) *h_ny_fft_out = ny_fft;
    if (h_nx_fft_out) *h_nx_fft_out = nx_fft;

    int rc = run_stage0_pairwise_on_device_frames(
        s, d_src_ds, N, ny_d, nx_d, ny_fft, nx_fft, ds, pixel_size,
        h_pair_i, h_pair_j, n_pairs, h_init_shifts_or_null, r_search, 1,
        h_out_dx, h_out_dy, h_out_psr
    );
    if (rc == 0 && h_init_shifts_or_null == nullptr) {
        s->s0_F_valid_unpooled = true;
    }
    return rc;
}

int ngmc_session_stage0_pairwise(
    void* vs,
    int ds,
    double pixel_size,
    const int* h_pair_i,
    const int* h_pair_j,
    int n_pairs,
    const double* h_init_shifts_or_null,
    int r_search,
    double* h_out_dx,
    double* h_out_dy,
    double* h_out_psr,
    int* h_ny_d_out,
    int* h_nx_d_out
) {
    return ngmc_session_stage0_pairwise_ex(
        vs, ds, pixel_size, h_pair_i, h_pair_j, n_pairs,
        h_init_shifts_or_null, r_search, 0,
        h_out_dx, h_out_dy, h_out_psr, h_ny_d_out, h_nx_d_out, nullptr, nullptr
    );
}

// GPU Stage 0 adaptive temporal pooling: averages resident d_s0_ds into M groups
// without overwriting d_s0_ds (preserving full-frame fine LOO refinement workspace).
int ngmc_session_stage0_pairwise_pooled(
    void* vs,
    int group_size,
    double pixel_size,
    const int* h_pair_i,
    const int* h_pair_j,
    int n_pairs,
    int r_search,
    double* h_out_dx,
    double* h_out_dy,
    double* h_out_psr
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || group_size < 2 || n_pairs <= 0 || s->s0_ds_ny <= 0 || s->s0_ds_nx <= 0) return -1;
    int N = s->n_frames;
    int M = (N + group_size - 1) / group_size;
    if (M < 2) return -2;
    int ny_d = s->s0_ds_ny;
    int nx_d = s->s0_ds_nx;
    int ny_fft = (s->s0_fft_ny >= ny_d) ? s->s0_fft_ny : ny_d;
    int nx_fft = (s->s0_fft_nx >= nx_d) ? s->s0_fft_nx : nx_d;
    int ds = s->s0_ds_factor;
    const float* d_src = (ds > 1) ? s->d_s0_ds.ptr : s->d_frames().ptr;
    size_t frame_pix = (size_t)ny_d * nx_d;

    s->s0_F_valid_unpooled = false;
    CUDA_CHECK(s->d_s0_pool.ensure((size_t)M * frame_pix));
    dim3 grd_p((int)((frame_pix + 255) / 256), M);
    ngmc_res::k_temporal_pool_frames<<<grd_p, 256, 0, s->stream>>>(
        d_src, s->d_s0_pool.ptr, N, group_size, M, frame_pix
    );
    CUDA_CHECK(cudaGetLastError());

    return run_stage0_pairwise_on_device_frames(
        s, s->d_s0_pool.ptr, M, ny_d, nx_d, ny_fft, nx_fft, ds, pixel_size,
        h_pair_i, h_pair_j, n_pairs, nullptr, r_search, M,
        h_out_dx, h_out_dy, h_out_psr
    );
}

// Stage 0 Level 2: GPU fine Fourier LOO refinement (reuses resident d_s0_F when unpooled!)
int ngmc_session_stage0_fine_prepare(
    void* vs,
    int do_extra_ds2,
    const int* h_ky_idx, int nky,
    const int* h_kx_idx, int nkx,
    const float* h_kx_flat,
    const float* h_ky_flat,
    const double* h_u_init,
    double* h_S_cross_out,
    double* h_N_pow_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || nky <= 0 || nkx <= 0) return -1;
    int N = s->n_frames;
    int wy = s->s0_ds_ny;
    int wx = s->s0_ds_nx;
    int wy_fft = (s->s0_fft_ny >= wy) ? s->s0_fft_ny : wy;
    int wx_fft = (s->s0_fft_nx >= wx) ? s->s0_fft_nx : wx;

    const bool reuse_s0_F = (!do_extra_ds2 && s->s0_F_valid_unpooled && s->d_s0_F.ptr != nullptr);
    if (!reuse_s0_F) {
        const float* d_in = (s->s0_ds_factor > 1) ? s->d_s0_ds.ptr : s->d_frames().ptr;
        const float* d_work = d_in;

        if (do_extra_ds2) {
            int wy2 = wy / 2;
            int wx2 = wx / 2;
            size_t tot2 = (size_t)N * wy2 * wx2;
            CUDA_CHECK(s->d_s0f_work.ensure(tot2));
            k_downsample_box<<<(int)((tot2 + 255) / 256), 256, 0, s->stream>>>(
                d_in, s->d_s0f_work.ptr, N, wy, wx, wy2, wx2, 2
            );
            CUDA_CHECK(cudaGetLastError());
            wy = wy2;
            wx = wx2;
            d_work = s->d_s0f_work.ptr;
        }
        wy_fft = s->s0_smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(wy) : wy;
        wx_fft = s->s0_smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(wx) : wx;

        int nfx_full = wx_fft / 2 + 1;
        size_t frame_pix_in = (size_t)wy * wx;
        size_t frame_pix = (size_t)wy_fft * wx_fft;
        size_t spec_pix = (size_t)wy_fft * nfx_full;
        size_t tot_pix = (size_t)N * frame_pix;

        // Frame means + Tukey(alpha=0.1) + batched R2C FFT
        CUDA_CHECK(s->d_frame_sums.ensure((size_t)N + 1));
        CUDA_CHECK(s->d_s1_means.ensure((size_t)N));
        CUDA_CHECK(cudaMemsetAsync(s->d_frame_sums.ptr, 0, (size_t)N * sizeof(double), s->stream));
        int bx = (int)std::min<size_t>(128, (frame_pix_in + 255) / 256);
        ngmc_res::k_frame_means_and_f0_stats<<<dim3(bx, N), 256, 0, s->stream>>>(
            d_work, s->d_frame_sums.ptr, s->d_frame_sums.ptr + N, N, frame_pix_in
        );
        CUDA_CHECK(cudaGetLastError());
        ngmc_res::k_finalize_frame_means<<<(N + 63) / 64, 64, 0, s->stream>>>(
            s->d_frame_sums.ptr, s->d_s1_means.ptr, N, frame_pix_in
        );
        CUDA_CHECK(cudaGetLastError());

        CUDA_CHECK(s->d_s0_win.ensure(tot_pix));
        if (wy_fft == wy && wx_fft == wx) {
            ngmc_res::k_s0_sub_mean_tukey<<<(int)((tot_pix + 255) / 256), 256, 0, s->stream>>>(
                d_work, s->d_s1_means.ptr, s->d_s0_win.ptr, N, wy, wx, 0.1f
            );
        } else {
            ngmc_res::k_s0_sub_mean_tukey_pad<<<(int)((tot_pix + 255) / 256), 256, 0, s->stream>>>(
                d_work, s->d_s1_means.ptr, s->d_s0_win.ptr, N, wy, wx, wy_fft, wx_fft, 0.1f
            );
        }
        CUDA_CHECK(cudaGetLastError());

        CUDA_CHECK(s->d_s0_F.ensure((size_t)N * spec_pix));
        cufftHandle plan_r2c = 0;
        CUFFT_CHECK(s->plans.get(wy_fft, wx_fft, N, CUFFT_R2C, s->stream, &plan_r2c));
        CUFFT_CHECK(cufftExecR2C(plan_r2c, s->d_s0_win.ptr, s->d_s0_F.ptr));
    }

    int nfx_full = wx_fft / 2 + 1;
    int n_k = nky * nkx;
    s->s0f_n_k = n_k;
    CUDA_CHECK(s->d_s0f_ky_idx.ensure((size_t)nky));
    CUDA_CHECK(s->d_s0f_kx_idx.ensure((size_t)nkx));
    CUDA_CHECK(s->d_s0f_F_crop.ensure((size_t)N * n_k));
    CUDA_CHECK(s->d_s0f_kx.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_ky.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_u.ensure((size_t)N * 2));
    CUDA_CHECK(s->d_s0f_S.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_N.ensure((size_t)n_k));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_ky_idx.ptr, h_ky_idx, (size_t)nky * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_kx_idx.ptr, h_kx_idx, (size_t)nkx * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_kx.ptr, h_kx_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_ky.ptr, h_ky_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_u.ptr, h_u_init, (size_t)N * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));

    size_t tot_crop = (size_t)N * n_k;
    k_crop_tile_spectra<<<(int)((tot_crop + 255) / 256), 256, 0, s->stream>>>(
        s->d_s0_F.ptr, s->d_s0f_ky_idx.ptr, s->d_s0f_kx_idx.ptr, s->d_s0f_F_crop.ptr,
        N, wy_fft, nfx_full, nky, nkx
    );
    CUDA_CHECK(cudaGetLastError());

    ngmc_res::k_s0_fine_init_power<<<(n_k + 255) / 256, 256, 0, s->stream>>>(
        s->d_s0f_F_crop.ptr, s->d_s0f_kx.ptr, s->d_s0f_ky.ptr, s->d_s0f_u.ptr,
        s->d_s0f_S.ptr, s->d_s0f_N.ptr, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(h_S_cross_out, s->d_s0f_S.ptr, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(h_N_pow_out, s->d_s0f_N.ptr, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    return 0;
}

int ngmc_session_stage0_fine_set_weights(
    void* vs,
    const double* h_W_eff,
    const float* h_W_kx,
    const float* h_W_ky
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || s->s0f_n_k <= 0) return -1;
    int n_k = s->s0f_n_k;
    int N = s->n_frames;
    CUDA_CHECK(s->d_s0f_W_eff.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_W_kx.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_W_ky.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_Z.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s0f_obj.ensure(1));
    CUDA_CHECK(s->d_s0f_grad.ensure((size_t)N * 2));
    CUDA_CHECK(s->h_s0f_bounce.ensure((size_t)N * 2 + 1));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_W_eff.ptr, h_W_eff, (size_t)n_k * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_W_kx.ptr, h_W_kx, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_W_ky.ptr, h_W_ky, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    return 0;
}

int ngmc_session_stage0_fine_eval(
    void* vs,
    const double* h_u,
    double* h_obj_out,
    double* h_grad_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || s->s0f_n_k <= 0) return -1;
    int N = s->n_frames;
    int n_k = s->s0f_n_k;

    std::memcpy(s->h_s0f_bounce.ptr, h_u, (size_t)N * 2 * sizeof(double));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s0f_u.ptr, s->h_s0f_bounce.ptr, (size_t)N * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_s0f_obj.ptr, 0, sizeof(double), s->stream));

    ngmc_res::k_s0_fine_build_Z<<<(n_k + 255) / 256, 256, 0, s->stream>>>(
        s->d_s0f_F_crop.ptr, s->d_s0f_kx.ptr, s->d_s0f_ky.ptr, s->d_s0f_W_eff.ptr,
        s->d_s0f_u.ptr, s->d_s0f_Z.ptr, s->d_s0f_obj.ptr, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    ngmc_res::k_s0_fine_grad<<<N, 256, 0, s->stream>>>(
        s->d_s0f_F_crop.ptr, s->d_s0f_kx.ptr, s->d_s0f_ky.ptr, s->d_s0f_W_kx.ptr, s->d_s0f_W_ky.ptr,
        s->d_s0f_u.ptr, s->d_s0f_Z.ptr, s->d_s0f_grad.ptr, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(s->h_s0f_bounce.ptr, s->d_s0f_obj.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->h_s0f_bounce.ptr + 1, s->d_s0f_grad.ptr, (size_t)N * 2 * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    *h_obj_out = s->h_s0f_bounce.ptr[0];
    std::memcpy(h_grad_out, s->h_s0f_bounce.ptr + 1, (size_t)N * 2 * sizeof(double));
    return 0;
}

// Stage 1: prepare 2x anti-aliased halfband FIR decimated frames on GPU
int ngmc_session_stage1_prepare_ds2(void* vs, int* h_H2_out, int* h_W2_out) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || s->n_frames <= 0 || s->H < 16 || s->W < 16) return -1;
    int N = s->n_frames, H = s->H, W = s->W;
    int H2 = H / 2, W2 = W / 2;
    size_t frame_pix_in = (size_t)H * W;
    size_t frame_pix_2 = (size_t)H2 * W2;
    int batch_b = std::min(N, 2); // <= 67 MB tmp, stays hot in L2 cache

    CUDA_CHECK(s->d_s1_ds2.ensure((size_t)N * frame_pix_2));
    CUDA_CHECK(s->d_s1_ds2_tmp.ensure((size_t)batch_b * H * W2));

    dim3 blk(32, 8);
    for (int off = 0; off < N; off += batch_b) {
        int b = std::min(batch_b, N - off);
        dim3 grd_x((W2 + 31) / 32, (H + 7) / 8, b);
        ngmc_res::k_decim2x_aa_x<<<grd_x, blk, 0, s->stream>>>(
            s->d_frames().ptr + (size_t)off * frame_pix_in,
            s->d_s1_ds2_tmp.ptr, b, H, W, W2
        );
        CUDA_CHECK(cudaGetLastError());
        dim3 grd_y((W2 + 31) / 32, (H2 + 7) / 8, b);
        ngmc_res::k_decim2x_aa_y<<<grd_y, blk, 0, s->stream>>>(
            s->d_s1_ds2_tmp.ptr,
            s->d_s1_ds2.ptr + (size_t)off * frame_pix_2, b, H, H2, W2
        );
        CUDA_CHECK(cudaGetLastError());
    }

    // Compute per-frame means and frame0_std of d_s1_ds2 (used by fixed-pattern removal)
    CUDA_CHECK(s->d_frame_sums.ensure((size_t)N + 1));
    CUDA_CHECK(s->d_s1_ds2_means.ensure((size_t)N));
    CUDA_CHECK(s->h_stat_f64.ensure(2));
    CUDA_CHECK(cudaMemsetAsync(s->d_frame_sums.ptr, 0, ((size_t)N + 1) * sizeof(double), s->stream));
    int bx = (int)std::min<size_t>(128, (frame_pix_2 + 255) / 256);
    ngmc_res::k_frame_means_and_f0_stats<<<dim3(bx, N), 256, 0, s->stream>>>(
        s->d_s1_ds2.ptr, s->d_frame_sums.ptr, s->d_frame_sums.ptr + N, N, frame_pix_2
    );
    CUDA_CHECK(cudaGetLastError());
    ngmc_res::k_finalize_frame_means<<<(N + 63) / 64, 64, 0, s->stream>>>(
        s->d_frame_sums.ptr, s->d_s1_ds2_means.ptr, N, frame_pix_2
    );
    CUDA_CHECK(cudaGetLastError());

    double h_f0[2] = {0.0, 0.0};
    CUDA_CHECK(cudaMemcpyAsync(&h_f0[0], s->d_frame_sums.ptr + 0, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(&h_f0[1], s->d_frame_sums.ptr + N, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    double m0 = h_f0[0] / (double)frame_pix_2;
    double var0 = fmax(0.0, h_f0[1] / (double)frame_pix_2 - m0 * m0);
    s->s1_ds2_f0_std = sqrt(var0) + 1e-12;
    s->s1_ds2_H = H2;
    s->s1_ds2_W = W2;
    s->has_s1_ds2 = true;
    if (h_H2_out) *h_H2_out = H2;
    if (h_W2_out) *h_W2_out = W2;
    return 0;
}

// Resident Stage 1 fixed pattern: supports full-res or 2x-decimated source, exact or smooth-padded FFT!
int ngmc_session_fixed_pattern_ex(
    void* vs,
    const double* h_shifts,
    float wiener_thresh,
    int use_ds2,
    int smooth_pad,
    float* h_b_map_or_null,
    double* h_rel_rms_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    if (use_ds2 && !s->has_s1_ds2) return -2;
    int n_frames = s->n_frames;
    int ny = use_ds2 ? s->s1_ds2_H : s->H;
    int nx = use_ds2 ? s->s1_ds2_W : s->W;
    const float* d_src = use_ds2 ? s->d_s1_ds2.ptr : s->d_frames().ptr;
    const float* d_means = use_ds2 ? s->d_s1_ds2_means.ptr : s->d_frame_means.ptr;
    double f0_std = use_ds2 ? s->s1_ds2_f0_std : s->frame0_std;

    int ny_fft = smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(ny) : ny;
    int nx_fft = smooth_pad ? ngmc_res::ngmc_next_smooth_235_even(nx) : nx;
    bool padded = (ny_fft != ny || nx_fft != nx);

    int nfx = nx_fft / 2 + 1;
    size_t frame_pix = (size_t)ny * nx;
    size_t fft_pix = (size_t)ny_fft * nx_fft;
    size_t spec_pix = (size_t)ny_fft * nfx;
    int batch_cap = std::min(n_frames, use_ds2 ? 24 : 12);

    CUDA_CHECK(s->d_fp_F.ensure((size_t)batch_cap * spec_pix));
    if (padded) {
        CUDA_CHECK(s->d_fp_buf.ensure((size_t)batch_cap * fft_pix));
    }
    CUDA_CHECK(s->d_fp_yd.ensure(spec_pix));
    CUDA_CHECK(s->d_fp_ya.ensure(spec_pix));
    CUDA_CHECK(s->d_fp_M.ensure(spec_pix));
    CUDA_CHECK(s->d_fp_P.ensure(spec_pix));
    CUDA_CHECK(s->d_fp_sh.ensure((size_t)n_frames * 2));
    CUDA_CHECK(s->d_fp_ex.ensure((size_t)batch_cap * nfx));
    CUDA_CHECK(s->d_fp_ey.ensure((size_t)batch_cap * ny_fft));
    CUDA_CHECK(s->d_bmap.ensure(frame_pix));
    CUDA_CHECK(s->d_stat_f64.ensure(1));
    CUDA_CHECK(s->h_stat_f64.ensure(1));

    CUDA_CHECK(cudaMemsetAsync(s->d_fp_yd.ptr, 0, spec_pix * sizeof(float2), s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_fp_ya.ptr, 0, spec_pix * sizeof(float2), s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_fp_M.ptr, 0, spec_pix * sizeof(float2), s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_fp_P.ptr, 0, spec_pix * sizeof(float), s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_fp_sh.ptr, h_shifts, (size_t)n_frames * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));

    cufftHandle plan_r2c = 0;
    CUFFT_CHECK(s->plans.get(ny_fft, nx_fft, batch_cap, CUFFT_R2C, s->stream, &plan_r2c));
    int max_dim = (ny_fft > nfx) ? ny_fft : nfx;

    for (int off = 0; off < n_frames; off += batch_cap) {
        int b = std::min(batch_cap, n_frames - off);
        cufftHandle cur_plan = plan_r2c;
        if (b < batch_cap) {
            CUFFT_CHECK(s->plans.get(ny_fft, nx_fft, b, CUFFT_R2C, s->stream, &cur_plan));
        }
        if (padded) {
            size_t tot_pad = (size_t)b * fft_pix;
            ngmc_res::k_fp_pad_sub_mean<<<(int)((tot_pad + 255) / 256), 256, 0, s->stream>>>(
                d_src + (size_t)off * frame_pix, d_means + off, s->d_fp_buf.ptr,
                b, ny, nx, ny_fft, nx_fft
            );
            CUDA_CHECK(cudaGetLastError());
            CUFFT_CHECK(cufftExecR2C(cur_plan, s->d_fp_buf.ptr, s->d_fp_F.ptr));
        } else {
            CUFFT_CHECK(cufftExecR2C(cur_plan, const_cast<float*>(d_src) + (size_t)off * frame_pix, s->d_fp_F.ptr));
        }
        dim3 grd_p((max_dim + 255) / 256, b);
        ngmc_res::k_fp_build_phase_1d<<<grd_p, 256, 0, s->stream>>>(
            s->d_fp_sh.ptr + off * 2, s->d_fp_ex.ptr, s->d_fp_ey.ptr, b, ny_fft, nx_fft, nfx
        );
        CUDA_CHECK(cudaGetLastError());
        ngmc_res::k_fp_accum_batch_sep<<<(int)((spec_pix + 255) / 256), 256, 0, s->stream>>>(
            s->d_fp_F.ptr, s->d_fp_ex.ptr, s->d_fp_ey.ptr,
            s->d_fp_yd.ptr, s->d_fp_ya.ptr, s->d_fp_P.ptr, s->d_fp_M.ptr,
            b, ny_fft, nfx
        );
        CUDA_CHECK(cudaGetLastError());
    }

    k_fp_solve_wiener<<<(int)((spec_pix + 255) / 256), 256, 0, s->stream>>>(
        s->d_fp_yd.ptr, s->d_fp_ya.ptr, s->d_fp_P.ptr, s->d_fp_M.ptr,
        s->d_fp_F.ptr, n_frames, spec_pix, wiener_thresh
    );
    CUDA_CHECK(cudaGetLastError());

    cufftHandle plan_c2r = 0;
    CUFFT_CHECK(s->plans.get(ny_fft, nx_fft, 1, CUFFT_C2R, s->stream, &plan_c2r));
    CUDA_CHECK(cudaMemsetAsync(s->d_stat_f64.ptr, 0, sizeof(double), s->stream));
    if (padded) {
        CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_fp_F.ptr, s->d_fp_buf.ptr));
        ngmc_res::k_fp_crop_scale_sumsq<<<256, 256, 0, s->stream>>>(
            s->d_fp_buf.ptr, s->d_bmap.ptr, 1.0f / (float)fft_pix, ny, nx, nx_fft, s->d_stat_f64.ptr
        );
    } else {
        CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_fp_F.ptr, s->d_bmap.ptr));
        ngmc_res::k_scale_and_sumsq<<<256, 256, 0, s->stream>>>(
            s->d_bmap.ptr, 1.0f / (float)frame_pix, frame_pix, s->d_stat_f64.ptr
        );
    }
    CUDA_CHECK(cudaGetLastError());
    s->has_resident_bmap = true;
    s->s1_bmap_is_ds2 = (use_ds2 != 0);

    CUDA_CHECK(cudaMemcpyAsync(s->h_stat_f64.ptr, s->d_stat_f64.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    if (h_b_map_or_null != nullptr) {
        CUDA_CHECK(cudaMemcpyAsync(h_b_map_or_null, s->d_bmap.ptr, frame_pix * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    }
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    if (h_rel_rms_out) {
        double rms = sqrt(s->h_stat_f64.ptr[0] / (double)frame_pix);
        *h_rel_rms_out = rms / f0_std;
    }
    return 0;
}

int ngmc_session_fixed_pattern_resident(
    void* vs,
    const double* h_shifts,
    float wiener_thresh,
    float* h_b_map_or_null,
    double* h_rel_rms_out
) {
    return ngmc_session_fixed_pattern_ex(vs, h_shifts, wiener_thresh, 0, 0, h_b_map_or_null, h_rel_rms_out);
}

int ngmc_session_fixed_pattern(
    void* vs, const double* h_shifts, const float* h_frame_means,
    float wiener_thresh, float* h_b_map
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    if (h_frame_means != nullptr) {
        CUDA_CHECK(s->d_frame_means.ensure((size_t)s->n_frames));
        CUDA_CHECK(cudaMemcpyAsync(s->d_frame_means.ptr, h_frame_means, (size_t)s->n_frames * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    }
    return ngmc_session_fixed_pattern_resident(vs, h_shifts, wiener_thresh, h_b_map, nullptr);
}

int ngmc_session_stage1_tiles_and_power_v2(
    void* vs,
    int use_ds2,
    int use_resident_bmap,
    const float* h_b_map_or_null,
    const int* h_y0s, const int* h_x0s, int n_tiles,
    int th, int tw, const float* h_win,
    const int* h_ky_idx, int nky, const int* h_kx_idx, int nkx,
    const float* h_kx_flat, const float* h_ky_flat,
    const float* h_dose_amp, const double* h_g_shifts,
    double* h_S_raw_out, double* h_P_raw_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    if (use_ds2 && !s->has_s1_ds2) return -2;
    int n_frames = s->n_frames;
    int H = use_ds2 ? s->s1_ds2_H : s->H;
    int W = use_ds2 ? s->s1_ds2_W : s->W;
    const float* d_src = use_ds2 ? s->d_s1_ds2.ptr : s->d_frames().ptr;
    int n_k = nky * nkx;
    s->n_tiles = n_tiles; s->nky = nky; s->nkx = nkx;
    s->s2_use_act = false;
    s->s2_n_k_act = n_k;

    CUDA_CHECK(s->d_F_tiles.ensure((size_t)n_tiles * n_frames * n_k));

    const float* d_bmap = nullptr;
    if (use_resident_bmap && s->has_resident_bmap && s->s1_bmap_is_ds2 == (use_ds2 != 0)) {
        d_bmap = s->d_bmap.ptr;
    } else if (h_b_map_or_null != nullptr) {
        CUDA_CHECK(s->d_bmap.ensure((size_t)H * W));
        CUDA_CHECK(cudaMemcpyAsync(s->d_bmap.ptr, h_b_map_or_null, (size_t)H * W * sizeof(float), cudaMemcpyHostToDevice, s->stream));
        d_bmap = s->d_bmap.ptr;
    }

    CUDA_CHECK(s->d_s1_y0.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s1_x0.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s1_win.ensure((size_t)th * tw));
    CUDA_CHECK(s->d_s1_ky_idx.ensure((size_t)nky));
    CUDA_CHECK(s->d_s1_kx_idx.ensure((size_t)nkx));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_y0.ptr, h_y0s, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_x0.ptr, h_x0s, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_win.ptr, h_win, (size_t)th * tw * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_ky_idx.ptr, h_ky_idx, (size_t)nky * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_kx_idx.ptr, h_kx_idx, (size_t)nkx * sizeof(int), cudaMemcpyHostToDevice, s->stream));

    int nfx_full = tw / 2 + 1;
    int max_cap = std::max(1, std::min(n_tiles, (int)(512000000ULL / ((size_t)n_frames * th * tw * sizeof(float) + 1))));
    max_cap = std::min(max_cap, use_ds2 ? 32 : 16);
    int batch_cap = max_cap;
    if (n_tiles > max_cap) {
        int lo = std::max(1, max_cap / 2);
        bool found_div = false;
        for (int d = max_cap; d >= lo; --d) {
            if (n_tiles % d == 0) {
                batch_cap = d;
                found_div = true;
                break;
            }
        }
        if (!found_div) {
            int best_b = max_cap;
            int best_waste = 1 << 30;
            for (int d = max_cap; d >= lo; --d) {
                int nb = (n_tiles + d - 1) / d;
                int waste = nb * d - n_tiles;
                if (waste < best_waste) {
                    best_waste = waste;
                    best_b = d;
                }
            }
            batch_cap = best_b;
        }
    }

    CUDA_CHECK(s->d_s1_bmap_means.ensure((size_t)batch_cap));
    CUDA_CHECK(s->d_s1_means.ensure((size_t)batch_cap * n_frames));
    CUDA_CHECK(s->d_s1_tiles.ensure((size_t)batch_cap * n_frames * th * tw));
    CUDA_CHECK(s->d_s1_F_full.ensure((size_t)batch_cap * n_frames * th * nfx_full));

    cufftHandle plan_full = 0;
    CUFFT_CHECK(s->plans.get(th, tw, batch_cap * n_frames, CUFFT_R2C, s->stream, &plan_full));

    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);
        int n_planes = b * n_frames;

        dim3 blk_m(32, 8);
        if (d_bmap != nullptr) {
            ngmc_res::k_bmap_tile_mean<<<b, blk_m, 0, s->stream>>>(
                d_bmap, s->d_s1_y0.ptr, s->d_s1_x0.ptr, s->d_s1_bmap_means.ptr,
                off, b, W, th, tw
            );
            CUDA_CHECK(cudaGetLastError());
        }
        ngmc_res::k_tile_mean_2d<<<n_planes, blk_m, 0, s->stream>>>(
            d_src, d_bmap ? s->d_s1_bmap_means.ptr : nullptr,
            s->d_s1_y0.ptr, s->d_s1_x0.ptr, s->d_s1_means.ptr,
            off, b, n_frames, H, W, th, tw
        );
        CUDA_CHECK(cudaGetLastError());

        dim3 blk_t(32, 8);
        if ((tw & 3) == 0) {
            dim3 grd_t(((tw / 4) + 31) / 32, (th + 7) / 8, n_planes);
            k_extract_windowed_tiles_fp_vec4<<<grd_t, blk_t, 0, s->stream>>>(
                d_src, d_bmap, s->d_s1_y0.ptr, s->d_s1_x0.ptr, s->d_s1_win.ptr,
                s->d_s1_means.ptr, s->d_s1_tiles.ptr, off, b, n_frames, H, W, th, tw
            );
        } else {
            dim3 grd_t((tw + 31) / 32, (th + 7) / 8, n_planes);
            k_extract_windowed_tiles_fp<<<grd_t, blk_t, 0, s->stream>>>(
                d_src, d_bmap, s->d_s1_y0.ptr, s->d_s1_x0.ptr, s->d_s1_win.ptr,
                s->d_s1_means.ptr, s->d_s1_tiles.ptr, off, b, n_frames, H, W, th, tw
            );
        }
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_full, s->d_s1_tiles.ptr, s->d_s1_F_full.ptr));

        size_t tot_crop = (size_t)n_planes * n_k;
        k_crop_tile_spectra<<<(int)((tot_crop + 255) / 256), 256, 0, s->stream>>>(
            s->d_s1_F_full.ptr, s->d_s1_ky_idx.ptr, s->d_s1_kx_idx.ptr,
            s->d_F_tiles.ptr + (size_t)off * n_frames * n_k,
            n_planes, th, nfx_full, nky, nkx
        );
        CUDA_CHECK(cudaGetLastError());
    }

    // Prepare Stage 2 resident buffers & compute S_raw, P_raw on GPU
    CUDA_CHECK(s->d_kx.ensure((size_t)n_k));
    CUDA_CHECK(s->d_ky.ensure((size_t)n_k));
    CUDA_CHECK(s->d_dose_amp.ensure((size_t)n_frames * n_k));
    CUDA_CHECK(s->d_W_eff.ensure((size_t)n_k));
    CUDA_CHECK(s->d_Z.ensure((size_t)n_tiles * n_k));
    CUDA_CHECK(s->d_u_wt.ensure((size_t)n_tiles * n_frames * 2));
    CUDA_CHECK(s->d_rho_wt.ensure((size_t)n_tiles * n_frames));
    CUDA_CHECK(s->d_obj_scalar.ensure(1));
    CUDA_CHECK(s->d_grad_u.ensure((size_t)n_tiles * n_frames * 2));
    CUDA_CHECK(s->d_scores_wt.ensure((size_t)n_tiles * n_frames));
    CUDA_CHECK(s->h_s2_u.ensure((size_t)n_tiles * n_frames * 2));
    CUDA_CHECK(s->h_s2_rho.ensure((size_t)n_tiles * n_frames));
    CUDA_CHECK(s->h_s2_out.ensure(1 + (size_t)n_tiles * n_frames * 3));

    CUDA_CHECK(cudaMemcpyAsync(s->d_kx.ptr, h_kx_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_ky.ptr, h_ky_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_dose_amp.ptr, h_dose_amp, (size_t)n_frames * n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));

    CUDA_CHECK(s->d_s1_gsh.ensure((size_t)n_frames * 2));
    CUDA_CHECK(s->d_s1_S.ensure((size_t)n_k));
    CUDA_CHECK(s->d_s1_P.ensure((size_t)n_k));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s1_gsh.ptr, h_g_shifts, (size_t)n_frames * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));

    k_stage1_cross_power<<<(n_k + 255) / 256, 256, 0, s->stream>>>(
        s->d_F_tiles.ptr, s->d_kx.ptr, s->d_ky.ptr, s->d_dose_amp.ptr,
        s->d_s1_gsh.ptr, s->d_s1_S.ptr, s->d_s1_P.ptr,
        n_tiles, n_frames, n_k
    );
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaMemcpyAsync(h_S_raw_out, s->d_s1_S.ptr, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(h_P_raw_out, s->d_s1_P.ptr, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    return 0;
}

int ngmc_session_stage1_tiles_and_power_ex(
    void* vs,
    int use_resident_bmap,
    const float* h_b_map_or_null,
    const int* h_y0s, const int* h_x0s, int n_tiles,
    int th, int tw, const float* h_win,
    const int* h_ky_idx, int nky, const int* h_kx_idx, int nkx,
    const float* h_kx_flat, const float* h_ky_flat,
    const float* h_dose_amp, const double* h_g_shifts,
    double* h_S_raw_out, double* h_P_raw_out
) {
    return ngmc_session_stage1_tiles_and_power_v2(
        vs, 0, use_resident_bmap, h_b_map_or_null,
        h_y0s, h_x0s, n_tiles, th, tw, h_win,
        h_ky_idx, nky, h_kx_idx, nkx,
        h_kx_flat, h_ky_flat, h_dose_amp, h_g_shifts,
        h_S_raw_out, h_P_raw_out
    );
}

int ngmc_session_stage1_tiles_and_power(
    void* vs,
    const float* h_b_map_or_null,
    const int* h_y0s, const int* h_x0s, int n_tiles,
    int th, int tw, const float* h_win,
    const int* h_ky_idx, int nky, const int* h_kx_idx, int nkx,
    const float* h_kx_flat, const float* h_ky_flat,
    const float* h_dose_amp, const double* h_g_shifts,
    double* h_S_raw_out, double* h_P_raw_out
) {
    return ngmc_session_stage1_tiles_and_power_ex(
        vs, 0, h_b_map_or_null,
        h_y0s, h_x0s, n_tiles, th, tw, h_win,
        h_ky_idx, nky, h_kx_idx, nkx,
        h_kx_flat, h_ky_flat, h_dose_amp, h_g_shifts,
        h_S_raw_out, h_P_raw_out
    );
}

int ngmc_session_set_weights(void* vs, const float* h_W_eff) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int n_k = s->nky * s->nkx;
    CUDA_CHECK(cudaMemcpyAsync(s->d_W_eff.ptr, h_W_eff, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice, s->stream));

    // Compact strictly positive W_eff frequencies (exact mathematical identity: 0*x == 0)
    std::vector<int> act;
    act.reserve((size_t)n_k);
    for (int k = 0; k < n_k; ++k) {
        if (h_W_eff[k] > 0.0f) act.push_back(k);
    }
    int n_act = (int)act.size();
    s->s2_n_k_act = n_act;
    if (n_act > 0 && n_act < (int)(0.85 * n_k)) {
        CUDA_CHECK(s->d_s2_act_idx.ensure((size_t)n_act));
        CUDA_CHECK(s->d_F_act.ensure((size_t)s->n_tiles * s->n_frames * n_act));
        CUDA_CHECK(s->d_kx_act.ensure((size_t)n_act));
        CUDA_CHECK(s->d_ky_act.ensure((size_t)n_act));
        CUDA_CHECK(s->d_da_act.ensure((size_t)s->n_frames * n_act));
        CUDA_CHECK(s->d_W_act.ensure((size_t)n_act));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s2_act_idx.ptr, act.data(), (size_t)n_act * sizeof(int), cudaMemcpyHostToDevice, s->stream));

        ngmc_res::k_compact_stage2_meta<<<(n_act + 255) / 256, 256, 0, s->stream>>>(
            s->d_kx.ptr, s->d_ky.ptr, s->d_dose_amp.ptr, s->d_W_eff.ptr,
            s->d_s2_act_idx.ptr,
            s->d_kx_act.ptr, s->d_ky_act.ptr, s->d_da_act.ptr, s->d_W_act.ptr,
            s->n_frames, n_k, n_act
        );
        CUDA_CHECK(cudaGetLastError());

        int n_planes = s->n_tiles * s->n_frames;
        size_t tot_act = (size_t)n_planes * n_act;
        ngmc_res::k_compact_stage2_F<<<(int)((tot_act + 255) / 256), 256, 0, s->stream>>>(
            s->d_F_tiles.ptr, s->d_s2_act_idx.ptr, s->d_F_act.ptr,
            n_planes, n_k, n_act
        );
        CUDA_CHECK(cudaGetLastError());
        s->s2_use_act = true;
    } else {
        s->s2_use_act = false;
    }
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    return 0;
}

int ngmc_session_stage2_eval(
    void* vs, const double* h_u_wt, const double* h_rho_wt,
    double* h_obj_out, double* h_grad_u_out, double* h_scores_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int W = s->n_tiles, N = s->n_frames;
    int n_k = s->s2_use_act ? s->s2_n_k_act : (s->nky * s->nkx);

    if (s->s2_n_k_act == 0) {
        *h_obj_out = 0.0;
        std::memset(h_grad_u_out, 0, (size_t)W * N * 2 * sizeof(double));
        std::memset(h_scores_out, 0, (size_t)W * N * sizeof(double));
        return 0;
    }

    const cufftComplex* d_F = s->s2_use_act ? s->d_F_act.ptr : s->d_F_tiles.ptr;
    const float* d_kx = s->s2_use_act ? s->d_kx_act.ptr : s->d_kx.ptr;
    const float* d_ky = s->s2_use_act ? s->d_ky_act.ptr : s->d_ky.ptr;
    const float* d_da = s->s2_use_act ? s->d_da_act.ptr : s->d_dose_amp.ptr;
    const float* d_We = s->s2_use_act ? s->d_W_act.ptr : s->d_W_eff.ptr;

    size_t wn = (size_t)W * N;
    std::memcpy(s->h_s2_u.ptr, h_u_wt, wn * 2 * sizeof(double));
    std::memcpy(s->h_s2_rho.ptr, h_rho_wt, wn * sizeof(double));

    CUDA_CHECK(cudaMemcpyAsync(s->d_u_wt.ptr, s->h_s2_u.ptr, wn * 2 * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_rho_wt.ptr, s->h_s2_rho.ptr, wn * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_obj_scalar.ptr, 0, sizeof(double), s->stream));

    dim3 grid_z((n_k + 255) / 256, W);
    ngmc_res::k_stage2_build_Z_fast<<<grid_z, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_obj_scalar.ptr, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    k_stage2_grad_scores<<<W * N, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_grad_u.ptr, s->d_scores_wt.ptr, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_out.ptr, s->d_obj_scalar.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_out.ptr + 1, s->d_grad_u.ptr, wn * 2 * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_out.ptr + 1 + wn * 2, s->d_scores_wt.ptr, wn * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    *h_obj_out = s->h_s2_out.ptr[0];
    std::memcpy(h_grad_u_out, s->h_s2_out.ptr + 1, wn * 2 * sizeof(double));
    std::memcpy(h_scores_out, s->h_s2_out.ptr + 1 + wn * 2, wn * sizeof(double));
    return 0;
}

int ngmc_session_stage2_set_basis(
    void* vs,
    const double* h_Q,
    const double* h_Psi,
    const double* h_Phi_s,
    int ng, int Ms, int Rt
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || ng <= 0 || Ms < 0 || Rt < 0) return -1;
    int N = s->n_frames, W = s->n_tiles;
    int P = 2 * (ng + Ms * Rt);
    s->s2_ng = ng;
    s->s2_Ms = Ms;
    s->s2_Rt = Rt;
    CUDA_CHECK(s->d_s2_Q.ensure((size_t)N * ng));
    if (Ms > 0 && Rt > 0) {
        CUDA_CHECK(s->d_s2_Psi.ensure((size_t)N * Rt));
        CUDA_CHECK(s->d_s2_Phi_s.ensure((size_t)W * Ms));
    }
    CUDA_CHECK(s->d_s2_theta.ensure((size_t)P));
    CUDA_CHECK(s->d_s2_grad_theta.ensure((size_t)P));
    CUDA_CHECK(s->h_s2_theta.ensure((size_t)P));
    CUDA_CHECK(s->h_s2_gt_out.ensure((size_t)P + 1));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s2_Q.ptr, h_Q, (size_t)N * ng * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    if (Ms > 0 && Rt > 0) {
        CUDA_CHECK(cudaMemcpyAsync(s->d_s2_Psi.ptr, h_Psi, (size_t)N * Rt * sizeof(double), cudaMemcpyHostToDevice, s->stream));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s2_Phi_s.ptr, h_Phi_s, (size_t)W * Ms * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    }
    return 0;
}

int ngmc_session_stage2_set_rho(void* vs, const double* h_rho_wt) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_rho_wt) return -1;
    size_t wn = (size_t)s->n_tiles * s->n_frames;
    std::memcpy(s->h_s2_rho.ptr, h_rho_wt, wn * sizeof(double));
    CUDA_CHECK(cudaMemcpyAsync(s->d_rho_wt.ptr, s->h_s2_rho.ptr, wn * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    return 0;
}

int ngmc_session_stage2_eval_theta(
    void* vs,
    const double* h_theta,
    int need_scores,
    double* h_obj_out,
    double* h_grad_theta_out,
    double* h_scores_out_or_null
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_theta || !h_obj_out || !h_grad_theta_out) return -1;
    int W = s->n_tiles, N = s->n_frames;
    int ng = s->s2_ng, Ms = s->s2_Ms, Rt = s->s2_Rt;
    int P = 2 * (ng + Ms * Rt);
    int n_k = s->s2_use_act ? s->s2_n_k_act : (s->nky * s->nkx);
    if (s->s2_n_k_act == 0) {
        *h_obj_out = 0.0;
        std::memset(h_grad_theta_out, 0, (size_t)P * sizeof(double));
        if (need_scores && h_scores_out_or_null) {
            std::memset(h_scores_out_or_null, 0, (size_t)W * N * sizeof(double));
        }
        return 0;
    }

    const cufftComplex* d_F = s->s2_use_act ? s->d_F_act.ptr : s->d_F_tiles.ptr;
    const float* d_kx = s->s2_use_act ? s->d_kx_act.ptr : s->d_kx.ptr;
    const float* d_ky = s->s2_use_act ? s->d_ky_act.ptr : s->d_ky.ptr;
    const float* d_da = s->s2_use_act ? s->d_da_act.ptr : s->d_dose_amp.ptr;
    const float* d_We = s->s2_use_act ? s->d_W_act.ptr : s->d_W_eff.ptr;

    size_t wn = (size_t)W * N;
    std::memcpy(s->h_s2_theta.ptr, h_theta, (size_t)P * sizeof(double));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s2_theta.ptr, s->h_s2_theta.ptr, (size_t)P * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_obj_scalar.ptr, 0, sizeof(double), s->stream));

    ngmc_res::k_stage2_eval_u_wt<<<(int)((wn + 127) / 128), 128, 0, s->stream>>>(
        s->d_s2_theta.ptr, s->d_s2_Q.ptr, s->d_s2_Psi.ptr, s->d_s2_Phi_s.ptr,
        s->d_u_wt.ptr, W, N, ng, Ms, Rt
    );
    CUDA_CHECK(cudaGetLastError());

    dim3 grid_z((n_k + 255) / 256, W);
    ngmc_res::k_stage2_build_Z_fast<<<grid_z, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_obj_scalar.ptr, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    ngmc_res::k_stage2_grad_fast<<<W * N, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_grad_u.ptr,
        need_scores ? s->d_scores_wt.ptr : nullptr,
        W, N, n_k, need_scores
    );
    CUDA_CHECK(cudaGetLastError());

    ngmc_res::k_stage2_proj_grad<<<P, 256, 0, s->stream>>>(
        s->d_grad_u.ptr, s->d_s2_Q.ptr, s->d_s2_Psi.ptr, s->d_s2_Phi_s.ptr,
        s->d_s2_grad_theta.ptr, W, N, ng, Ms, Rt
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_gt_out.ptr, s->d_obj_scalar.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_gt_out.ptr + 1, s->d_s2_grad_theta.ptr, (size_t)P * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    if (need_scores && h_scores_out_or_null) {
        CUDA_CHECK(cudaMemcpyAsync(s->h_s2_out.ptr, s->d_scores_wt.ptr, wn * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    }
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    *h_obj_out = s->h_s2_gt_out.ptr[0];
    std::memcpy(h_grad_theta_out, s->h_s2_gt_out.ptr + 1, (size_t)P * sizeof(double));
    if (need_scores && h_scores_out_or_null) {
        std::memcpy(h_scores_out_or_null, s->h_s2_out.ptr, wn * sizeof(double));
    }
    return 0;
}

int ngmc_session_stage2_eval_obj_theta(
    void* vs,
    const double* h_theta,
    double* h_obj_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_theta || !h_obj_out) return -1;
    int W = s->n_tiles, N = s->n_frames;
    int ng = s->s2_ng, Ms = s->s2_Ms, Rt = s->s2_Rt;
    int P = 2 * (ng + Ms * Rt);
    int n_k = s->s2_use_act ? s->s2_n_k_act : (s->nky * s->nkx);
    if (s->s2_n_k_act == 0) {
        *h_obj_out = 0.0;
        return 0;
    }

    const cufftComplex* d_F = s->s2_use_act ? s->d_F_act.ptr : s->d_F_tiles.ptr;
    const float* d_kx = s->s2_use_act ? s->d_kx_act.ptr : s->d_kx.ptr;
    const float* d_ky = s->s2_use_act ? s->d_ky_act.ptr : s->d_ky.ptr;
    const float* d_da = s->s2_use_act ? s->d_da_act.ptr : s->d_dose_amp.ptr;
    const float* d_We = s->s2_use_act ? s->d_W_act.ptr : s->d_W_eff.ptr;

    size_t wn = (size_t)W * N;
    std::memcpy(s->h_s2_theta.ptr, h_theta, (size_t)P * sizeof(double));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s2_theta.ptr, s->h_s2_theta.ptr, (size_t)P * sizeof(double), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemsetAsync(s->d_obj_scalar.ptr, 0, sizeof(double), s->stream));

    ngmc_res::k_stage2_eval_u_wt<<<(int)((wn + 127) / 128), 128, 0, s->stream>>>(
        s->d_s2_theta.ptr, s->d_s2_Q.ptr, s->d_s2_Psi.ptr, s->d_s2_Phi_s.ptr,
        s->d_u_wt.ptr, W, N, ng, Ms, Rt
    );
    CUDA_CHECK(cudaGetLastError());

    dim3 grid_z((n_k + 255) / 256, W);
    ngmc_res::k_stage2_build_Z_fast<<<grid_z, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_obj_scalar.ptr, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_gt_out.ptr, s->d_obj_scalar.ptr, sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    *h_obj_out = s->h_s2_gt_out.ptr[0];
    return 0;
}

int ngmc_session_stage2_finish_grad_theta(
    void* vs,
    int need_scores,
    double* h_grad_theta_out,
    double* h_scores_out_or_null
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_grad_theta_out) return -1;
    int W = s->n_tiles, N = s->n_frames;
    int ng = s->s2_ng, Ms = s->s2_Ms, Rt = s->s2_Rt;
    int P = 2 * (ng + Ms * Rt);
    int n_k = s->s2_use_act ? s->s2_n_k_act : (s->nky * s->nkx);
    if (s->s2_n_k_act == 0) {
        std::memset(h_grad_theta_out, 0, (size_t)P * sizeof(double));
        if (need_scores && h_scores_out_or_null) {
            std::memset(h_scores_out_or_null, 0, (size_t)W * N * sizeof(double));
        }
        return 0;
    }

    const cufftComplex* d_F = s->s2_use_act ? s->d_F_act.ptr : s->d_F_tiles.ptr;
    const float* d_kx = s->s2_use_act ? s->d_kx_act.ptr : s->d_kx.ptr;
    const float* d_ky = s->s2_use_act ? s->d_ky_act.ptr : s->d_ky.ptr;
    const float* d_da = s->s2_use_act ? s->d_da_act.ptr : s->d_dose_amp.ptr;
    const float* d_We = s->s2_use_act ? s->d_W_act.ptr : s->d_W_eff.ptr;
    size_t wn = (size_t)W * N;

    ngmc_res::k_stage2_grad_fast<<<W * N, 256, 0, s->stream>>>(
        d_F, d_kx, d_ky, d_da, d_We,
        s->d_u_wt.ptr, s->d_rho_wt.ptr, s->d_Z.ptr, s->d_grad_u.ptr,
        need_scores ? s->d_scores_wt.ptr : nullptr,
        W, N, n_k, need_scores
    );
    CUDA_CHECK(cudaGetLastError());

    ngmc_res::k_stage2_proj_grad<<<P, 256, 0, s->stream>>>(
        s->d_grad_u.ptr, s->d_s2_Q.ptr, s->d_s2_Psi.ptr, s->d_s2_Phi_s.ptr,
        s->d_s2_grad_theta.ptr, W, N, ng, Ms, Rt
    );
    CUDA_CHECK(cudaGetLastError());

    CUDA_CHECK(cudaMemcpyAsync(s->h_s2_gt_out.ptr + 1, s->d_s2_grad_theta.ptr, (size_t)P * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    if (need_scores && h_scores_out_or_null) {
        CUDA_CHECK(cudaMemcpyAsync(s->h_s2_out.ptr, s->d_scores_wt.ptr, wn * sizeof(double), cudaMemcpyDeviceToHost, s->stream));
    }
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    std::memcpy(h_grad_theta_out, s->h_s2_gt_out.ptr + 1, (size_t)P * sizeof(double));
    if (need_scores && h_scores_out_or_null) {
        std::memcpy(h_scores_out_or_null, s->h_s2_out.ptr, wn * sizeof(double));
    }
    return 0;
}

int ngmc_session_set_stage3_hdose(void* vs, const float* h_H_dose, int n_frames, int fft_size) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_H_dose || n_frames <= 0 || fft_size <= 0) return -1;
    int nfx = fft_size / 2 + 1;
    size_t plane = (size_t)fft_size * nfx;
    size_t elems = (size_t)n_frames * plane;
    CUDA_CHECK(s->d_s3_H_dose.ensure(elems));
    CUDA_CHECK(s->d_s3_H_norm.ensure(elems));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_H_dose.ptr, h_H_dose, elems * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    ngmc_res::k_stage3_build_hnorm<<<(int)((plane + 255) / 256), 256, 0, s->stream>>>(
        s->d_s3_H_dose.ptr, s->d_s3_H_norm.ptr, n_frames, plane
    );
    CUDA_CHECK(cudaGetLastError());
    s->s3_hdose_nf = n_frames;
    s->s3_hdose_fft = fft_size;
    return 0;
}

static int stage3_batch_cap(int n_tiles) {
    int cap = 32;
    if (const char* env = std::getenv("NGMC_S3_BATCH")) {
        int v = std::atoi(env);
        if (v >= 1 && v <= 128) return std::min(n_tiles, v);
    }
    if (n_tiles <= cap) return n_tiles;
    for (int d = cap; d >= 16; --d) {
        if (n_tiles % d == 0) return d;
    }
    int best_d = cap;
    int best_tot = ((n_tiles + cap - 1) / cap) * cap;
    for (int d = cap; d >= 20; --d) {
        int tot = ((n_tiles + d - 1) / d) * d;
        if (tot < best_tot) {
            best_tot = tot;
            best_d = d;
        }
    }
    return best_d;
}

static uint64_t hash_stage3_wsum_key(
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win, int hann_w
) {
    uint64_t h = 14695981039346656037ULL;
    auto mix = [&h](uint32_t v) {
        h ^= (uint64_t)v;
        h *= 1099511628211ULL;
    };
    for (int i = 0; i < n_tiles; ++i) {
        mix((uint32_t)h_c0y[i]);
        mix((uint32_t)h_c0x[i]);
    }
    const float* mid_row = h_syn_win + (size_t)(hann_w / 2) * hann_w;
    for (int i = 0; i < hann_w; ++i) {
        uint32_t bits = 0;
        std::memcpy(&bits, &mid_row[i], sizeof(bits));
        mix(bits);
    }
    return h;
}

int ngmc_session_stage3_set_output_mask(void* vs, int mask) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int m = mask & 3;
    s->s3_output_mask = (m != 0) ? m : 3;
    return 0;
}

int ngmc_session_stage3_reconstruct_ex(
    void* vs,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win,
    const float* h_H_dose_or_null, // NULL = reuse cached d_s3_H_dose
    const int* h_u_int, const float* h_u_frac, const float* h_vel, const float* h_cov3,
    int fft_size, int pad, int use_vel, int use_unc,
    float* h_out_nodw, float* h_out_dw,
    float* h_stats_nodw_or_null, float* h_stats_dw_or_null
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int n_frames = s->n_frames, H = s->H, W = s->W;
    int hann_w = fft_size - 2 * pad;
    int nfx = fft_size / 2 + 1;
    size_t img_pix = (size_t)H * W;
    size_t spec_pix = (size_t)fft_size * nfx;

    CUDA_CHECK(s->d_s3_c0y.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s3_c0x.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s3_syn.ensure((size_t)hann_w * hann_w));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_c0y.ptr, h_c0y, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_c0x.ptr, h_c0x, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_syn.ptr, h_syn_win, (size_t)hann_w * hann_w * sizeof(float), cudaMemcpyHostToDevice, s->stream));

    if (h_H_dose_or_null != nullptr) {
        CUDA_CHECK(s->d_s3_H_dose.ensure((size_t)n_frames * spec_pix));
        CUDA_CHECK(s->d_s3_H_norm.ensure((size_t)n_frames * spec_pix));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_H_dose.ptr, h_H_dose_or_null, (size_t)n_frames * spec_pix * sizeof(float), cudaMemcpyHostToDevice, s->stream));
        ngmc_res::k_stage3_build_hnorm<<<(int)((spec_pix + 255) / 256), 256, 0, s->stream>>>(
            s->d_s3_H_dose.ptr, s->d_s3_H_norm.ptr, n_frames, spec_pix
        );
        CUDA_CHECK(cudaGetLastError());
        s->s3_hdose_nf = n_frames;
        s->s3_hdose_fft = fft_size;
    } else if (s->s3_hdose_nf != n_frames || s->s3_hdose_fft != fft_size) {
        return -3;
    }

    const int out_mask = (s->s3_output_mask & 3) ? (s->s3_output_mask & 3) : 3;
    const bool want_nodw = (out_mask & 1) != 0 && h_out_nodw != nullptr;
    const bool want_dw = (out_mask & 2) != 0 && h_out_dw != nullptr;

    const uint64_t wsum_hash = hash_stage3_wsum_key(h_c0y, h_c0x, n_tiles, h_syn_win, hann_w);
    bool wsum_cached = (
        s->s3_wsum_H == H && s->s3_wsum_W == W &&
        s->s3_wsum_fft == fft_size && s->s3_wsum_pad == pad &&
        s->s3_wsum_ntiles == n_tiles && s->s3_wsum_hash == wsum_hash &&
        s->d_s3_wsum.ptr != nullptr
    );
    if (want_nodw) {
        CUDA_CHECK(s->d_s3_out_nodw.ensure(img_pix));
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_out_nodw.ptr, 0, img_pix * sizeof(float), s->stream));
    }
    if (want_dw) {
        CUDA_CHECK(s->d_s3_out_dw.ensure(img_pix));
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_out_dw.ptr, 0, img_pix * sizeof(float), s->stream));
    }
    CUDA_CHECK(s->d_s3_wsum.ensure(img_pix));
    if (!wsum_cached) {
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_wsum.ptr, 0, img_pix * sizeof(float), s->stream));
    }

    int batch_cap = stage3_batch_cap(n_tiles);
    CUDA_CHECK(s->d_s3_stack.ensure((size_t)batch_cap * n_frames * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_F_stack.ensure((size_t)batch_cap * n_frames * spec_pix));
    CUDA_CHECK(s->d_s3_F_nodw.ensure((size_t)batch_cap * spec_pix));
    CUDA_CHECK(s->d_s3_F_dw.ensure((size_t)batch_cap * spec_pix));
    CUDA_CHECK(s->d_s3_t_nodw.ensure((size_t)batch_cap * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_t_dw.ensure((size_t)batch_cap * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_mx.ensure((size_t)batch_cap * n_frames * nfx));
    CUDA_CHECK(s->d_s3_my.ensure((size_t)batch_cap * n_frames * fft_size));
    CUDA_CHECK(s->d_s3_uint.ensure((size_t)n_tiles * n_frames * 2));
    CUDA_CHECK(s->d_s3_ufrac.ensure((size_t)n_tiles * n_frames * 2));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_uint.ptr, h_u_int, (size_t)n_tiles * n_frames * 2 * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_ufrac.ptr, h_u_frac, (size_t)n_tiles * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    if (use_vel && h_vel != nullptr) {
        CUDA_CHECK(s->d_s3_vel.ensure((size_t)n_tiles * n_frames * 2));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_vel.ptr, h_vel, (size_t)n_tiles * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    }
    if (use_unc && h_cov3 != nullptr) {
        CUDA_CHECK(s->d_s3_cov3.ensure((size_t)n_tiles * n_frames * 3));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_cov3.ptr, h_cov3, (size_t)n_tiles * n_frames * 3 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    }

    cufftHandle plan_r2c = 0, plan_c2r = 0;
    CUFFT_CHECK(s->plans.get(fft_size, fft_size, batch_cap * n_frames, CUFFT_R2C, s->stream, &plan_r2c));
    CUFFT_CHECK(s->plans.get(fft_size, fft_size, batch_cap, CUFFT_C2R, s->stream, &plan_c2r));

    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);

        dim3 blk_ext(32, 8);
        dim3 grd_ext((fft_size + 31) / 32, (fft_size + 7) / 8, b * n_frames);
        k_stage3_extract_tiles<<<grd_ext, blk_ext, 0, s->stream>>>(
            s->d_frames().ptr, s->d_s3_c0y.ptr, s->d_s3_c0x.ptr,
            s->d_s3_uint.ptr + (size_t)off * n_frames * 2,
            s->d_s3_stack.ptr, off, b, n_frames, H, W, fft_size, pad
        );
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_r2c, s->d_s3_stack.ptr, s->d_s3_F_stack.ptr));

        if (!use_vel && !use_unc) {
            dim3 grd_p((fft_size + 255) / 256, b * n_frames);
            ngmc_res::k_stage3_build_phase_1d<<<grd_p, 256, 0, s->stream>>>(
                s->d_s3_ufrac.ptr + (size_t)off * n_frames * 2,
                s->d_s3_mx.ptr, s->d_s3_my.ptr,
                b * n_frames, fft_size, nfx
            );
            CUDA_CHECK(cudaGetLastError());
            dim3 grd_c((nfx + 255) / 256, fft_size, b);
            ngmc_res::k_stage3_combine_fourier_sep_pure<<<grd_c, 256, 0, s->stream>>>(
                s->d_s3_F_stack.ptr, s->d_s3_H_norm.ptr,
                s->d_s3_mx.ptr, s->d_s3_my.ptr,
                s->d_s3_F_nodw.ptr, s->d_s3_F_dw.ptr,
                b, n_frames, fft_size, nfx
            );
        } else {
            size_t tot_spec = (size_t)b * spec_pix;
            ngmc_res::k_stage3_combine_fourier_fast<<<(int)((tot_spec + 255) / 256), 256, 0, s->stream>>>(
                s->d_s3_F_stack.ptr, s->d_s3_H_dose.ptr,
                s->d_s3_ufrac.ptr + (size_t)off * n_frames * 2,
                s->d_s3_vel.ptr + (size_t)off * n_frames * 2,
                s->d_s3_cov3.ptr + (size_t)off * n_frames * 3,
                s->d_s3_F_nodw.ptr, s->d_s3_F_dw.ptr,
                b, n_frames, fft_size, nfx, use_vel, use_unc
            );
        }
        CUDA_CHECK(cudaGetLastError());

        if (want_nodw) {
            CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_s3_F_nodw.ptr, s->d_s3_t_nodw.ptr));
        }
        if (want_dw) {
            CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_s3_F_dw.ptr, s->d_s3_t_dw.ptr));
        }

        size_t tot_core = (size_t)b * hann_w * hann_w;
        k_stage3_overlap_add<<<(int)((tot_core + 255) / 256), 256, 0, s->stream>>>(
            s->d_s3_t_nodw.ptr, s->d_s3_t_dw.ptr, s->d_s3_c0y.ptr, s->d_s3_c0x.ptr,
            s->d_s3_syn.ptr,
            want_nodw ? s->d_s3_out_nodw.ptr : nullptr,
            want_dw ? s->d_s3_out_dw.ptr : nullptr,
            wsum_cached ? nullptr : s->d_s3_wsum.ptr,
            off, b, H, W, fft_size, pad, hann_w
        );
        CUDA_CHECK(cudaGetLastError());
    }
    if (!wsum_cached) {
        s->s3_wsum_H = H;
        s->s3_wsum_W = W;
        s->s3_wsum_fft = fft_size;
        s->s3_wsum_pad = pad;
        s->s3_wsum_ntiles = n_tiles;
        s->s3_wsum_hash = wsum_hash;
    }

    k_divide_by_weight<<<(int)((img_pix + 255) / 256), 256, 0, s->stream>>>(
        want_nodw ? s->d_s3_out_nodw.ptr : nullptr,
        want_dw ? s->d_s3_out_dw.ptr : nullptr,
        s->d_s3_wsum.ptr, img_pix
    );
    CUDA_CHECK(cudaGetLastError());

    if (h_stats_nodw_or_null || h_stats_dw_or_null) {
        CUDA_CHECK(s->d_s3_mm.ensure(6));
        CUDA_CHECK(s->d_s3_sv.ensure(9));
        CUDA_CHECK(s->h_s3_mm.ensure(6));
        CUDA_CHECK(s->h_s3_sv.ensure(9));
        if (want_nodw && h_stats_nodw_or_null) {
            if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_out_nodw.ptr, img_pix,
                    s->d_s3_mm.ptr + 0, s->d_s3_sv.ptr + 0,
                    s->h_s3_mm.ptr + 0, s->h_s3_sv.ptr + 0, s->stream) != 0)
                return -5;
        }
        if (want_dw && h_stats_dw_or_null) {
            if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_out_dw.ptr, img_pix,
                    s->d_s3_mm.ptr + 2, s->d_s3_sv.ptr + 3,
                    s->h_s3_mm.ptr + 2, s->h_s3_sv.ptr + 3, s->stream) != 0)
                return -6;
        }
    }

    if (want_nodw) {
        CUDA_CHECK(cudaMemcpyAsync(h_out_nodw, s->d_s3_out_nodw.ptr, img_pix * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    }
    if (want_dw) {
        CUDA_CHECK(cudaMemcpyAsync(h_out_dw, s->d_s3_out_dw.ptr, img_pix * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    }
    CUDA_CHECK(cudaStreamSynchronize(s->stream));

    if (want_nodw && h_stats_nodw_or_null) {
        ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 0, s->h_s3_sv.ptr + 0, h_stats_nodw_or_null);
    }
    if (want_dw && h_stats_dw_or_null) {
        ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 2, s->h_s3_sv.ptr + 3, h_stats_dw_or_null);
    }
    return 0;
}

int ngmc_session_stage3_wait_d2h(
    void* vs,
    float* h_stats_nodw,
    float* h_stats_dw,
    float* h_stats_cov
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int rc = wait_stage3_d2h_internal(s);
    if (rc == 0) {
        if (h_stats_nodw) std::memcpy(h_stats_nodw, s->d2h_stats_nodw, 4 * sizeof(float));
        if (h_stats_dw)   std::memcpy(h_stats_dw,   s->d2h_stats_dw,   4 * sizeof(float));
        if (h_stats_cov)  std::memcpy(h_stats_cov,  s->d2h_stats_cov,  4 * sizeof(float));
    }
    return rc;
}

int ngmc_session_stage3_reconstruct_pinned_ex(
    void* vs,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win,
    const float* h_H_dose_or_null,
    const int* h_u_int, const float* h_u_frac, const float* h_vel, const float* h_cov3,
    int fft_size, int pad, int use_vel, int use_unc,
    const float* h_u_grid, int gy, int gx, int my, int mx,
    int async_d2h,
    float** out_nodw_ptr, float** out_dw_ptr, float** out_cov_ptr,
    float* h_stats_nodw, float* h_stats_dw, float* h_stats_cov
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !out_nodw_ptr || !out_dw_ptr || !out_cov_ptr) return -1;
    if (wait_stage3_d2h_internal(s) != 0) return -21;
    int n_frames = s->n_frames, H = s->H, W = s->W;
    int hann_w = fft_size - 2 * pad;
    int nfx = fft_size / 2 + 1;
    size_t img_pix = (size_t)H * W;
    size_t spec_pix = (size_t)fft_size * nfx;

    int ring = s->s3_ring_idx;
    s->s3_ring_idx = (s->s3_ring_idx + 1) & 3;
    if (!s->h_s3_out_ring[ring].ensure(img_pix * 3)) return -11;
    float* p_nodw = s->h_s3_out_ring[ring].ptr;
    float* p_dw   = p_nodw + img_pix;
    float* p_cov  = p_dw + img_pix;

    CUDA_CHECK(s->d_s3_c0y.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s3_c0x.ensure((size_t)n_tiles));
    CUDA_CHECK(s->d_s3_syn.ensure((size_t)hann_w * hann_w));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_c0y.ptr, h_c0y, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_c0x.ptr, h_c0x, (size_t)n_tiles * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_syn.ptr, h_syn_win, (size_t)hann_w * hann_w * sizeof(float), cudaMemcpyHostToDevice, s->stream));

    if (h_H_dose_or_null != nullptr) {
        CUDA_CHECK(s->d_s3_H_dose.ensure((size_t)n_frames * spec_pix));
        CUDA_CHECK(s->d_s3_H_norm.ensure((size_t)n_frames * spec_pix));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_H_dose.ptr, h_H_dose_or_null, (size_t)n_frames * spec_pix * sizeof(float), cudaMemcpyHostToDevice, s->stream));
        ngmc_res::k_stage3_build_hnorm<<<(int)((spec_pix + 255) / 256), 256, 0, s->stream>>>(
            s->d_s3_H_dose.ptr, s->d_s3_H_norm.ptr, n_frames, spec_pix
        );
        CUDA_CHECK(cudaGetLastError());
        s->s3_hdose_nf = n_frames;
        s->s3_hdose_fft = fft_size;
    } else if (s->s3_hdose_nf != n_frames || s->s3_hdose_fft != fft_size) {
        return -3;
    }

    const int out_mask = (s->s3_output_mask & 3) ? (s->s3_output_mask & 3) : 3;
    const bool want_nodw = (out_mask & 1) != 0;
    const bool want_dw = (out_mask & 2) != 0;

    const uint64_t wsum_hash = hash_stage3_wsum_key(h_c0y, h_c0x, n_tiles, h_syn_win, hann_w);
    bool wsum_cached = (
        s->s3_wsum_H == H && s->s3_wsum_W == W &&
        s->s3_wsum_fft == fft_size && s->s3_wsum_pad == pad &&
        s->s3_wsum_ntiles == n_tiles && s->s3_wsum_hash == wsum_hash &&
        s->d_s3_wsum.ptr != nullptr
    );
    if (want_nodw) {
        CUDA_CHECK(s->d_s3_out_nodw.ensure(img_pix));
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_out_nodw.ptr, 0, img_pix * sizeof(float), s->stream));
    }
    if (want_dw) {
        CUDA_CHECK(s->d_s3_out_dw.ensure(img_pix));
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_out_dw.ptr, 0, img_pix * sizeof(float), s->stream));
    }
    CUDA_CHECK(s->d_s3_wsum.ensure(img_pix));
    if (!wsum_cached) {
        CUDA_CHECK(cudaMemsetAsync(s->d_s3_wsum.ptr, 0, img_pix * sizeof(float), s->stream));
    }

    int batch_cap = stage3_batch_cap(n_tiles);
    CUDA_CHECK(s->d_s3_stack.ensure((size_t)batch_cap * n_frames * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_F_stack.ensure((size_t)batch_cap * n_frames * spec_pix));
    CUDA_CHECK(s->d_s3_F_nodw.ensure((size_t)batch_cap * spec_pix));
    CUDA_CHECK(s->d_s3_F_dw.ensure((size_t)batch_cap * spec_pix));
    CUDA_CHECK(s->d_s3_t_nodw.ensure((size_t)batch_cap * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_t_dw.ensure((size_t)batch_cap * fft_size * fft_size));
    CUDA_CHECK(s->d_s3_mx.ensure((size_t)batch_cap * n_frames * nfx));
    CUDA_CHECK(s->d_s3_my.ensure((size_t)batch_cap * n_frames * fft_size));
    CUDA_CHECK(s->d_s3_uint.ensure((size_t)n_tiles * n_frames * 2));
    CUDA_CHECK(s->d_s3_ufrac.ensure((size_t)n_tiles * n_frames * 2));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_uint.ptr, h_u_int, (size_t)n_tiles * n_frames * 2 * sizeof(int), cudaMemcpyHostToDevice, s->stream));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_ufrac.ptr, h_u_frac, (size_t)n_tiles * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    if (use_vel && h_vel != nullptr) {
        CUDA_CHECK(s->d_s3_vel.ensure((size_t)n_tiles * n_frames * 2));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_vel.ptr, h_vel, (size_t)n_tiles * n_frames * 2 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    }
    if (use_unc && h_cov3 != nullptr) {
        CUDA_CHECK(s->d_s3_cov3.ensure((size_t)n_tiles * n_frames * 3));
        CUDA_CHECK(cudaMemcpyAsync(s->d_s3_cov3.ptr, h_cov3, (size_t)n_tiles * n_frames * 3 * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    }

    cufftHandle plan_r2c = 0, plan_c2r = 0;
    CUFFT_CHECK(s->plans.get(fft_size, fft_size, batch_cap * n_frames, CUFFT_R2C, s->stream, &plan_r2c));
    CUFFT_CHECK(s->plans.get(fft_size, fft_size, batch_cap, CUFFT_C2R, s->stream, &plan_c2r));

    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);

        dim3 blk_ext(32, 8);
        if ((fft_size & 3) == 0) {
            dim3 grd_ext(((fft_size / 4) + 31) / 32, (fft_size + 7) / 8, b * n_frames);
            k_stage3_extract_tiles_vec4<<<grd_ext, blk_ext, 0, s->stream>>>(
                s->d_frames().ptr, s->d_s3_c0y.ptr, s->d_s3_c0x.ptr,
                s->d_s3_uint.ptr + (size_t)off * n_frames * 2,
                s->d_s3_stack.ptr, off, b, n_frames, H, W, fft_size, pad
            );
        } else {
            dim3 grd_ext((fft_size + 31) / 32, (fft_size + 7) / 8, b * n_frames);
            k_stage3_extract_tiles<<<grd_ext, blk_ext, 0, s->stream>>>(
                s->d_frames().ptr, s->d_s3_c0y.ptr, s->d_s3_c0x.ptr,
                s->d_s3_uint.ptr + (size_t)off * n_frames * 2,
                s->d_s3_stack.ptr, off, b, n_frames, H, W, fft_size, pad
            );
        }
        CUDA_CHECK(cudaGetLastError());

        CUFFT_CHECK(cufftExecR2C(plan_r2c, s->d_s3_stack.ptr, s->d_s3_F_stack.ptr));

        if (!use_vel && !use_unc) {
            dim3 grd_p((fft_size + 255) / 256, b * n_frames);
            ngmc_res::k_stage3_build_phase_1d<<<grd_p, 256, 0, s->stream>>>(
                s->d_s3_ufrac.ptr + (size_t)off * n_frames * 2,
                s->d_s3_mx.ptr, s->d_s3_my.ptr,
                b * n_frames, fft_size, nfx
            );
            CUDA_CHECK(cudaGetLastError());
            dim3 grd_c((nfx + 255) / 256, fft_size, b);
            ngmc_res::k_stage3_combine_fourier_sep_pure<<<grd_c, 256, 0, s->stream>>>(
                s->d_s3_F_stack.ptr, s->d_s3_H_norm.ptr,
                s->d_s3_mx.ptr, s->d_s3_my.ptr,
                s->d_s3_F_nodw.ptr, s->d_s3_F_dw.ptr,
                b, n_frames, fft_size, nfx
            );
        } else {
            size_t tot_spec = (size_t)b * spec_pix;
            ngmc_res::k_stage3_combine_fourier_fast<<<(int)((tot_spec + 255) / 256), 256, 0, s->stream>>>(
                s->d_s3_F_stack.ptr, s->d_s3_H_dose.ptr,
                s->d_s3_ufrac.ptr + (size_t)off * n_frames * 2,
                s->d_s3_vel.ptr + (size_t)off * n_frames * 2,
                s->d_s3_cov3.ptr + (size_t)off * n_frames * 3,
                s->d_s3_F_nodw.ptr, s->d_s3_F_dw.ptr,
                b, n_frames, fft_size, nfx, use_vel, use_unc
            );
        }
        CUDA_CHECK(cudaGetLastError());

        if (want_nodw) {
            CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_s3_F_nodw.ptr, s->d_s3_t_nodw.ptr));
        }
        if (want_dw) {
            CUFFT_CHECK(cufftExecC2R(plan_c2r, s->d_s3_F_dw.ptr, s->d_s3_t_dw.ptr));
        }

        size_t tot_core = (size_t)b * hann_w * hann_w;
        k_stage3_overlap_add<<<(int)((tot_core + 255) / 256), 256, 0, s->stream>>>(
            s->d_s3_t_nodw.ptr, s->d_s3_t_dw.ptr, s->d_s3_c0y.ptr, s->d_s3_c0x.ptr,
            s->d_s3_syn.ptr,
            want_nodw ? s->d_s3_out_nodw.ptr : nullptr,
            want_dw ? s->d_s3_out_dw.ptr : nullptr,
            wsum_cached ? nullptr : s->d_s3_wsum.ptr,
            off, b, H, W, fft_size, pad, hann_w
        );
        CUDA_CHECK(cudaGetLastError());
    }
    if (!wsum_cached) {
        s->s3_wsum_H = H;
        s->s3_wsum_W = W;
        s->s3_wsum_fft = fft_size;
        s->s3_wsum_pad = pad;
        s->s3_wsum_ntiles = n_tiles;
        s->s3_wsum_hash = wsum_hash;
    }

    k_divide_by_weight<<<(int)((img_pix + 255) / 256), 256, 0, s->stream>>>(
        want_nodw ? s->d_s3_out_nodw.ptr : nullptr,
        want_dw ? s->d_s3_out_dw.ptr : nullptr,
        s->d_s3_wsum.ptr, img_pix
    );
    CUDA_CHECK(cudaGetLastError());

    // Coverage mask in same stream
    size_t g_elems = (size_t)n_frames * gy * gx * 2;
    CUDA_CHECK(s->d_s3_ugrid.ensure(g_elems));
    CUDA_CHECK(s->d_s3_cov_mask.ensure(img_pix));
    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_ugrid.ptr, h_u_grid, g_elems * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    ngmc_res::k_coverage_mask_f32<<<(int)((img_pix + 255) / 256), 256, 0, s->stream>>>(
        s->d_s3_ugrid.ptr, s->d_s3_cov_mask.ptr, n_frames, H, W, gy, gx, my, mx
    );
    CUDA_CHECK(cudaGetLastError());

    // Enqueue requested GPU stats reductions
    CUDA_CHECK(s->d_s3_mm.ensure(6));
    CUDA_CHECK(s->d_s3_sv.ensure(9));
    CUDA_CHECK(s->h_s3_mm.ensure(6));
    CUDA_CHECK(s->h_s3_sv.ensure(9));
    if (want_nodw) {
        if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_out_nodw.ptr, img_pix,
                s->d_s3_mm.ptr + 0, s->d_s3_sv.ptr + 0, s->h_s3_mm.ptr + 0, s->h_s3_sv.ptr + 0, s->stream) != 0)
            return -5;
    }
    if (want_dw) {
        if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_out_dw.ptr, img_pix,
                s->d_s3_mm.ptr + 2, s->d_s3_sv.ptr + 3, s->h_s3_mm.ptr + 2, s->h_s3_sv.ptr + 3, s->stream) != 0)
            return -6;
    }
    if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_cov_mask.ptr, img_pix,
            s->d_s3_mm.ptr + 4, s->d_s3_sv.ptr + 6, s->h_s3_mm.ptr + 4, s->h_s3_sv.ptr + 6, s->stream) != 0)
        return -7;

    *out_nodw_ptr = want_nodw ? p_nodw : nullptr;
    *out_dw_ptr   = want_dw ? p_dw : nullptr;
    *out_cov_ptr  = p_cov;

    if (async_d2h) {
        CUDA_CHECK(cudaEventRecord(s->s3_compute_done_ev, s->stream));
        s->s3_ev_recorded = true;
        {
            std::lock_guard<std::mutex> lk(s->d2h_m);
            if (!s->d2h_thread.joinable()) s->d2h_thread = std::thread(d2h_worker_loop, s);
            s->d2h_p_nodw = p_nodw;
            s->d2h_p_dw   = p_dw;
            s->d2h_p_cov  = p_cov;
            s->d2h_img_pix = img_pix;
            s->d2h_output_mask = out_mask;
            s->d2h_rc = 0;
            s->d2h_busy = true;
        }
        s->d2h_cv.notify_one();
        return 0;
    }

    if (want_nodw && chunked_d2h_copy(s, p_nodw, s->d_s3_out_nodw.ptr, img_pix * sizeof(float)) != 0) return -8;
    if (want_dw && chunked_d2h_copy(s, p_dw,   s->d_s3_out_dw.ptr,   img_pix * sizeof(float)) != 0) return -9;
    if (chunked_d2h_copy(s, p_cov,  s->d_s3_cov_mask.ptr, img_pix * sizeof(float)) != 0) return -10;

    if (want_nodw && h_stats_nodw) ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 0, s->h_s3_sv.ptr + 0, h_stats_nodw);
    if (want_dw && h_stats_dw)   ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 2, s->h_s3_sv.ptr + 3, h_stats_dw);
    if (h_stats_cov)  ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 4, s->h_s3_sv.ptr + 6, h_stats_cov);
    return 0;
}

int ngmc_session_stage3_reconstruct_pinned(
    void* vs,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win,
    const float* h_H_dose_or_null,
    const int* h_u_int, const float* h_u_frac, const float* h_vel, const float* h_cov3,
    int fft_size, int pad, int use_vel, int use_unc,
    const float* h_u_grid, int gy, int gx, int my, int mx,
    float** out_nodw_ptr, float** out_dw_ptr, float** out_cov_ptr,
    float* h_stats_nodw, float* h_stats_dw, float* h_stats_cov
) {
    return ngmc_session_stage3_reconstruct_pinned_ex(
        vs, h_c0y, h_c0x, n_tiles, h_syn_win, h_H_dose_or_null,
        h_u_int, h_u_frac, h_vel, h_cov3, fft_size, pad, use_vel, use_unc,
        h_u_grid, gy, gx, my, mx, 0,
        out_nodw_ptr, out_dw_ptr, out_cov_ptr,
        h_stats_nodw, h_stats_dw, h_stats_cov
    );
}

int ngmc_session_stage3_reconstruct(
    void* vs,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win, const float* h_H_dose,
    const int* h_u_int, const float* h_u_frac, const float* h_vel, const float* h_cov3,
    int fft_size, int pad, int use_vel, int use_unc,
    float* h_out_nodw, float* h_out_dw
) {
    return ngmc_session_stage3_reconstruct_ex(
        vs, h_c0y, h_c0x, n_tiles, h_syn_win, h_H_dose,
        h_u_int, h_u_frac, h_vel, h_cov3,
        fft_size, pad, use_vel, use_unc,
        h_out_nodw, h_out_dw, nullptr, nullptr
    );
}

int ngmc_session_coverage_mask(
    void* vs,
    const float* h_u_grid, // (N, gy, gx, 2)
    int gy, int gx,
    int my, int mx,
    float* h_cov_out,
    float* h_stats4_or_null
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s || !h_u_grid || !h_cov_out) return -1;
    int N = s->n_frames, H = s->H, W = s->W;
    size_t img_pix = (size_t)H * W;
    size_t g_elems = (size_t)N * gy * gx * 2;
    CUDA_CHECK(s->d_s3_ugrid.ensure(g_elems));
    CUDA_CHECK(s->d_s3_cov_mask.ensure(img_pix));

    CUDA_CHECK(cudaMemcpyAsync(s->d_s3_ugrid.ptr, h_u_grid, g_elems * sizeof(float), cudaMemcpyHostToDevice, s->stream));
    ngmc_res::k_coverage_mask_f32<<<(int)((img_pix + 255) / 256), 256, 0, s->stream>>>(
        s->d_s3_ugrid.ptr, s->d_s3_cov_mask.ptr, N, H, W, gy, gx, my, mx
    );
    CUDA_CHECK(cudaGetLastError());

    if (h_stats4_or_null) {
        CUDA_CHECK(s->d_s3_mm.ensure(6));
        CUDA_CHECK(s->d_s3_sv.ensure(9));
        CUDA_CHECK(s->h_s3_mm.ensure(6));
        CUDA_CHECK(s->h_s3_sv.ensure(9));
        if (ngmc_res::gpu_image_stats_enqueue(s->d_s3_cov_mask.ptr, img_pix,
                s->d_s3_mm.ptr + 4, s->d_s3_sv.ptr + 6, s->h_s3_mm.ptr + 4, s->h_s3_sv.ptr + 6, s->stream) != 0)
            return -5;
    }

    CUDA_CHECK(cudaMemcpyAsync(h_cov_out, s->d_s3_cov_mask.ptr, img_pix * sizeof(float), cudaMemcpyDeviceToHost, s->stream));
    CUDA_CHECK(cudaStreamSynchronize(s->stream));
    if (h_stats4_or_null) {
        ngmc_res::gpu_image_stats_finalize(img_pix, s->h_s3_mm.ptr + 4, s->h_s3_sv.ptr + 6, h_stats4_or_null);
    }
    return 0;
}

} // extern "C"
