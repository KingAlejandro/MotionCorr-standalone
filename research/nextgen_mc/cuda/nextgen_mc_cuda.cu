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

    int sy = (y < ny / 2) ? y : (y - ny);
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

    __shared__ float s_max[256];
    __shared__ int s_idx[256];
    __shared__ double s_sum[256];
    __shared__ double s_sum2[256];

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
    int sy = (y < ny / 2) ? y : (y - ny);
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
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t npix = (size_t)fft_size * fft_size;
    size_t total = (size_t)batch_tiles * n_frames * npix;
    if (idx >= total) return;
    size_t plane_id = idx / npix;
    size_t rem = idx - plane_id * npix;
    int dy = (int)(rem / fft_size);
    int dx = (int)(rem - (size_t)dy * fft_size);
    int b = (int)(plane_id / n_frames);
    int t = (int)(plane_id - (size_t)b * n_frames);
    int w_idx = tile_offset + b;

    int ux_i = u_int[((size_t)b * n_frames + t) * 2];
    int uy_i = u_int[((size_t)b * n_frames + t) * 2 + 1];

    int sy = c0y_arr[w_idx] - pad + uy_i + dy;
    int sx = c0x_arr[w_idx] - pad + ux_i + dx;
    sy = max(0, min(H - 1, sy));
    sx = max(0, min(W - 1, sx));

    out_stack[idx] = frames[((size_t)t * H + sy) * W + sx];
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

    atomicAdd(&out_nodw[dst_idx], wv * tiles_nodw[src_idx] * inv_n);
    atomicAdd(&out_dw[dst_idx], wv * tiles_dw[src_idx] * inv_n);
    atomicAdd(&w_sum[dst_idx], wv);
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
    out_nodw[i] /= w;
    out_dw[i] /= w;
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
    int batch_cap = std::max(1, std::min(n_tiles, (int)(512000000ULL / ((size_t)n_frames * th * tw * sizeof(float) + 1))));
    batch_cap = std::min(batch_cap, 32);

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

        size_t tot_stack = (size_t)b * n_frames * fft_size * fft_size;
        k_stage3_extract_tiles<<<(int)((tot_stack + 255) / 256), 256>>>(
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

// ---------------------------------------------------------------------------
// 5. GPU-Resident Movie Session (eliminates redundant PCIe H2D/D2H transfers!)
// ---------------------------------------------------------------------------
struct MovieGPUSession {
    int n_frames;
    int H;
    int W;
    float* d_frames;       // (N, H, W) uploaded ONCE!
    cufftComplex* d_F_tiles; // (n_tiles, N, n_k) resident across Stage 1 -> Stage 2!
    int n_tiles;
    int nky;
    int nkx;
    float* d_kx;
    float* d_ky;
    float* d_dose_amp;
    float* d_W_eff;
    float2* d_Z;
    double* d_u_wt;
    double* d_rho_wt;
    double* d_obj_tile;
    double* d_grad_u;
    double* d_scores_wt;
};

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
    int gy = y0s[w_idx] + dy;
    int gx = x0s[w_idx] + dx;
    size_t pix_off = (size_t)gy * W + gx;
    float v = frames[(size_t)t * H * W + pix_off];
    if (b_map != nullptr) v -= b_map[pix_off];
    out_tiles[idx] = (v - means[plane_id]) * win[rem];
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

void* ngmc_session_create(const float* h_frames, int n_frames, int H, int W) {
    MovieGPUSession* s = new MovieGPUSession();
    memset(s, 0, sizeof(MovieGPUSession));
    s->n_frames = n_frames;
    s->H = H;
    s->W = W;
    size_t bytes = (size_t)n_frames * H * W * sizeof(float);
    if (cudaMalloc(&s->d_frames, bytes) != cudaSuccess) { delete s; return nullptr; }
    if (cudaMemcpy(s->d_frames, h_frames, bytes, cudaMemcpyHostToDevice) != cudaSuccess) {
        cudaFree(s->d_frames); delete s; return nullptr;
    }
    return (void*)s;
}

static void free_session_stage12_buffers(MovieGPUSession* s) {
    if (!s) return;
    if (s->d_F_tiles) { cudaFree(s->d_F_tiles); s->d_F_tiles = nullptr; }
    if (s->d_kx) { cudaFree(s->d_kx); s->d_kx = nullptr; }
    if (s->d_ky) { cudaFree(s->d_ky); s->d_ky = nullptr; }
    if (s->d_dose_amp) { cudaFree(s->d_dose_amp); s->d_dose_amp = nullptr; }
    if (s->d_W_eff) { cudaFree(s->d_W_eff); s->d_W_eff = nullptr; }
    if (s->d_Z) { cudaFree(s->d_Z); s->d_Z = nullptr; }
    if (s->d_u_wt) { cudaFree(s->d_u_wt); s->d_u_wt = nullptr; }
    if (s->d_rho_wt) { cudaFree(s->d_rho_wt); s->d_rho_wt = nullptr; }
    if (s->d_obj_tile) { cudaFree(s->d_obj_tile); s->d_obj_tile = nullptr; }
    if (s->d_grad_u) { cudaFree(s->d_grad_u); s->d_grad_u = nullptr; }
    if (s->d_scores_wt) { cudaFree(s->d_scores_wt); s->d_scores_wt = nullptr; }
    s->n_tiles = 0;
    s->nky = 0;
    s->nkx = 0;
}

void ngmc_session_destroy(void* vs) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return;
    if (s->d_frames) { cudaFree(s->d_frames); s->d_frames = nullptr; }
    free_session_stage12_buffers(s);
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
    float* d_out = nullptr;
    CUDA_CHECK(cudaMalloc(&d_out, total * sizeof(float)));
    k_downsample_box<<<(int)((total + 255) / 256), 256>>>(
        s->d_frames, d_out, s->n_frames, s->H, s->W, ny_d, nx_d, ds
    );
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaMemcpy(h_out_ds, d_out, total * sizeof(float), cudaMemcpyDeviceToHost));
    cudaFree(d_out);
    return 0;
}

int ngmc_session_fixed_pattern(
    void* vs, const double* h_shifts, const float* h_frame_means,
    float wiener_thresh, float* h_b_map
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int n_frames = s->n_frames, ny = s->H, nx = s->W;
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
        CUDA_CHECK(cudaMemcpy(d_buf, s->d_frames + (size_t)off * frame_pix, (size_t)b * frame_pix * sizeof(float), cudaMemcpyDeviceToDevice));
        CUDA_CHECK(cudaMemcpy(d_means, h_frame_means + off, (size_t)b * sizeof(float), cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_sh, h_shifts + off * 2, (size_t)b * 2 * sizeof(double), cudaMemcpyHostToDevice));
        size_t tot = (size_t)b * frame_pix;
        k_sub_mean_batch<<<(int)((tot + 255) / 256), 256>>>(d_buf, d_means, b, frame_pix);
        CUFFT_CHECK(cufftExecR2C(plan_r2c, d_buf, d_F));
        k_fp_accum_batch<<<(int)((spec_pix + 255) / 256), 256>>>(d_F, d_sh, d_yd, d_ya, d_P, d_M, b, ny, nx, nfx);
    }
    if (cur_b > 0) cufftDestroy(plan_r2c);

    k_fp_solve_wiener<<<(int)((spec_pix + 255) / 256), 256>>>(d_yd, d_ya, d_P, d_M, d_F, n_frames, spec_pix, wiener_thresh);
    cufftHandle plan_c2r;
    CUFFT_CHECK(cufftPlan2d(&plan_c2r, ny, nx, CUFFT_C2R));
    CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F, d_buf));
    cufftDestroy(plan_c2r);
    k_scale_array<<<(int)((frame_pix + 255) / 256), 256>>>(d_buf, 1.0f / (float)frame_pix, frame_pix);
    CUDA_CHECK(cudaMemcpy(h_b_map, d_buf, frame_pix * sizeof(float), cudaMemcpyDeviceToHost));

    cudaFree(d_buf); cudaFree(d_F); cudaFree(d_yd); cudaFree(d_ya);
    cudaFree(d_M); cudaFree(d_P); cudaFree(d_sh); cudaFree(d_means);
    return 0;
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
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int n_frames = s->n_frames, H = s->H, W = s->W;
    int n_k = nky * nkx;
    free_session_stage12_buffers(s);
    s->n_tiles = n_tiles; s->nky = nky; s->nkx = nkx;

    CUDA_CHECK(cudaMalloc(&s->d_F_tiles, (size_t)n_tiles * n_frames * n_k * sizeof(cufftComplex)));

    float* d_bmap = nullptr;
    if (h_b_map_or_null != nullptr) {
        CUDA_CHECK(cudaMalloc(&d_bmap, (size_t)H * W * sizeof(float)));
        CUDA_CHECK(cudaMemcpy(d_bmap, h_b_map_or_null, (size_t)H * W * sizeof(float), cudaMemcpyHostToDevice));
    }

    int *d_y0 = nullptr, *d_x0 = nullptr, *d_ky = nullptr, *d_kx = nullptr;
    float* d_win = nullptr;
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
    int batch_cap = std::max(1, std::min(n_tiles, (int)(512000000ULL / ((size_t)n_frames * th * tw * sizeof(float) + 1))));
    batch_cap = std::min(batch_cap, 32);

    float *d_means = nullptr, *d_tiles = nullptr;
    cufftComplex* d_F_full = nullptr;
    CUDA_CHECK(cudaMalloc(&d_means, (size_t)batch_cap * n_frames * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_tiles, (size_t)batch_cap * n_frames * th * tw * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&d_F_full, (size_t)batch_cap * n_frames * th * nfx_full * sizeof(cufftComplex)));

    int dims[2] = {th, tw};
    cufftHandle plan_full = 0;
    int cur_plan = -1;
    for (int off = 0; off < n_tiles; off += batch_cap) {
        int b = std::min(batch_cap, n_tiles - off);
        int n_planes = b * n_frames;
        if (n_planes != cur_plan) {
            if (cur_plan > 0) cufftDestroy(plan_full);
            CUFFT_CHECK(cufftPlanMany(&plan_full, 2, dims, nullptr, 1, 0, nullptr, 1, 0, CUFFT_R2C, n_planes));
            cur_plan = n_planes;
        }
        k_tile_mean_fp<<<n_planes, 256>>>(s->d_frames, d_bmap, d_y0, d_x0, d_means, off, b, n_frames, H, W, th, tw);
        size_t tot_pix = (size_t)n_planes * th * tw;
        k_extract_windowed_tiles_fp<<<(int)((tot_pix + 255) / 256), 256>>>(
            s->d_frames, d_bmap, d_y0, d_x0, d_win, d_means, d_tiles, off, b, n_frames, H, W, th, tw
        );
        CUFFT_CHECK(cufftExecR2C(plan_full, d_tiles, d_F_full));
        size_t tot_crop = (size_t)n_planes * n_k;
        k_crop_tile_spectra<<<(int)((tot_crop + 255) / 256), 256>>>(
            d_F_full, d_ky, d_kx, s->d_F_tiles + (size_t)off * n_frames * n_k,
            n_planes, th, nfx_full, nky, nkx
        );
    }
    if (cur_plan > 0) cufftDestroy(plan_full);
    if (d_bmap) cudaFree(d_bmap);
    cudaFree(d_y0); cudaFree(d_x0); cudaFree(d_win); cudaFree(d_ky); cudaFree(d_kx);
    cudaFree(d_means); cudaFree(d_tiles); cudaFree(d_F_full);

    // Prepare Stage 2 metadata buffers & compute S_raw, P_raw on GPU in ~2 ms!
    CUDA_CHECK(cudaMalloc(&s->d_kx, (size_t)n_k * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&s->d_ky, (size_t)n_k * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&s->d_dose_amp, (size_t)n_frames * n_k * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&s->d_W_eff, (size_t)n_k * sizeof(float)));
    CUDA_CHECK(cudaMalloc(&s->d_Z, (size_t)n_tiles * n_k * sizeof(float2)));
    CUDA_CHECK(cudaMalloc(&s->d_u_wt, (size_t)n_tiles * n_frames * 2 * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&s->d_rho_wt, (size_t)n_tiles * n_frames * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&s->d_obj_tile, (size_t)n_tiles * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&s->d_grad_u, (size_t)n_tiles * n_frames * 2 * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&s->d_scores_wt, (size_t)n_tiles * n_frames * sizeof(double)));

    CUDA_CHECK(cudaMemcpy(s->d_kx, h_kx_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(s->d_ky, h_ky_flat, (size_t)n_k * sizeof(float), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(s->d_dose_amp, h_dose_amp, (size_t)n_frames * n_k * sizeof(float), cudaMemcpyHostToDevice));

    double *d_gsh = nullptr, *d_S = nullptr, *d_P = nullptr;
    CUDA_CHECK(cudaMalloc(&d_gsh, (size_t)n_frames * 2 * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&d_S, (size_t)n_k * sizeof(double)));
    CUDA_CHECK(cudaMalloc(&d_P, (size_t)n_k * sizeof(double)));
    CUDA_CHECK(cudaMemcpy(d_gsh, h_g_shifts, (size_t)n_frames * 2 * sizeof(double), cudaMemcpyHostToDevice));

    k_stage1_cross_power<<<(n_k + 255) / 256, 256>>>(
        s->d_F_tiles, s->d_kx, s->d_ky, s->d_dose_amp, d_gsh, d_S, d_P,
        n_tiles, n_frames, n_k
    );
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaMemcpy(h_S_raw_out, d_S, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_P_raw_out, d_P, (size_t)n_k * sizeof(double), cudaMemcpyDeviceToHost));
    cudaFree(d_gsh); cudaFree(d_S); cudaFree(d_P);
    return 0;
}

int ngmc_session_set_weights(void* vs, const float* h_W_eff) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    CUDA_CHECK(cudaMemcpy(s->d_W_eff, h_W_eff, (size_t)(s->nky * s->nkx) * sizeof(float), cudaMemcpyHostToDevice));
    return 0;
}

int ngmc_session_stage2_eval(
    void* vs, const double* h_u_wt, const double* h_rho_wt,
    double* h_obj_out, double* h_grad_u_out, double* h_scores_out
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int W = s->n_tiles, N = s->n_frames, n_k = s->nky * s->nkx;
    CUDA_CHECK(cudaMemcpy(s->d_u_wt, h_u_wt, (size_t)W * N * 2 * sizeof(double), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(s->d_rho_wt, h_rho_wt, (size_t)W * N * sizeof(double), cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemset(s->d_obj_tile, 0, (size_t)W * sizeof(double)));

    dim3 grid_z((n_k + 255) / 256, W);
    k_stage2_build_Z<<<grid_z, 256>>>(
        s->d_F_tiles, s->d_kx, s->d_ky, s->d_dose_amp, s->d_W_eff,
        s->d_u_wt, s->d_rho_wt, s->d_Z, s->d_obj_tile, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    k_stage2_grad_scores<<<W * N, 256>>>(
        s->d_F_tiles, s->d_kx, s->d_ky, s->d_dose_amp, s->d_W_eff,
        s->d_u_wt, s->d_rho_wt, s->d_Z, s->d_grad_u, s->d_scores_wt, W, N, n_k
    );
    CUDA_CHECK(cudaGetLastError());

    std::vector<double> h_obj_tile(W);
    CUDA_CHECK(cudaMemcpy(h_obj_tile.data(), s->d_obj_tile, (size_t)W * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_grad_u_out, s->d_grad_u, (size_t)W * N * 2 * sizeof(double), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_scores_out, s->d_scores_wt, (size_t)W * N * sizeof(double), cudaMemcpyDeviceToHost));

    double obj = 0.0;
    for (int w = 0; w < W; ++w) obj += h_obj_tile[w];
    *h_obj_out = obj;
    return 0;
}

int ngmc_session_stage3_reconstruct(
    void* vs,
    const int* h_c0y, const int* h_c0x, int n_tiles,
    const float* h_syn_win, const float* h_H_dose,
    const int* h_u_int, const float* h_u_frac, const float* h_vel, const float* h_cov3,
    int fft_size, int pad, int use_vel, int use_unc,
    float* h_out_nodw, float* h_out_dw
) {
    MovieGPUSession* s = (MovieGPUSession*)vs;
    if (!s) return -1;
    int n_frames = s->n_frames, H = s->H, W = s->W;
    int hann_w = fft_size - 2 * pad;
    int nfx = fft_size / 2 + 1;
    size_t img_pix = (size_t)H * W;
    size_t spec_pix = (size_t)fft_size * nfx;

    float *d_syn = nullptr, *d_H_dose = nullptr;
    float *d_out_nodw = nullptr, *d_out_dw = nullptr, *d_wsum = nullptr;
    int *d_c0y = nullptr, *d_c0x = nullptr;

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
    float *d_stack = nullptr, *d_t_nodw = nullptr, *d_t_dw = nullptr;
    cufftComplex *d_F_stack = nullptr, *d_F_nodw = nullptr, *d_F_dw = nullptr;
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

        size_t tot_stack = (size_t)b * n_frames * fft_size * fft_size;
        k_stage3_extract_tiles<<<(int)((tot_stack + 255) / 256), 256>>>(
            s->d_frames, d_c0y, d_c0x, d_uint, d_stack, off, b, n_frames, H, W, fft_size, pad
        );
        CUFFT_CHECK(cufftExecR2C(plan_r2c, d_stack, d_F_stack));
        size_t tot_spec = (size_t)b * spec_pix;
        k_stage3_combine_fourier<<<(int)((tot_spec + 255) / 256), 256>>>(
            d_F_stack, d_H_dose, d_ufrac, d_vel, d_cov3, d_F_nodw, d_F_dw,
            b, n_frames, fft_size, nfx, use_vel, use_unc
        );
        CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F_nodw, d_t_nodw));
        CUFFT_CHECK(cufftExecC2R(plan_c2r, d_F_dw, d_t_dw));
        size_t tot_core = (size_t)b * hann_w * hann_w;
        k_stage3_overlap_add<<<(int)((tot_core + 255) / 256), 256>>>(
            d_t_nodw, d_t_dw, d_c0y, d_c0x, d_syn, d_out_nodw, d_out_dw, d_wsum,
            off, b, H, W, fft_size, pad, hann_w
        );
    }
    if (cur_b > 0) { cufftDestroy(plan_r2c); cufftDestroy(plan_c2r); }

    k_divide_by_weight<<<(int)((img_pix + 255) / 256), 256>>>(d_out_nodw, d_out_dw, d_wsum, img_pix);
    CUDA_CHECK(cudaMemcpy(h_out_nodw, d_out_nodw, img_pix * sizeof(float), cudaMemcpyDeviceToHost));
    CUDA_CHECK(cudaMemcpy(h_out_dw, d_out_dw, img_pix * sizeof(float), cudaMemcpyDeviceToHost));

    cudaFree(d_c0y); cudaFree(d_c0x); cudaFree(d_syn); cudaFree(d_H_dose);
    cudaFree(d_out_nodw); cudaFree(d_out_dw); cudaFree(d_wsum);
    cudaFree(d_stack); cudaFree(d_F_stack); cudaFree(d_F_nodw); cudaFree(d_F_dw);
    cudaFree(d_t_nodw); cudaFree(d_t_dw); cudaFree(d_uint); cudaFree(d_ufrac);
    cudaFree(d_vel); cudaFree(d_cov3);
    return 0;
}

} // extern "C"
