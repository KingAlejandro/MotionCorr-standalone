// SPDX-License-Identifier: GPL-2.0-or-later
// Resident GPU session, compact native ingest upload, GPU gain + exact hot-pixel
// cleaning, full GPU Stage 0, compacted active-k Stage 2, resident Stage 3,
// GPU coverage mask, and GPU image statistics for nextgen_mc.

#ifndef NGMC_RESIDENT_SESSION_CUH_
#define NGMC_RESIDENT_SESSION_CUH_

#include "native_ingest.h"
#include <cfloat>
#include <climits>
#include <condition_variable>
#include <cstdlib>
#include <errno.h>
#include <functional>
#include <mutex>
#include <thread>
#include <unistd.h>
#include <utility>

namespace ngmc_res {

// ---------------------------------------------------------------------------
// Grow-only device buffer and pinned host bounce buffer
// ---------------------------------------------------------------------------
template <typename T>
struct DeviceBuf {
    T* ptr = nullptr;
    size_t cap = 0;

    ~DeviceBuf() { release(); }

    void release() {
        if (ptr) {
            cudaFree(ptr);
            ptr = nullptr;
            cap = 0;
        }
    }

    cudaError_t ensure(size_t count) {
        if (count == 0) return cudaSuccess;
        if (ptr && cap >= count) return cudaSuccess;
        release();
        cudaError_t err = cudaMalloc(&ptr, count * sizeof(T));
        if (err == cudaSuccess) cap = count;
        return err;
    }
};

template <typename T>
struct RawHostBuf {
    T* ptr = nullptr;
    size_t cap = 0;

    ~RawHostBuf() { release(); }

    void release() {
        if (ptr) {
            std::free(ptr);
            ptr = nullptr;
            cap = 0;
        }
    }

    bool ensure(size_t count) {
        if (count == 0) return true;
        if (ptr && cap >= count) return true;
        release();
        void* p = std::malloc(count * sizeof(T));
        if (!p) return false;
        ptr = reinterpret_cast<T*>(p);
        cap = count;
        return true;
    }
};

// Lightweight lazy-spawned sleeping thread pool for wire-speed parallel host memcpy / pread
class FastMemcpyPool {
public:
    explicit FastMemcpyPool(int n_threads = 4)
        : want_threads_(n_threads > 1 ? n_threads : 1) {}
    ~FastMemcpyPool() {
        {
            std::lock_guard<std::mutex> lk(m_);
            stop_ = true;
        }
        cv_.notify_all();
        for (auto& t : helpers_) {
            if (t.joinable()) t.join();
        }
    }
    FastMemcpyPool(const FastMemcpyPool&) = delete;
    FastMemcpyPool& operator=(const FastMemcpyPool&) = delete;

    void copy(void* dst, const void* src, size_t nbytes) {
        if (want_threads_ <= 1 || nbytes < (2ULL * 1024ULL * 1024ULL)) {
            std::memcpy(dst, src, nbytes);
            return;
        }
        std::lock_guard<std::mutex> caller_lk(caller_m_);
        ensure_started_locked();
        const int nt = (int)helpers_.size() + 1;
        if (nt <= 1) {
            std::memcpy(dst, src, nbytes);
            return;
        }
        {
            std::lock_guard<std::mutex> lk(m_);
            mode_ = 0;
            dst_ = reinterpret_cast<uint8_t*>(dst);
            src_ = reinterpret_cast<const uint8_t*>(src);
            nbytes_ = nbytes;
            nt_ = nt;
            pending_ = nt - 1;
            ++gen_;
        }
        cv_.notify_all();
        run_stripe(0);
        std::unique_lock<std::mutex> lk(m_);
        cv_done_.wait(lk, [this] { return pending_ == 0; });
    }

    bool pread_parallel(void* dst, int fd, int64_t file_off, size_t nbytes) {
        if (want_threads_ <= 1 || nbytes < (1ULL * 1024ULL * 1024ULL)) {
            return pread_range(reinterpret_cast<uint8_t*>(dst), fd, file_off, nbytes);
        }
        std::lock_guard<std::mutex> caller_lk(caller_m_);
        ensure_started_locked();
        const int nt = (int)helpers_.size() + 1;
        if (nt <= 1) {
            return pread_range(reinterpret_cast<uint8_t*>(dst), fd, file_off, nbytes);
        }
        {
            std::lock_guard<std::mutex> lk(m_);
            mode_ = 1;
            dst_ = reinterpret_cast<uint8_t*>(dst);
            fd_ = fd;
            file_off_ = file_off;
            nbytes_ = nbytes;
            nt_ = nt;
            pread_ok_ = true;
            pending_ = nt - 1;
            ++gen_;
        }
        cv_.notify_all();
        run_stripe(0);
        std::unique_lock<std::mutex> lk(m_);
        cv_done_.wait(lk, [this] { return pending_ == 0; });
        return pread_ok_;
    }

private:
    void ensure_started_locked() {
        if (started_) return;
        started_ = true;
        for (int tid = 1; tid < want_threads_; ++tid) {
            try {
                helpers_.emplace_back([this, tid] { loop(tid); });
            } catch (...) {
                break;
            }
        }
    }
    static bool pread_range(uint8_t* dst, int fd, int64_t off, size_t len) {
        size_t done = 0;
        while (done < len) {
            ssize_t r = ::pread(fd, dst + done, len - done, (off_t)(off + (int64_t)done));
            if (r < 0) {
                if (errno == EINTR) continue;
                return false;
            }
            if (r == 0) return false;
            done += (size_t)r;
        }
        return true;
    }

    void run_stripe(int tid) {
        size_t chunk = (nbytes_ + (size_t)nt_ - 1) / (size_t)nt_;
        size_t beg = (size_t)tid * chunk;
        if (beg < nbytes_) {
            size_t len = std::min(chunk, nbytes_ - beg);
            if (mode_ == 0) {
                std::memcpy(dst_ + beg, src_ + beg, len);
            } else {
                if (!pread_range(dst_ + beg, fd_, file_off_ + (int64_t)beg, len)) {
                    std::lock_guard<std::mutex> lk(m_);
                    pread_ok_ = false;
                }
            }
        }
    }

    void loop(int tid) {
        uint64_t seen = 0;
        for (;;) {
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait(lk, [&] { return stop_ || gen_ != seen; });
                if (stop_) return;
                seen = gen_;
            }
            run_stripe(tid);
            {
                std::lock_guard<std::mutex> lk(m_);
                if (--pending_ == 0) cv_done_.notify_one();
            }
        }
    }

    int want_threads_ = 1;
    bool started_ = false;
    std::vector<std::thread> helpers_;
    std::mutex caller_m_, m_;
    std::condition_variable cv_, cv_done_;
    int mode_ = 0;
    uint8_t* dst_ = nullptr;
    const uint8_t* src_ = nullptr;
    int fd_ = -1;
    int64_t file_off_ = 0;
    bool pread_ok_ = true;
    size_t nbytes_ = 0;
    int nt_ = 1;
    int pending_ = 0;
    uint64_t gen_ = 0;
    bool stop_ = false;
};

template <typename T>
struct PinnedBuf {
    T* ptr = nullptr;
    size_t cap = 0;

    ~PinnedBuf() { release(); }

    void release() {
        if (ptr) {
            cudaFreeHost(ptr);
            ptr = nullptr;
            cap = 0;
        }
    }

    cudaError_t ensure(size_t count) {
        if (count == 0) return cudaSuccess;
        if (ptr && cap >= count) return cudaSuccess;
        release();
        cudaError_t err = cudaMallocHost(&ptr, count * sizeof(T));
        if (err == cudaSuccess) cap = count;
        return err;
    }
};

// ---------------------------------------------------------------------------
// Resident cuFFT plan cache bound to a stream
// ---------------------------------------------------------------------------
struct PlanKey {
    int ny;
    int nx;
    int batch;
    cufftType type;
    bool operator==(const PlanKey& o) const {
        return ny == o.ny && nx == o.nx && batch == o.batch && type == o.type;
    }
};

struct PlanEntry {
    PlanKey key;
    cufftHandle plan;
};

struct CufftPlanCache {
    std::vector<PlanEntry> entries;

    ~CufftPlanCache() { clear(); }

    void clear() {
        for (auto& e : entries) {
            cufftDestroy(e.plan);
        }
        entries.clear();
    }

    cufftResult get(int ny, int nx, int batch, cufftType type, cudaStream_t stream, cufftHandle* out) {
        PlanKey k{ny, nx, batch, type};
        for (auto& e : entries) {
            if (e.key == k) {
                *out = e.plan;
                return CUFFT_SUCCESS;
            }
        }
        if (entries.size() >= 24) {
            cufftDestroy(entries.front().plan);
            entries.erase(entries.begin());
        }
        cufftHandle h = 0;
        int dims[2] = {ny, nx};
        cufftResult rc = cufftPlanMany(&h, 2, dims, nullptr, 1, 0, nullptr, 1, 0, type, batch);
        if (rc != CUFFT_SUCCESS) return rc;
        rc = cufftSetStream(h, stream);
        if (rc != CUFFT_SUCCESS) {
            cufftDestroy(h);
            return rc;
        }
        entries.push_back({k, h});
        *out = h;
        return CUFFT_SUCCESS;
    }
};

// ---------------------------------------------------------------------------
// Exact IEEE-754 order-preserving radix median on GPU (fp64 and masked fp32)
// ---------------------------------------------------------------------------
__device__ __forceinline__ uint64_t double_to_sortable(double v) {
    uint64_t b = __double_as_longlong(v);
    return (b & (1ULL << 63)) ? ~b : (b ^ (1ULL << 63));
}

inline double sortable_to_double(uint64_t u) {
    uint64_t b = (u & (1ULL << 63)) ? (u ^ (1ULL << 63)) : ~u;
    double v;
    std::memcpy(&v, &b, sizeof(v));
    return v;
}

__device__ __forceinline__ uint32_t float_to_sortable(float v) {
    uint32_t b = __float_as_uint(v);
    return (b & 0x80000000u) ? ~b : (b ^ 0x80000000u);
}

inline float sortable_to_float(uint32_t u) {
    uint32_t b = (u & 0x80000000u) ? (u ^ 0x80000000u) : ~u;
    float v;
    std::memcpy(&v, &b, sizeof(v));
    return v;
}

__global__ void k_radix_hist_f64(
    const double* __restrict__ data,
    size_t n,
    int do_abs,
    double center,
    int shift,
    uint32_t mask,
    int prev_shift,       // 64 on pass 0
    uint64_t prefix_lo,
    uint64_t prefix_hi,   // equal to prefix_lo if not split
    int is_split,
    uint32_t* __restrict__ g_hist_lo,
    uint32_t* __restrict__ g_hist_hi
) {
    extern __shared__ uint32_t s_hist[]; // 2048 (or 4096 if split)
    const int nbins = (int)mask + 1;
    for (int i = threadIdx.x; i < nbins; i += blockDim.x) {
        s_hist[i] = 0;
        if (is_split) s_hist[nbins + i] = 0;
    }
    __syncthreads();

    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride) {
        double v = data[i];
        if (do_abs) v = fabs(v - center);
        uint64_t u = double_to_sortable(v);
        if (prev_shift == 64) {
            atomicAdd(&s_hist[(uint32_t)((u >> shift) & mask)], 1u);
        } else {
            uint64_t p = u >> prev_shift;
            if (p == prefix_lo) {
                atomicAdd(&s_hist[(uint32_t)((u >> shift) & mask)], 1u);
            } else if (is_split && p == prefix_hi) {
                atomicAdd(&s_hist[nbins + (uint32_t)((u >> shift) & mask)], 1u);
            }
        }
    }
    __syncthreads();

    for (int i = threadIdx.x; i < nbins; i += blockDim.x) {
        uint32_t c0 = s_hist[i];
        if (c0) atomicAdd(&g_hist_lo[i], c0);
        if (is_split) {
            uint32_t c1 = s_hist[nbins + i];
            if (c1) atomicAdd(&g_hist_hi[i], c1);
        }
    }
}

__global__ void k_radix_hist_f32_masked_mag(
    const cufftComplex* __restrict__ F0,
    const float* __restrict__ bp,
    size_t spec_pix,
    int n_frames,
    float bp_thresh,
    int shift,
    uint32_t mask,
    int prev_shift,       // 32 on pass 0
    uint32_t prefix_lo,
    uint32_t prefix_hi,
    int is_split,
    uint32_t* __restrict__ g_hist_lo,
    uint32_t* __restrict__ g_hist_hi,
    uint32_t* __restrict__ g_count_out // only populated when prev_shift == 32
) {
    extern __shared__ uint32_t s_hist[];
    const int nbins = (int)mask + 1;
    for (int i = threadIdx.x; i < nbins; i += blockDim.x) {
        s_hist[i] = 0;
        if (is_split) s_hist[nbins + i] = 0;
    }
    __syncthreads();

    uint32_t local_cnt = 0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t k = (size_t)blockIdx.x * blockDim.x + threadIdx.x; k < spec_pix; k += stride) {
        if (bp[k] <= bp_thresh) continue;
        local_cnt += (uint32_t)n_frames;
        for (int t = 0; t < n_frames; ++t) {
            cufftComplex fv = F0[(size_t)t * spec_pix + k];
            float mag = hypotf(fv.x, fv.y);
            uint32_t u = float_to_sortable(mag);
            if (prev_shift == 32) {
                atomicAdd(&s_hist[(u >> shift) & mask], 1u);
            } else {
                uint32_t p = u >> prev_shift;
                if (p == prefix_lo) {
                    atomicAdd(&s_hist[(u >> shift) & mask], 1u);
                } else if (is_split && p == prefix_hi) {
                    atomicAdd(&s_hist[nbins + ((u >> shift) & mask)], 1u);
                }
            }
        }
    }
    __syncthreads();

    for (int i = threadIdx.x; i < nbins; i += blockDim.x) {
        uint32_t c0 = s_hist[i];
        if (c0) atomicAdd(&g_hist_lo[i], c0);
        if (is_split) {
            uint32_t c1 = s_hist[nbins + i];
            if (c1) atomicAdd(&g_hist_hi[i], c1);
        }
    }
    if (prev_shift == 32 && g_count_out) {
        // warp/block sum for total passband count
        for (int off = 16; off > 0; off >>= 1)
            local_cnt += __shfl_down_sync(0xffffffff, local_cnt, off);
        if ((threadIdx.x & 31) == 0 && local_cnt > 0)
            atomicAdd(g_count_out, local_cnt);
    }
}

// ---------------------------------------------------------------------------
// Compact raw unpack + gain + frame means + frame0 std + hot-pixel kernels
// ---------------------------------------------------------------------------
__global__ void k_unpack_and_gain(
    const uint8_t* __restrict__ raw,
    int dtype,
    const float* __restrict__ gain, // NULL or (H, W)
    float* __restrict__ frames_out, // (N, H, W)
    int n_frames, size_t frame_pix
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)n_frames * frame_pix;
    if (idx >= total) return;
    size_t p = idx % frame_pix;
    float v = 0.0f;
    switch (dtype) {
        case NGMC_DTYPE_UINT8:   v = (float)(raw[idx]); break;
        case NGMC_DTYPE_UINT16:  v = (float)(reinterpret_cast<const uint16_t*>(raw)[idx]); break;
        case NGMC_DTYPE_INT8:    v = (float)(reinterpret_cast<const int8_t*>(raw)[idx]); break;
        case NGMC_DTYPE_INT16:   v = (float)(reinterpret_cast<const int16_t*>(raw)[idx]); break;
        case NGMC_DTYPE_FLOAT32: v = reinterpret_cast<const float*>(raw)[idx]; break;
    }
    if (gain) v *= gain[p];
    frames_out[idx] = v;
}

__global__ void k_apply_gain_inplace(
    float* __restrict__ frames,
    const float* __restrict__ gain,
    int n_frames, size_t frame_pix
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)n_frames * frame_pix;
    if (idx >= total) return;
    frames[idx] *= gain[idx % frame_pix];
}

__global__ void k_temporal_mean_f64(
    const float* __restrict__ frames,
    double* __restrict__ mean_img,
    int n_frames, size_t frame_pix
) {
    size_t p = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (p >= frame_pix) return;
    double acc = 0.0;
    for (int t = 0; t < n_frames; ++t) {
        acc += (double)frames[(size_t)t * frame_pix + p];
    }
    mean_img[p] = acc / (double)n_frames;
}

// One-pass temporal mean + exact-zero / gain<=0 / non-finite flags + Poisson guard stats.
__global__ void k_defect_mean_and_premask(
    const float* __restrict__ frames,
    const float* __restrict__ gain, // NULL or (H, W)
    double* __restrict__ mean_img,
    uint8_t* __restrict__ gain_bad_mask, // 1 if gain<=0 or nonfinite
    uint8_t* __restrict__ all_zero_mask, // 1 if all frames == 0.0 and not gain_bad
    unsigned long long* __restrict__ counters, // [0]=n_gain_bad, [1]=n_all_zero, [2]=has_neg, [3]=n_valid_nonaz
    double* __restrict__ valid_sum_out, // [0]=sum(mean_img[valid_nonaz])
    int n_frames, size_t frame_pix
) {
    size_t stride = (size_t)gridDim.x * blockDim.x;
    double local_sum = 0.0;
    unsigned long long local_gb = 0, local_az = 0, local_neg = 0, local_vn = 0;

    for (size_t p = (size_t)blockIdx.x * blockDim.x + threadIdx.x; p < frame_pix; p += stride) {
        bool gbad = false;
        if (gain != nullptr) {
            float gv = gain[p];
            if (!isfinite(gv) || gv <= 0.0f) gbad = true;
        }
        double acc = 0.0;
        bool nonfin = false;
        bool any_nonzero = false;
        bool any_neg = false;
        for (int t = 0; t < n_frames; ++t) {
            float v = frames[(size_t)t * frame_pix + p];
            if (!isfinite(v)) {
                nonfin = true;
            } else {
                if (v != 0.0f) any_nonzero = true;
                if (v < -1e-6f) any_neg = true;
                acc += (double)v;
            }
        }
        bool is_gb = gbad || nonfin;
        bool is_az = (!is_gb) && (!any_nonzero) && (n_frames >= 2);
        gain_bad_mask[p] = is_gb ? 1u : 0u;
        all_zero_mask[p] = is_az ? 1u : 0u;
        double mv = nonfin ? 0.0 : (acc / (double)n_frames);
        mean_img[p] = mv;

        if (is_gb) {
            local_gb++;
        } else if (is_az) {
            local_az++;
        } else {
            local_vn++;
            local_sum += mv;
        }
        if (any_neg) local_neg = 1;
    }

    __shared__ double sh[32];
    double ssum = block_reduce_sum(local_sum, sh);
    if (threadIdx.x == 0 && ssum != 0.0) atomicAdd(&valid_sum_out[0], ssum);
    if (local_gb) atomicAdd(&counters[0], local_gb);
    if (local_az) atomicAdd(&counters[1], local_az);
    if (local_neg) atomicAdd(&counters[2], 1ULL);
    if (local_vn) atomicAdd(&counters[3], local_vn);
}

// Gather (sum_img, neighbor_valid) for boundary ring classification: wait —
// For exact CPU == GPU parity on all-zero connected components, gather each
// raw_az pixel's valid 8-neighbor values, OR use a tiny fallback fill kernel:
__global__ void k_defect_fill_remaining(
    float* __restrict__ frames,
    const uint8_t* __restrict__ bad_mask, // 1 = still unfilled after peel
    const int* __restrict__ bad_coords,
    const float* __restrict__ frame_fallback, // (n_frames,)
    int n_bad, int n_frames, int H, int W
) {
    int b = blockIdx.x;
    if (b >= n_bad) return;
    int y = bad_coords[2 * b];
    int x = bad_coords[2 * b + 1];
    size_t p = (size_t)y * W + x;
    if (bad_mask[p] == 0u) return;
    size_t frame_pix = (size_t)H * W;
    for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
        frames[(size_t)t * frame_pix + p] = frame_fallback[t];
    }
}

__global__ void k_defect_gather_ring(
    const double* __restrict__ mean_img,
    const uint8_t* __restrict__ gain_bad_mask,
    const int* __restrict__ ring_yx,
    int n_ring, int W, int n_frames,
    double* __restrict__ sum_out,
    uint8_t* __restrict__ gb_out
) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n_ring) return;
    int y = ring_yx[2 * i];
    int x = ring_yx[2 * i + 1];
    size_t p = (size_t)y * W + x;
    sum_out[i] = mean_img[p] * (double)n_frames;
    gb_out[i] = gain_bad_mask[p];
}

__global__ void k_defect_scatter_mask(
    const int* __restrict__ coords_yx,
    int n_pts, int W,
    uint8_t* __restrict__ mask_out
) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n_pts) return;
    int y = coords_yx[2 * i];
    int x = coords_yx[2 * i + 1];
    mask_out[(size_t)y * W + x] = 1u;
}

// Compute per-frame mean of finite pixels excluding bad_mask.
__global__ void k_defect_valid_frame_means(
    const float* __restrict__ frames,
    const uint8_t* __restrict__ bad_mask, // 1 = unfilled/bad
    double* __restrict__ sum_out,         // (n_frames,)
    unsigned long long* __restrict__ cnt_out, // (n_frames,)
    int n_frames, size_t frame_pix
) {
    int t = blockIdx.y;
    if (t >= n_frames) return;
    const float* fr = frames + (size_t)t * frame_pix;
    double s = 0.0;
    unsigned long long c = 0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t p = (size_t)blockIdx.x * blockDim.x + threadIdx.x; p < frame_pix; p += stride) {
        if (bad_mask[p] == 0u) {
            float v = fr[p];
            if (isfinite(v)) {
                s += (double)v;
                c++;
            }
        }
    }
    __shared__ double sh[32];
    double ssum = block_reduce_sum(s, sh);
    if (threadIdx.x == 0 && ssum != 0.0) atomicAdd(&sum_out[t], ssum);
    if (c) atomicAdd(&cnt_out[t], c);
}

// Compute Seed A (local 15x15 non-gain_bad mean of total counts >= guard) and
// Seed B (full interior 7x7 window is 100% raw_az), matching defects.py identically.
__global__ void k_defect_select_az_seeds(
    const double* __restrict__ mean_img,
    const uint8_t* __restrict__ gain_bad_mask,
    const uint8_t* __restrict__ raw_az_mask,
    uint8_t* __restrict__ seed_a_out,
    uint8_t* __restrict__ seed_b_out,
    int n_frames, int H, int W,
    double guard_total_mean,
    unsigned long long* __restrict__ seed_b_count
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    if (raw_az_mask[idx] == 0u) {
        seed_a_out[idx] = 0u;
        seed_b_out[idx] = 0u;
        return;
    }
    int y = (int)(idx / W);
    int x = (int)(idx - (size_t)y * W);

    // Seed A: 15x15 (r=7) unmasked (including zeros) mean over non-gain_bad pixels.
    double sum = 0.0;
    int den = 0;
    int y0 = max(0, y - 7), y1 = min(H - 1, y + 7);
    int x0 = max(0, x - 7), x1 = min(W - 1, x + 7);
    for (int yy = y0; yy <= y1; ++yy) {
        size_t row = (size_t)yy * W;
        for (int xx = x0; xx <= x1; ++xx) {
            size_t p = row + xx;
            if (gain_bad_mask[p] == 0u) {
                sum += mean_img[p] * (double)n_frames;
                den++;
            }
        }
    }
    seed_a_out[idx] = (den > 0 && (sum / (double)den) >= guard_total_mean) ? 1u : 0u;

    // Seed B: full interior 7x7 (r=3, 49 px) window is 100% raw_az.
    int az_cnt = 0;
    if (y >= 3 && y + 3 < H && x >= 3 && x + 3 < W) {
        for (int dy = -3; dy <= 3; ++dy) {
            size_t row = (size_t)(y + dy) * W;
            for (int dx = -3; dx <= 3; ++dx) {
                if (raw_az_mask[row + (x + dx)] != 0u) az_cnt++;
            }
        }
    }
    bool sb = (az_cnt == 49);
    seed_b_out[idx] = sb ? 1u : 0u;
    if (sb) atomicAdd(seed_b_count, 1ULL);
}

// Sparse 8-connected growth step over ONLY raw_az coordinates (orders of magnitude faster
// than scanning all H*W pixels per step).
__global__ void k_defect_grow_az_sparse(
    const int* __restrict__ az_coords,
    int n_az,
    const uint8_t* __restrict__ grown_in,
    uint8_t* __restrict__ grown_out,
    int H, int W,
    uint32_t* __restrict__ changed_count
) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n_az) return;
    int y = az_coords[2 * i];
    int x = az_coords[2 * i + 1];
    size_t idx = (size_t)y * W + x;
    if (grown_in[idx] != 0u) {
        grown_out[idx] = 1u;
        return;
    }
    bool hit = false;
    for (int dy = -1; dy <= 1 && !hit; ++dy) {
        int yy = y + dy;
        if (yy < 0 || yy >= H) continue;
        size_t row = (size_t)yy * W;
        for (int dx = -1; dx <= 1; ++dx) {
            if (dy == 0 && dx == 0) continue;
            int xx = x + dx;
            if (xx < 0 || xx >= W) continue;
            if (grown_in[row + xx] != 0u) {
                hit = true;
                break;
            }
        }
    }
    grown_out[idx] = hit ? 1u : 0u;
    if (hit) atomicAdd(changed_count, 1u);
}

// One 8-connected dilation step growing `grown` into `raw_az_mask`.
__global__ void k_defect_grow_az_step(
    const uint8_t* __restrict__ raw_az_mask,
    const uint8_t* __restrict__ grown_in,
    uint8_t* __restrict__ grown_out,
    int H, int W,
    uint32_t* __restrict__ changed_count
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    if (raw_az_mask[idx] == 0u) {
        grown_out[idx] = 0u;
        return;
    }
    if (grown_in[idx] != 0u) {
        grown_out[idx] = 1u;
        return;
    }
    int y = (int)(idx / W);
    int x = (int)(idx - (size_t)y * W);
    bool hit = false;
    for (int dy = -1; dy <= 1 && !hit; ++dy) {
        int yy = y + dy;
        if (yy < 0 || yy >= H) continue;
        size_t row = (size_t)yy * W;
        for (int dx = -1; dx <= 1; ++dx) {
            if (dy == 0 && dx == 0) continue;
            int xx = x + dx;
            if (xx < 0 || xx >= W) continue;
            if (grown_in[row + xx] != 0u) {
                hit = true;
                break;
            }
        }
    }
    grown_out[idx] = hit ? 1u : 0u;
    if (hit) atomicAdd(changed_count, 1u);
}

__global__ void k_defect_or_count(
    const uint8_t* __restrict__ a,
    const uint8_t* __restrict__ b,
    uint8_t* __restrict__ out,
    size_t total,
    unsigned long long* __restrict__ count_out
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= total) return;
    uint8_t v = (a[idx] != 0u || b[idx] != 0u) ? 1u : 0u;
    out[idx] = v;
    if (v) atomicAdd(count_out, 1ULL);
}

__global__ void k_defect_collect_coords(
    const uint8_t* __restrict__ mask,
    int* __restrict__ coords_out,
    uint32_t* __restrict__ cursor,
    int H, int W,
    uint32_t max_coords
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    if (mask[idx] != 0u) {
        uint32_t pos = atomicAdd(cursor, 1u);
        if (pos < max_coords) {
            int y = (int)(idx / W);
            int x = (int)(idx - (size_t)y * W);
            coords_out[2 * pos] = y;
            coords_out[2 * pos + 1] = x;
        }
    }
}

__global__ void k_defect_count_hot_candidates(
    const double* __restrict__ diff,
    const uint8_t* __restrict__ pre_bad_mask,
    size_t total,
    double med,
    double thresh,
    unsigned long long* __restrict__ count_out
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= total) return;
    if (pre_bad_mask[idx] != 0u) return;
    if (fabs(diff[idx] - med) > thresh) atomicAdd(count_out, 1ULL);
}

__global__ void k_defect_mark_hot_candidates(
    const double* __restrict__ diff,
    uint8_t* __restrict__ bad_mask,
    size_t total,
    double med,
    double thresh
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= total) return;
    if (bad_mask[idx] != 0u) return;
    if (fabs(diff[idx] - med) > thresh) bad_mask[idx] = 1u;
}

__global__ void k_defect_build_prebad(
    const uint8_t* __restrict__ gain_bad_mask,
    const uint8_t* __restrict__ all_zero_mask,
    uint8_t* __restrict__ bad_mask,
    int* __restrict__ bad_coords,
    uint32_t* __restrict__ bad_count,
    int H, int W,
    int keep_all_zero,
    uint32_t max_bad
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    bool bad = (gain_bad_mask[idx] != 0u) || (keep_all_zero && all_zero_mask[idx] != 0u);
    bad_mask[idx] = bad ? 1u : 0u;
    if (bad) {
        uint32_t pos = atomicAdd(bad_count, 1u);
        if (pos < max_bad) {
            int y = (int)(idx / W);
            int x = (int)(idx - (size_t)y * W);
            bad_coords[2 * pos] = y;
            bad_coords[2 * pos + 1] = x;
        }
    }
}

__global__ void k_hotpx_neighbor_diff_masked(
    const double* __restrict__ mean_img,
    const uint8_t* __restrict__ pre_bad_mask, // NULL or 1=excluded dead/gain<=0
    double* __restrict__ diff_out,
    int H, int W
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    if (pre_bad_mask != nullptr && pre_bad_mask[idx] != 0u) {
        diff_out[idx] = 0.0;
        return;
    }
    int y = (int)(idx / W);
    int x = (int)(idx - (size_t)y * W);
    double sum = 0.0;
    int cnt = 0;
    for (int dy = -1; dy <= 1; ++dy) {
        int yy = y + dy;
        if (yy < 0 || yy >= H) continue;
        for (int dx = -1; dx <= 1; ++dx) {
            if (dy == 0 && dx == 0) continue;
            int xx = x + dx;
            if (xx < 0 || xx >= W) continue;
            size_t p = (size_t)yy * W + xx;
            if (pre_bad_mask == nullptr || pre_bad_mask[p] == 0u) {
                sum += mean_img[p];
                cnt++;
            }
        }
    }
    diff_out[idx] = (cnt > 0) ? (mean_img[idx] - sum / (double)cnt) : 0.0;
}

__global__ void k_hotpx_neighbor_diff(
    const double* __restrict__ mean_img,
    double* __restrict__ diff_out,
    int H, int W
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    int y = (int)(idx / W);
    int x = (int)(idx - (size_t)y * W);
    int ym = (y > 0) ? (y - 1) : 0;
    int yp = (y + 1 < H) ? (y + 1) : (H - 1);
    int xm = (x > 0) ? (x - 1) : 0;
    int xp = (x + 1 < W) ? (x + 1) : (W - 1);

    double nbr =
        mean_img[(size_t)ym * W + xm] + mean_img[(size_t)ym * W + x] + mean_img[(size_t)ym * W + xp] +
        mean_img[(size_t)y  * W + xm] +                                 mean_img[(size_t)y  * W + xp] +
        mean_img[(size_t)yp * W + xm] + mean_img[(size_t)yp * W + x] + mean_img[(size_t)yp * W + xp];
    diff_out[idx] = mean_img[idx] - nbr * 0.125;
}

__global__ void k_sum_sum2_f64(
    const double* __restrict__ arr,
    size_t n,
    double* __restrict__ out_sum2 // [2]: sum, sum2
) {
    double s1 = 0.0, s2 = 0.0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride) {
        double v = arr[i];
        s1 += v;
        s2 += v * v;
    }
    __shared__ double sh[32];
    s1 = block_reduce_sum(s1, sh);
    __syncthreads();
    s2 = block_reduce_sum(s2, sh);
    if (threadIdx.x == 0) {
        atomicAdd(&out_sum2[0], s1);
        atomicAdd(&out_sum2[1], s2);
    }
}

__global__ void k_hotpx_mark_bad(
    const double* __restrict__ diff,
    uint8_t* __restrict__ bad_mask,
    int* __restrict__ bad_coords, // (max_bad, 2) -> (y, x)
    uint32_t* __restrict__ bad_count,
    int H, int W,
    double med,
    double thresh,
    uint32_t max_bad
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    if (bad_mask[idx] != 0u) return; // already marked (gain<=0 or all-zero dead)
    bool bad = fabs(diff[idx] - med) > thresh;
    if (bad) {
        bad_mask[idx] = 1u;
        uint32_t pos = atomicAdd(bad_count, 1u);
        if (pos < max_bad) {
            int y = (int)(idx / W);
            int x = (int)(idx - (size_t)y * W);
            bad_coords[2 * pos] = y;
            bad_coords[2 * pos + 1] = x;
        }
    }
}

// Sparse peel ring over defect pixels only: fills any remaining bad pixel
// that has >=1 already-filled 8-neighbor from the mean of those neighbors.
__global__ void k_defect_peel_step(
    float* __restrict__ frames,
    const uint8_t* __restrict__ bad_mask,      // 1 = still unfilled
    uint8_t* __restrict__ next_bad_mask,       // updated to 0 when filled
    const int* __restrict__ bad_coords,
    int n_bad, int n_frames, int H, int W,
    uint32_t* __restrict__ changed_count
) {
    int b = blockIdx.x;
    if (b >= n_bad) return;
    int y = bad_coords[2 * b];
    int x = bad_coords[2 * b + 1];
    size_t center_p = (size_t)y * W + x;
    if (bad_mask[center_p] == 0u) return;

    __shared__ int s_nbr_off[8];
    __shared__ int s_cnt;
    if (threadIdx.x == 0) {
        int cnt = 0;
        for (int dy = -1; dy <= 1; ++dy) {
            int yy = y + dy;
            if (yy < 0 || yy >= H) continue;
            for (int dx = -1; dx <= 1; ++dx) {
                if (dy == 0 && dx == 0) continue;
                int xx = x + dx;
                if (xx < 0 || xx >= W) continue;
                size_t p = (size_t)yy * W + xx;
                if (bad_mask[p] == 0u) s_nbr_off[cnt++] = (int)p;
            }
        }
        s_cnt = cnt;
        if (cnt > 0) {
            next_bad_mask[center_p] = 0u;
            atomicAdd(changed_count, 1u);
        }
    }
    __syncthreads();

    int cnt = s_cnt;
    if (cnt == 0) return;
    size_t frame_pix = (size_t)H * W;
    for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
        float* fr = frames + (size_t)t * frame_pix;
        float acc = 0.0f;
        for (int i = 0; i < cnt; ++i) {
            acc += fr[(size_t)s_nbr_off[i]];
        }
        fr[center_p] = acc / (float)cnt;
    }
}

// Sparse 4-neighbor Jacobi harmonic relaxation over defect pixels only.
__global__ void k_defect_jacobi_step(
    float* __restrict__ frames,
    const int* __restrict__ bad_coords,
    int n_bad, int n_frames, int H, int W,
    float* __restrict__ tmp_vals // (n_bad, n_frames)
) {
    int b = blockIdx.x;
    if (b >= n_bad) return;
    int y = bad_coords[2 * b];
    int x = bad_coords[2 * b + 1];
    size_t frame_pix = (size_t)H * W;
    for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
        const float* fr = frames + (size_t)t * frame_pix;
        float acc = 0.0f;
        int cnt = 0;
        if (y > 0)     { acc += fr[(size_t)(y - 1) * W + x]; cnt++; }
        if (y + 1 < H) { acc += fr[(size_t)(y + 1) * W + x]; cnt++; }
        if (x > 0)     { acc += fr[(size_t)y * W + (x - 1)]; cnt++; }
        if (x + 1 < W) { acc += fr[(size_t)y * W + (x + 1)]; cnt++; }
        tmp_vals[(size_t)b * n_frames + t] = (cnt > 0) ? (acc / (float)cnt) : fr[(size_t)y * W + x];
    }
}

__global__ void k_defect_jacobi_scatter(
    float* __restrict__ frames,
    const int* __restrict__ bad_coords,
    int n_bad, int n_frames, int H, int W,
    const float* __restrict__ tmp_vals
) {
    int b = blockIdx.x;
    if (b >= n_bad) return;
    int y = bad_coords[2 * b];
    int x = bad_coords[2 * b + 1];
    size_t frame_pix = (size_t)H * W;
    size_t p = (size_t)y * W + x;
    for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
        frames[(size_t)t * frame_pix + p] = tmp_vals[(size_t)b * n_frames + t];
    }
}

// Each block replaces one bad pixel across all frames reading ONLY valid neighbors.
__global__ void k_hotpx_replace(
    float* __restrict__ frames,
    const uint8_t* __restrict__ bad_mask,
    const int* __restrict__ bad_coords,
    int n_bad, int n_frames, int H, int W
) {
    int b = blockIdx.x;
    if (b >= n_bad) return;
    int y = bad_coords[2 * b];
    int x = bad_coords[2 * b + 1];
    size_t frame_pix = (size_t)H * W;

    // Determine valid neighborhood once in shared memory (radius 1, else radius 2)
    __shared__ int s_nbr_off[25];
    __shared__ int s_cnt;
    if (threadIdx.x == 0) {
        int cnt = 0;
        int y0 = max(0, y - 1), y1 = min(H, y + 2);
        int x0 = max(0, x - 1), x1 = min(W, x + 2);
        for (int yy = y0; yy < y1; ++yy) {
            for (int xx = x0; xx < x1; ++xx) {
                size_t p = (size_t)yy * W + xx;
                if (bad_mask[p] == 0) s_nbr_off[cnt++] = (int)p;
            }
        }
        if (cnt == 0) {
            y0 = max(0, y - 2); y1 = min(H, y + 3);
            x0 = max(0, x - 2); x1 = min(W, x + 3);
            for (int yy = y0; yy < y1; ++yy) {
                for (int xx = x0; xx < x1; ++xx) {
                    size_t p = (size_t)yy * W + xx;
                    if (bad_mask[p] == 0) s_nbr_off[cnt++] = (int)p;
                }
            }
        }
        s_cnt = cnt;
    }
    __syncthreads();

    int cnt = s_cnt;
    if (cnt == 0) return;
    size_t center_p = (size_t)y * W + x;
    for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
        float* fr = frames + (size_t)t * frame_pix;
        float acc = 0.0f;
        for (int i = 0; i < cnt; ++i) {
            acc += fr[(size_t)s_nbr_off[i]];
        }
        fr[center_p] = acc / (float)cnt;
    }
}

// Compute per-frame mean (f64 accum -> f32) and frame 0 sum/sum2 for frame0_std
__global__ void k_frame_means_and_f0_stats(
    const float* __restrict__ frames,
    double* __restrict__ frame_sums, // (N,) zeroed
    double* __restrict__ f0_sum2,    // (1,) zeroed
    int n_frames, size_t frame_pix
) {
    int t = blockIdx.y;
    if (t >= n_frames) return;
    const float* fr = frames + (size_t)t * frame_pix;
    double s1 = 0.0, s2 = 0.0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < frame_pix; i += stride) {
        double v = (double)fr[i];
        s1 += v;
        if (t == 0) s2 += v * v;
    }
    __shared__ double sh[32];
    s1 = block_reduce_sum(s1, sh);
    if (threadIdx.x == 0 && s1 != 0.0) atomicAdd(&frame_sums[t], s1);
    if (t == 0) {
        __syncthreads();
        s2 = block_reduce_sum(s2, sh);
        if (threadIdx.x == 0 && s2 != 0.0) atomicAdd(f0_sum2, s2);
    }
}

__global__ void k_finalize_frame_means(
    const double* __restrict__ frame_sums,
    float* __restrict__ frame_means,
    int n_frames, size_t frame_pix
) {
    int t = blockIdx.x * blockDim.x + threadIdx.x;
    if (t < n_frames) frame_means[t] = (float)(frame_sums[t] / (double)frame_pix);
}

// ---------------------------------------------------------------------------
// Stage 0 GPU kernels (windowing, bandpass, fine Fourier LOO refine)
// ---------------------------------------------------------------------------
__device__ __forceinline__ float tukey1d_val(int i, int n, float alpha) {
    if (alpha <= 0.0f || n <= 1) return 1.0f;
    double x = (double)i / (double)(n - 1);
    double half_a = 0.5 * (double)alpha;
    if (x < half_a) {
        return (float)(0.5 * (1.0 + cos(2.0 * M_PI / (double)alpha * (x - half_a))));
    } else if (x > 1.0 - half_a) {
        return (float)(0.5 * (1.0 + cos(2.0 * M_PI / (double)alpha * (x - 1.0 + half_a))));
    }
    return 1.0f;
}

__global__ void k_temporal_pool_frames(
    const float* __restrict__ src, // (N, frame_pix)
    float* __restrict__ dst,       // (M, frame_pix)
    int n_frames, int group_size, int n_groups, size_t frame_pix
) {
    size_t p = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    int g = blockIdx.y;
    if (p >= frame_pix || g >= n_groups) return;
    int t0 = g * group_size;
    int t1 = t0 + group_size;
    if (t1 > n_frames) t1 = n_frames;
    double acc = 0.0;
    for (int t = t0; t < t1; ++t) {
        acc += (double)src[(size_t)t * frame_pix + p];
    }
    dst[(size_t)g * frame_pix + p] = (float)(acc / (double)(t1 - t0));
}

__global__ void k_s0_sub_mean_tukey(
    const float* __restrict__ frames,
    const float* __restrict__ means,
    float* __restrict__ out,
    int n_frames, int ny, int nx, float alpha
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane = (size_t)ny * nx;
    size_t total = (size_t)n_frames * plane;
    if (idx >= total) return;
    int t = (int)(idx / plane);
    size_t rem = idx - (size_t)t * plane;
    int y = (int)(rem / nx);
    int x = (int)(rem - (size_t)y * nx);
    float w = tukey1d_val(y, ny, alpha) * tukey1d_val(x, nx, alpha);
    out[idx] = (frames[idx] - means[t]) * w;
}

inline int ngmc_next_smooth_235_even(int n) {
    if (n <= 2) return 2;
    int best = -1;
    for (int64_t p2 = 2; p2 < (int64_t)n * 2; p2 *= 2) {
        for (int64_t p3 = p2; p3 < (int64_t)n * 2; p3 *= 3) {
            int64_t p5 = p3;
            while (p5 < n) p5 *= 5;
            if (best < 0 || p5 < best) best = (int)p5;
        }
    }
    return best;
}

__global__ void k_s0_sub_mean_tukey_pad(
    const float* __restrict__ frames,
    const float* __restrict__ means,
    float* __restrict__ out,
    int n_frames, int ny_in, int nx_in, int ny_out, int nx_out, float alpha
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane_out = (size_t)ny_out * nx_out;
    size_t total = (size_t)n_frames * plane_out;
    if (idx >= total) return;
    int t = (int)(idx / plane_out);
    size_t rem = idx - (size_t)t * plane_out;
    int y = (int)(rem / nx_out);
    int x = (int)(rem - (size_t)y * nx_out);
    if (y >= ny_in || x >= nx_in) {
        out[idx] = 0.0f;
        return;
    }
    float w = tukey1d_val(y, ny_in, alpha) * tukey1d_val(x, nx_in, alpha);
    out[idx] = (frames[((size_t)t * ny_in + y) * nx_in + x] - means[t]) * w;
}

// 11-tap symmetric halfband FIR 2x anti-aliased decimation (exact CPU<->GPU parity)
__global__ void k_decim2x_aa_x(
    const float* __restrict__ src, // (B, H, W)
    float* __restrict__ tmp,       // (B, H, W2)
    int B, int H, int W, int W2
) {
    int x2 = blockIdx.x * blockDim.x + threadIdx.x;
    int y  = blockIdx.y * blockDim.y + threadIdx.y;
    int b  = blockIdx.z;
    if (x2 >= W2 || y >= H || b >= B) return;
    const float* row = src + ((size_t)b * H + y) * W;
    int x = 2 * x2;
    auto at = [&](int i) -> float {
        int c = (i < 0) ? 0 : ((i >= W) ? (W - 1) : i);
        return row[c];
    };
    float v = 0.5f * at(x)
            + 0.2985f * (at(x - 1) + at(x + 1))
            - 0.0573f * (at(x - 3) + at(x + 3))
            + 0.0088f * (at(x - 5) + at(x + 5));
    tmp[((size_t)b * H + y) * W2 + x2] = v;
}

__global__ void k_decim2x_aa_y(
    const float* __restrict__ tmp, // (B, H, W2)
    float* __restrict__ dst,       // (B, H2, W2)
    int B, int H, int H2, int W2
) {
    int x2 = blockIdx.x * blockDim.x + threadIdx.x;
    int y2 = blockIdx.y * blockDim.y + threadIdx.y;
    int b  = blockIdx.z;
    if (x2 >= W2 || y2 >= H2 || b >= B) return;
    const float* plane = tmp + (size_t)b * H * W2;
    int y = 2 * y2;
    auto at = [&](int j) -> float {
        int c = (j < 0) ? 0 : ((j >= H) ? (H - 1) : j);
        return plane[(size_t)c * W2 + x2];
    };
    float v = 0.5f * at(y)
            + 0.2985f * (at(y - 1) + at(y + 1))
            - 0.0573f * (at(y - 3) + at(y + 3))
            + 0.0088f * (at(y - 5) + at(y + 5));
    dst[((size_t)b * H2 + y2) * W2 + x2] = v;
}

// Subtract per-frame mean and zero-pad (B, ny, nx) -> (B, ny_fft, nx_fft) for smooth-FFT fixed pattern
__global__ void k_fp_pad_sub_mean(
    const float* __restrict__ src,
    const float* __restrict__ means,
    float* __restrict__ dst,
    int B, int ny, int nx, int ny_fft, int nx_fft
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane_out = (size_t)ny_fft * nx_fft;
    size_t total = (size_t)B * plane_out;
    if (idx >= total) return;
    int b = (int)(idx / plane_out);
    size_t rem = idx - (size_t)b * plane_out;
    int y = (int)(rem / nx_fft);
    int x = (int)(rem - (size_t)y * nx_fft);
    if (y >= ny || x >= nx) {
        dst[idx] = 0.0f;
    } else {
        dst[idx] = src[((size_t)b * ny + y) * nx + x] - means[b];
    }
}

// Crop top-left (ny, nx) of (ny_fft, nx_fft) inverse C2R output, scale, and accumulate sum of squares
__global__ void k_fp_crop_scale_sumsq(
    const float* __restrict__ src_pad, // (ny_fft, nx_fft)
    float* __restrict__ dst_bmap,      // (ny, nx)
    float scale,
    int ny, int nx, int nx_fft,
    double* __restrict__ sumsq_out     // (1,) zeroed
) {
    size_t frame_pix = (size_t)ny * nx;
    double acc = 0.0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < frame_pix; i += stride) {
        int y = (int)(i / nx);
        int x = (int)(i - (size_t)y * nx);
        float v = src_pad[(size_t)y * nx_fft + x] * scale;
        dst_bmap[i] = v;
        acc += (double)v * (double)v;
    }
    __shared__ double sh[32];
    acc = block_reduce_sum(acc, sh);
    if (threadIdx.x == 0 && acc != 0.0) atomicAdd(sumsq_out, acc);
}

__global__ void k_s0_build_bp(
    float* __restrict__ bp,
    float* __restrict__ bp_max_out, // single float initialized to 0
    int ny, int nx, int nfx, double ds, double pixel_size
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane = (size_t)ny * nfx;
    float val = 0.0f;
    if (idx < plane) {
        int y = (int)(idx / nfx);
        int x = (int)(idx - (size_t)y * nfx);
        if (y != 0 || x != 0) {
            int sy = (y <= (ny - 1) / 2) ? y : (y - ny);
            double ky = ((double)sy / (double)ny) / ds;
            double kx = ((double)x / (double)nx) / ds;
            double k2 = kx * kx + ky * ky;
            double min_dim = (double)((ny < nx) ? ny : nx);
            double k_hp = fmax(pixel_size / 500.0, 2.0 / (min_dim * ds));
            double k_lp = fmin(0.14, 0.35 / ds);
            double v = (1.0 - exp(-k2 / (2.0 * k_hp * k_hp))) * exp(-k2 / (2.0 * k_lp * k_lp));
            val = (float)v;
        }
        bp[idx] = val;
    }
    // Block-level max to find bp.max() (all threads participate in __syncthreads)
    __shared__ float smax[256];
    smax[threadIdx.x] = val;
    __syncthreads();
    for (int s = blockDim.x >> 1; s > 0; s >>= 1) {
        if (threadIdx.x < s && smax[threadIdx.x + s] > smax[threadIdx.x])
            smax[threadIdx.x] = smax[threadIdx.x + s];
        __syncthreads();
    }
    if (threadIdx.x == 0 && smax[0] > 0.0f) {
        // atomicMax on positive float via int reinterpret
        atomicMax((int*)bp_max_out, __float_as_int(smax[0]));
    }
}

__global__ void k_s0_fine_init_power(
    const cufftComplex* __restrict__ F_crop, // (N, n_k)
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const double* __restrict__ u_init,       // (N, 2)
    double* __restrict__ S_cross_out,        // (n_k)
    double* __restrict__ N_pow_out,          // (n_k)
    int n_frames, int n_k
) {
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= n_k) return;
    float kx = kx_arr[k];
    float ky = ky_arr[k];
    const float two_pi = (float)(2.0 * M_PI);
    double zr = 0.0, zi = 0.0, psum = 0.0;
    for (int t = 0; t < n_frames; ++t) {
        float ph = two_pi * ((float)u_init[2 * t] * kx + (float)u_init[2 * t + 1] * ky);
        float s, c;
        sincosf(ph, &s, &c);
        cufftComplex fv = F_crop[(size_t)t * n_k + k];
        float gr = fv.x * c - fv.y * s;
        float gi = fv.x * s + fv.y * c;
        zr += (double)gr;
        zi += (double)gi;
        psum += (double)gr * (double)gr + (double)gi * (double)gi;
    }
    double z2 = zr * zr + zi * zi;
    double denom = fmax(1.0, (double)n_frames * (double)(n_frames - 1));
    S_cross_out[k] = (z2 - psum) / denom;
    N_pow_out[k] = fmax(((double)n_frames * psum - z2) / denom, 1e-12);
}

__global__ void k_s0_fine_build_Z(
    const cufftComplex* __restrict__ F_crop,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const double* __restrict__ W_eff,
    const double* __restrict__ u_cur,
    float2* __restrict__ Z_out,
    double* __restrict__ obj_out, // single double zeroed
    int n_frames, int n_k
) {
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    double local_obj = 0.0;
    if (k < n_k) {
        float kx = kx_arr[k];
        float ky = ky_arr[k];
        const float two_pi = (float)(2.0 * M_PI);
        double zr = 0.0, zi = 0.0, g2 = 0.0;
        for (int t = 0; t < n_frames; ++t) {
            float ph = two_pi * ((float)u_cur[2 * t] * kx + (float)u_cur[2 * t + 1] * ky);
            float s, c;
            __sincosf(ph, &s, &c);
            cufftComplex fv = F_crop[(size_t)t * n_k + k];
            float gr = fv.x * c - fv.y * s;
            float gi = fv.x * s + fv.y * c;
            zr += (double)gr;
            zi += (double)gi;
            g2 += (double)gr * (double)gr + (double)gi * (double)gi;
        }
        Z_out[k] = make_float2((float)zr, (float)zi);
        local_obj = W_eff[k] * (zr * zr + zi * zi - g2);
    }
    __shared__ double sh[32];
    double s = block_reduce_sum(local_obj, sh);
    if (threadIdx.x == 0 && s != 0.0) atomicAdd(obj_out, s);
}

__global__ void k_s0_fine_grad(
    const cufftComplex* __restrict__ F_crop,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const float* __restrict__ W_kx,
    const float* __restrict__ W_ky,
    const double* __restrict__ u_cur,
    const float2* __restrict__ Z_in,
    double* __restrict__ grad_out, // (N, 2)
    int n_frames, int n_k
) {
    int t = blockIdx.x;
    if (t >= n_frames) return;
    float ux = (float)u_cur[2 * t];
    float uy = (float)u_cur[2 * t + 1];
    const float two_pi = (float)(2.0 * M_PI);
    const cufftComplex* Ft = F_crop + (size_t)t * n_k;
    double gx = 0.0, gy = 0.0;
    for (int k = threadIdx.x; k < n_k; k += blockDim.x) {
        float kx = kx_arr[k];
        float ky = ky_arr[k];
        float ph = two_pi * (ux * kx + uy * ky);
        float s, c;
        __sincosf(ph, &s, &c);
        cufftComplex fv = Ft[k];
        float gr = fv.x * c - fv.y * s;
        float gi = fv.x * s + fv.y * c;
        float2 zv = Z_in[k];
        float im = gi * zv.x - gr * zv.y;
        gx += (double)(im * W_kx[k]);
        gy += (double)(im * W_ky[k]);
    }
    __shared__ double sh[32];
    double sgx = block_reduce_sum(gx, sh);
    __syncthreads();
    double sgy = block_reduce_sum(gy, sh);
    if (threadIdx.x == 0) {
        grad_out[2 * t] = sgx;
        grad_out[2 * t + 1] = sgy;
    }
}

// ---------------------------------------------------------------------------
// Stage 1 fused copy+sub_mean & GPU b_map L2 norm
// ---------------------------------------------------------------------------
__global__ void k_copy_sub_mean_batch(
    const float* __restrict__ src_frames,
    const float* __restrict__ means,
    float* __restrict__ dst_buf,
    int B, size_t frame_pix
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)B * frame_pix;
    if (idx >= total) return;
    int b = (int)(idx / frame_pix);
    dst_buf[idx] = src_frames[idx] - means[b];
}

__global__ void k_scale_and_sumsq(
    float* __restrict__ arr,
    float scale,
    size_t n,
    double* __restrict__ sumsq_out // single double zeroed
) {
    double acc = 0.0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride) {
        float v = arr[i] * scale;
        arr[i] = v;
        double dv = (double)v;
        acc += dv * dv;
    }
    __shared__ double sh[32];
    acc = block_reduce_sum(acc, sh);
    if (threadIdx.x == 0 && acc != 0.0) atomicAdd(sumsq_out, acc);
}

// ---------------------------------------------------------------------------
// Stage 2 active-k compaction + shared-memory Z kernel + GPU scalar obj reduce
// ---------------------------------------------------------------------------
__global__ void k_compact_stage2_meta(
    const float* __restrict__ kx_in,
    const float* __restrict__ ky_in,
    const float* __restrict__ da_in,
    const float* __restrict__ W_in,
    const int* __restrict__ act_idx,
    float* __restrict__ kx_out,
    float* __restrict__ ky_out,
    float* __restrict__ da_out,
    float* __restrict__ W_out,
    int n_frames, int n_k_full, int n_k_act
) {
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= n_k_act) return;
    int src = act_idx[k];
    kx_out[k] = kx_in[src];
    ky_out[k] = ky_in[src];
    W_out[k] = W_in[src];
    for (int t = 0; t < n_frames; ++t) {
        da_out[(size_t)t * n_k_act + k] = da_in[(size_t)t * n_k_full + src];
    }
}

__global__ void k_compact_stage2_F(
    const cufftComplex* __restrict__ F_in, // (W*N, n_k_full)
    const int* __restrict__ act_idx,
    cufftComplex* __restrict__ F_out,      // (W*N, n_k_act)
    int n_planes, int n_k_full, int n_k_act
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)n_planes * n_k_act;
    if (idx >= total) return;
    size_t p = idx / n_k_act;
    int k = (int)(idx - p * n_k_act);
    F_out[idx] = F_in[p * n_k_full + act_idx[k]];
}

__global__ void k_stage2_build_Z_fast(
    const cufftComplex* __restrict__ F,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const float* __restrict__ dose_amp,
    const float* __restrict__ W_eff,
    const double* __restrict__ u_wt,
    const double* __restrict__ rho_wt,
    float2* __restrict__ Z_out,
    double* __restrict__ obj_scalar, // single double zeroed
    int n_tiles, int n_frames, int n_k
) {
    int w = blockIdx.y;
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (w >= n_tiles) return;

    // Cache this tile's per-frame (ux, uy, rho) in shared memory (up to 128 frames)
    __shared__ float s_ux[128];
    __shared__ float s_uy[128];
    __shared__ double s_rho[128];
    const double* uw = u_wt + (size_t)w * n_frames * 2;
    const double* rw = rho_wt + (size_t)w * n_frames;
    if (n_frames <= 128) {
        for (int t = threadIdx.x; t < n_frames; t += blockDim.x) {
            s_ux[t] = (float)uw[2 * t];
            s_uy[t] = (float)uw[2 * t + 1];
            s_rho[t] = rw[t];
        }
        __syncthreads();
    }

    double local_obj = 0.0;
    if (k < n_k) {
        const size_t tile_stride = (size_t)n_frames * n_k;
        const cufftComplex* Fw = F + (size_t)w * tile_stride;
        float2* Zw = Z_out + (size_t)w * n_k;

        float kx = kx_arr[k];
        float ky = ky_arr[k];
        double z_re = 0.0;
        double z_im = 0.0;
        double g2_sum = 0.0;
        const float two_pi = (float)(2.0 * M_PI);
        for (int t = 0; t < n_frames; ++t) {
            float ux = (n_frames <= 128) ? s_ux[t] : (float)uw[2 * t];
            float uy = (n_frames <= 128) ? s_uy[t] : (float)uw[2 * t + 1];
            double r = (n_frames <= 128) ? s_rho[t] : rw[t];
            float ph = two_pi * (kx * ux + ky * uy);
            float s, c;
            __sincosf(ph, &s, &c);
            double scale = r * (double)dose_amp[(size_t)t * n_k + k];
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
        atomicAdd(obj_scalar, sum_obj);
    }
}

// Compute u_wt (W, N, 2) on GPU from theta (2*(ng + Ms*Rt)), Q (N, ng), Psi (N, Rt), Phi_s (W, Ms)
__global__ void k_stage2_eval_u_wt(
    const double* __restrict__ theta,
    const double* __restrict__ Q,     // (N, ng)
    const double* __restrict__ Psi,   // (N, Rt)
    const double* __restrict__ Phi_s, // (W, Ms)
    double* __restrict__ u_wt,        // (W, N, 2)
    int W, int N, int ng, int Ms, int Rt
) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= W * N) return;
    int w = idx / N;
    int t = idx - w * N;
    int na = ng + Ms * Rt;
    const double* qt = Q + (size_t)t * ng;
    const double* pt = Psi + (size_t)t * Rt;
    const double* phiw = Phi_s + (size_t)w * Ms;

    for (int axis = 0; axis < 2; ++axis) {
        const double* th_g = theta + (size_t)axis * na;
        const double* th_l = th_g + ng;
        double val = 0.0;
        for (int j = 0; j < ng; ++j) val += qt[j] * th_g[j];
        for (int m = 0; m < Ms; ++m) {
            double pm = phiw[m];
            const double* lm = th_l + (size_t)m * Rt;
            double lsum = 0.0;
            for (int r = 0; r < Rt; ++r) lsum += lm[r] * pt[r];
            val += pm * lsum;
        }
        u_wt[(size_t)idx * 2 + axis] = val;
    }
}

// Fast Stage 2 gradient (+ optional scores) kernel: skips score accumulation when need_scores == 0.
__global__ void k_stage2_grad_fast(
    const cufftComplex* __restrict__ F,
    const float* __restrict__ kx_arr,
    const float* __restrict__ ky_arr,
    const float* __restrict__ dose_amp,
    const float* __restrict__ W_eff,
    const double* __restrict__ u_wt,
    const double* __restrict__ rho_wt,
    const float2* __restrict__ Z_in,
    double* __restrict__ grad_u,
    double* __restrict__ scores_wt, // NULL if !need_scores
    int n_tiles, int n_frames, int n_k, int need_scores
) {
    int wt = blockIdx.x;
    int w = wt / n_frames;
    int t = wt - w * n_frames;
    if (w >= n_tiles) return;

    float ux_f = (float)u_wt[(size_t)wt * 2];
    float uy_f = (float)u_wt[(size_t)wt * 2 + 1];
    double r = rho_wt[wt];

    const cufftComplex* Fwt = F + ((size_t)w * n_frames + t) * n_k;
    const float* a_t = dose_amp + (size_t)t * n_k;
    const float2* Zw = Z_in + (size_t)w * n_k;

    double gx = 0.0;
    double gy = 0.0;
    double sc = 0.0;
    const double neg_4pi = -4.0 * M_PI;
    const float two_pi = (float)(2.0 * M_PI);

    for (int k = threadIdx.x; k < n_k; k += blockDim.x) {
        float kx = kx_arr[k];
        float ky = ky_arr[k];
        float ph = two_pi * (kx * ux_f + ky * uy_f);
        float s, c;
        __sincosf(ph, &s, &c);
        double scale = r * (double)a_t[k];
        cufftComplex fv = Fwt[k];
        double gr = scale * ((double)fv.x * (double)c - (double)fv.y * (double)s);
        double gi = scale * ((double)fv.x * (double)s + (double)fv.y * (double)c);
        float2 zv = Zw[k];
        double zr = (double)zv.x;
        double zi = (double)zv.y;

        double prod_im = gi * zr - gr * zi;
        double w_val = (double)W_eff[k];
        double w_im = neg_4pi * w_val * prod_im;
        gx += w_im * (double)kx;
        gy += w_im * (double)ky;
        if (need_scores) {
            double prod_re = gr * zr + gi * zi;
            sc += w_val * (prod_re - (gr * gr + gi * gi));
        }
    }

    __shared__ double sh[32];
    double sum_gx = block_reduce_sum(gx, sh);
    __syncthreads();
    double sum_gy = block_reduce_sum(gy, sh);
    if (threadIdx.x == 0) {
        grad_u[(size_t)wt * 2] = sum_gx;
        grad_u[(size_t)wt * 2 + 1] = sum_gy;
    }
    if (need_scores) {
        __syncthreads();
        double sum_sc = block_reduce_sum(sc, sh);
        if (threadIdx.x == 0) {
            scores_wt[wt] = sum_sc;
        }
    }
}

// 1D separable phase tables for fixed-pattern accumulation (eliminates 99.9% of sincos calls)
__global__ void k_fp_build_phase_1d(
    const double* __restrict__ shifts, // (B, 2)
    double2* __restrict__ ex_out,      // (B, nfx)
    double2* __restrict__ ey_out,      // (B, ny)
    int B, int ny, int nx, int nfx
) {
    int b = blockIdx.y;
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    if (i < nfx) {
        double kx = (double)i / (double)nx;
        double ph = 2.0 * M_PI * kx * shifts[2 * b];
        double s, c;
        sincos(ph, &s, &c);
        ex_out[(size_t)b * nfx + i] = make_double2(c, s);
    }
    if (i < ny) {
        int sy = (i < (ny + 1) / 2) ? i : (i - ny);
        double ky = (double)sy / (double)ny;
        double ph = 2.0 * M_PI * ky * shifts[2 * b + 1];
        double s, c;
        sincos(ph, &s, &c);
        ey_out[(size_t)b * ny + i] = make_double2(c, s);
    }
}

// Separable-phase fixed-pattern accumulator (exact fp64, zero per-pixel trig)
__global__ void k_fp_accum_batch_sep(
    const cufftComplex* __restrict__ F_batch, // (B, ny, nfx)
    const double2* __restrict__ ex_tab,       // (B, nfx)
    const double2* __restrict__ ey_tab,       // (B, ny)
    float2* __restrict__ Y_det,
    float2* __restrict__ Y_aligned,
    float* __restrict__ P_sum,
    float2* __restrict__ M_acc,
    int B, int ny, int nfx
) {
    size_t k = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t plane = (size_t)ny * nfx;
    if (k >= plane) return;
    int y = (int)(k / nfx);
    int x = (int)(k - (size_t)y * nfx);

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

        double2 ex = ex_tab[(size_t)b * nfx + x];
        double2 ey = ey_tab[(size_t)b * ny + y];
        double c = ex.x * ey.x - ex.y * ey.y;
        double s = ex.x * ey.y + ex.y * ey.x;
        ya_r += fr * c - fi * s;
        ya_i += fr * s + fi * c;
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

// Compute b_map mean per tile ONCE (avoids reading b_map N times in k_tile_mean_fp)
__global__ void k_bmap_tile_mean(
    const float* __restrict__ b_map,
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    double* __restrict__ bmap_means, // (batch_tiles,)
    int tile_offset, int batch_tiles, int W, int th, int tw
) {
    int b = blockIdx.x;
    if (b >= batch_tiles) return;
    int y0 = y0s[tile_offset + b];
    int x0 = x0s[tile_offset + b];
    double acc = 0.0;
    for (int dy = threadIdx.y; dy < th; dy += blockDim.y) {
        const float* row = b_map + (size_t)(y0 + dy) * W + x0;
        for (int dx = threadIdx.x; dx < tw; dx += blockDim.x) {
            acc += (double)row[dx];
        }
    }
    int tid = threadIdx.y * blockDim.x + threadIdx.x;
    int lane = tid & 31;
    int wid = tid >> 5;
    acc = warp_reduce_sum(acc);
    __shared__ double sh[32];
    if (lane == 0) sh[wid] = acc;
    __syncthreads();
    int n_warps = (blockDim.x * blockDim.y + 31) >> 5;
    double v = (tid < n_warps) ? sh[lane] : 0.0;
    if (wid == 0) v = warp_reduce_sum(v);
    if (tid == 0) bmap_means[b] = v / (double)(th * tw);
}

// 2D-block zero-division tile mean kernel (reads frames only, subtracts precomputed bmap mean)
__global__ void k_tile_mean_2d(
    const float* __restrict__ frames,
    const double* __restrict__ bmap_means, // NULL or (batch_tiles,)
    const int* __restrict__ y0s,
    const int* __restrict__ x0s,
    float* __restrict__ means,             // (batch_tiles * n_frames)
    int tile_offset, int batch_tiles, int n_frames, int H, int W, int th, int tw
) {
    int idx = blockIdx.x;
    int b = idx / n_frames;
    int t = idx - b * n_frames;
    int y0 = y0s[tile_offset + b];
    int x0 = x0s[tile_offset + b];
    const float* frame = frames + (size_t)t * H * W;
    double acc = 0.0;
    if (((tw & 3) == 0) && (((uintptr_t)(frame + (size_t)y0 * W + x0) & 15) == 0) && ((W & 3) == 0)) {
        int tw4 = tw >> 2;
        for (int dy = threadIdx.y; dy < th; dy += blockDim.y) {
            const float4* row4 = reinterpret_cast<const float4*>(frame + (size_t)(y0 + dy) * W + x0);
            for (int dx4 = threadIdx.x; dx4 < tw4; dx4 += blockDim.x) {
                float4 v4 = row4[dx4];
                acc += (double)v4.x + (double)v4.y + (double)v4.z + (double)v4.w;
            }
        }
    } else {
        for (int dy = threadIdx.y; dy < th; dy += blockDim.y) {
            const float* row = frame + (size_t)(y0 + dy) * W + x0;
            for (int dx = threadIdx.x; dx < tw; dx += blockDim.x) {
                acc += (double)__ldg(row + dx);
            }
        }
    }
    int tid = threadIdx.y * blockDim.x + threadIdx.x;
    int lane = tid & 31;
    int wid = tid >> 5;
    acc = warp_reduce_sum(acc);
    __shared__ double sh[32];
    if (lane == 0) sh[wid] = acc;
    __syncthreads();
    int n_warps = (blockDim.x * blockDim.y + 31) >> 5;
    double v = (tid < n_warps) ? sh[lane] : 0.0;
    if (wid == 0) v = warp_reduce_sum(v);
    if (tid == 0) {
        double m = v / (double)(th * tw);
        if (bmap_means != nullptr) m -= bmap_means[b];
        means[idx] = (float)m;
    }
}

// Project grad_u (W, N, 2) -> grad_theta (2*(ng + Ms*Rt)) on GPU
__global__ void k_stage2_proj_grad(
    const double* __restrict__ grad_u, // (W, N, 2)
    const double* __restrict__ Q,      // (N, ng)
    const double* __restrict__ Psi,    // (N, Rt)
    const double* __restrict__ Phi_s,  // (W, Ms)
    double* __restrict__ grad_theta,   // (2*na)
    int W, int N, int ng, int Ms, int Rt
) {
    int p = blockIdx.x;
    int na = ng + Ms * Rt;
    if (p >= 2 * na) return;
    int axis = (p < na) ? 0 : 1;
    int lp = (p < na) ? p : (p - na);

    double acc = 0.0;
    if (lp < ng) {
        // Global param j = lp: sum_{w, t} Q[t, j] * grad_u[w, t, axis]
        int total = W * N;
        for (int i = threadIdx.x; i < total; i += blockDim.x) {
            int t = i % N;
            acc += Q[(size_t)t * ng + lp] * grad_u[(size_t)i * 2 + axis];
        }
    } else {
        // Local param (m, r): sum_{w, t} Phi_s[w, m] * Psi[t, r] * grad_u[w, t, axis]
        int lr = lp - ng;
        int m = lr / Rt;
        int r = lr - m * Rt;
        int total = W * N;
        for (int i = threadIdx.x; i < total; i += blockDim.x) {
            int w = i / N;
            int t = i - w * N;
            acc += Phi_s[(size_t)w * Ms + m] * Psi[(size_t)t * Rt + r] * grad_u[(size_t)i * 2 + axis];
        }
    }
    __shared__ double sh[32];
    acc = block_reduce_sum(acc, sh);
    if (threadIdx.x == 0) grad_theta[p] = acc;
}

// ---------------------------------------------------------------------------
// Stage 3 optimized Fourier combine + GPU coverage mask + GPU MRC stats
// ---------------------------------------------------------------------------
// Precompute normalized H_norm[t, k] = H_dose[t, k] * sqrt(N) / sqrt(sum_s H_dose[s, k]^2 + 1e-12)
// once per batch so default Stage 3 (use_vel==0 && use_unc==0) skips H2_sum and sqrtf per tile!
__global__ void k_stage3_build_hnorm(
    const float* __restrict__ H_dose, // (N, plane)
    float* __restrict__ H_norm,       // (N, plane)
    int n_frames, size_t plane
) {
    size_t k = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= plane) return;
    float h2 = 0.0f;
    for (int t = 0; t < n_frames; ++t) {
        float h = H_dose[(size_t)t * plane + k];
        h2 += h * h;
    }
    float norm = sqrtf((float)n_frames) / sqrtf(h2 + 1e-12f);
    for (int t = 0; t < n_frames; ++t) {
        H_norm[(size_t)t * plane + k] = H_dose[(size_t)t * plane + k] * norm;
    }
}

// 1D separable Hermitian-exact phase tables for Stage 3 (eliminates 2B+ trig calls per movie!)
__global__ void k_stage3_build_phase_1d(
    const float* __restrict__ u_frac, // (B, N, 2)
    float2* __restrict__ mx_out,      // (B*N, nfx)
    float2* __restrict__ my_out,      // (B*N, fft_size)
    int bn, int fft_size, int nfx
) {
    int bt = blockIdx.y;
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (bt >= bn) return;
    const float two_pi = 2.0f * (float)M_PI;
    if (i < nfx) {
        float ux = u_frac[2 * bt];
        float c, s;
        if (i == nfx - 1) {
            c = cosf((float)M_PI * ux);
            s = 0.0f;
        } else {
            float kx = (float)i / (float)fft_size;
            __sincosf(two_pi * kx * ux, &s, &c);
        }
        mx_out[(size_t)bt * nfx + i] = make_float2(c, s);
    }
    if (i < fft_size) {
        float uy = u_frac[2 * bt + 1];
        float c, s;
        if (i == fft_size / 2) {
            c = cosf((float)M_PI * uy);
            s = 0.0f;
        } else {
            int sy = (i < fft_size / 2) ? i : (i - fft_size);
            float ky = (float)sy / (float)fft_size;
            __sincosf(two_pi * ky * uy, &s, &c);
        }
        my_out[(size_t)bt * fft_size + i] = make_float2(c, s);
    }
}

// Zero-trig, zero-branch default Stage 3 Fourier combine (use_vel==0 && use_unc==0)
__global__ void k_stage3_combine_fourier_sep_pure(
    const cufftComplex* __restrict__ F_stack, // (B, N, fft_size, nfx)
    const float* __restrict__ H_norm,         // (N, fft_size, nfx) pre-normalized!
    const float2* __restrict__ mx_tab,        // (B, N, nfx)
    const float2* __restrict__ my_tab,        // (B, N, fft_size)
    cufftComplex* __restrict__ F_out_nodw,    // (B, fft_size, nfx)
    cufftComplex* __restrict__ F_out_dw,      // (B, fft_size, nfx)
    int batch_tiles, int n_frames, int fft_size, int nfx
) {
    int kx_i = blockIdx.x * blockDim.x + threadIdx.x;
    int ky_i = blockIdx.y;
    int b = blockIdx.z;
    if (kx_i >= nfx || ky_i >= fft_size || b >= batch_tiles) return;

    size_t plane = (size_t)fft_size * nfx;
    size_t k = (size_t)ky_i * nfx + kx_i;
    size_t out_idx = (size_t)b * plane + k;

    float nodw_re = 0.0f, nodw_im = 0.0f;
    float dw_re = 0.0f, dw_im = 0.0f;

    size_t bt_base = (size_t)b * n_frames;
    for (int t = 0; t < n_frames; ++t) {
        size_t bt = bt_base + t;
        float2 mx = mx_tab[bt * nfx + kx_i];
        float2 my = my_tab[bt * fft_size + ky_i];
        float c = mx.x * my.x - mx.y * my.y;
        float s = mx.y * my.x + mx.x * my.y;
        cufftComplex fv = F_stack[bt * plane + k];
        float sr = fv.x * c - fv.y * s;
        float si = fv.x * s + fv.y * c;

        nodw_re += sr;
        nodw_im += si;

        float H = H_norm[(size_t)t * plane + k];
        dw_re += H * sr;
        dw_im += H * si;
    }

    F_out_nodw[out_idx].x = nodw_re;
    F_out_nodw[out_idx].y = nodw_im;
    F_out_dw[out_idx].x = dw_re;
    F_out_dw[out_idx].y = dw_im;
}

__global__ void k_stage3_combine_fourier_fast(
    const cufftComplex* __restrict__ F_stack, // (B, N, fft_size, nfx)
    const float* __restrict__ H_dose,         // (N, fft_size, nfx)
    const float* __restrict__ u_frac,         // (B, N, 2)
    const float* __restrict__ vel,            // (B, N, 2)
    const float* __restrict__ cov3,           // (B, N, 3)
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
    const bool is_nyq_x = (kx_i == nfx - 1);
    const bool is_nyq_y = (ky_i == fft_size / 2);
    const bool is_interior = (!is_nyq_x && !is_nyq_y);

    float nodw_re = 0.0f, nodw_im = 0.0f;
    float dw_re = 0.0f, dw_im = 0.0f;
    float H2_sum = 0.0f;

    const float two_pi = 2.0f * (float)M_PI;
    const float neg_2pi2 = -2.0f * (float)(M_PI * M_PI);
    const float kx2 = kx * kx;
    const float kxy2 = 2.0f * kx * ky;
    const float ky2 = ky * ky;

    for (int t = 0; t < n_frames; ++t) {
        size_t bt = (size_t)b * n_frames + t;
        float ux = u_frac[2 * bt];
        float uy = u_frac[2 * bt + 1];
        float c, s;
        if (is_interior) {
            __sincosf(two_pi * (kx * ux + ky * uy), &s, &c);
        } else {
            float sx_p, cx_p, sy_p, cy_p;
            if (is_nyq_x) { cx_p = cosf((float)M_PI * ux); sx_p = 0.0f; }
            else { __sincosf(two_pi * kx * ux, &sx_p, &cx_p); }
            if (is_nyq_y) { cy_p = cosf((float)M_PI * uy); sy_p = 0.0f; }
            else { __sincosf(two_pi * ky * uy, &sy_p, &cy_p); }
            c = cx_p * cy_p - sx_p * sy_p;
            s = sx_p * cy_p + cx_p * sy_p;
        }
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
            float quad = kx2 * cov3[3 * bt] + kxy2 * cov3[3 * bt + 1] + ky2 * cov3[3 * bt + 2];
            if (quad > 0.0f) H *= expf(neg_2pi2 * quad);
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

__global__ void k_coverage_mask_f32(
    const float* __restrict__ u_grid, // (N, gy, gx, 2)
    float* __restrict__ cov_out,      // (H, W)
    int n_frames, int H, int W, int gy, int gx, int my, int mx
) {
    size_t idx = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    size_t total = (size_t)H * W;
    if (idx >= total) return;
    int y = (int)(idx / W);
    int x = (int)(idx - (size_t)y * W);
    if (y >= my && y < H - my && x >= mx && x < W - mx) {
        cov_out[idx] = 1.0f;
        return;
    }
    double fy = (double)y * ((double)(gy - 1) / fmax(1.0, (double)(H - 1)));
    double fx = (double)x * ((double)(gx - 1) / fmax(1.0, (double)(W - 1)));
    int iy0 = max(0, min(gy - 2, (int)floor(fy)));
    int ix0 = max(0, min(gx - 2, (int)floor(fx)));
    float wy = (float)(fy - (double)iy0);
    float wx = (float)(fx - (double)ix0);
    float w00 = (1.0f - wy) * (1.0f - wx);
    float w01 = (1.0f - wy) * wx;
    float w10 = wy * (1.0f - wx);
    float w11 = wy * wx;

    int i00 = (iy0 * gx + ix0) * 2;
    int i01 = (iy0 * gx + ix0 + 1) * 2;
    int i10 = ((iy0 + 1) * gx + ix0) * 2;
    int i11 = ((iy0 + 1) * gx + ix0 + 1) * 2;
    size_t gstride = (size_t)gy * gx * 2;
    float fx_p = (float)x;
    float fy_p = (float)y;
    float xlim = (float)(W - 1);
    float ylim = (float)(H - 1);

    int hits = 0;
    for (int t = 0; t < n_frames; ++t) {
        const float* ug = u_grid + (size_t)t * gstride;
        float ux = __fadd_rn(__fadd_rn(__fmul_rn(w00, ug[i00]), __fmul_rn(w01, ug[i01])),
                             __fadd_rn(__fmul_rn(w10, ug[i10]), __fmul_rn(w11, ug[i11])));
        float uy = __fadd_rn(__fadd_rn(__fmul_rn(w00, ug[i00 + 1]), __fmul_rn(w01, ug[i01 + 1])),
                             __fadd_rn(__fmul_rn(w10, ug[i10 + 1]), __fmul_rn(w11, ug[i11 + 1])));
        float sx = __fadd_rn(fx_p, ux);
        float sy = __fadd_rn(fy_p, uy);
        if (sx >= 0.0f && sx <= xlim && sy >= 0.0f && sy <= ylim) hits++;
    }
    cov_out[idx] = (float)hits / (float)n_frames;
}

// Fast 1-pass min/max/sum/shifted-sum2 image stats on GPU (zero extra sync!)
__global__ void k_image_stats_reduce(
    const float* __restrict__ img,
    size_t n,
    uint32_t* __restrict__ out_minmax, // [2]: min (init 0xffffffff), max (init 0)
    double* __restrict__ out_sum_var   // [3]: sum, sum_sq_shifted, ref_val (zeroed)
) {
    double ref_val = (double)img[0];
    if (blockIdx.x == 0 && threadIdx.x == 0) out_sum_var[2] = ref_val;
    float lo = FLT_MAX, hi = -FLT_MAX;
    double s1 = 0.0, s2 = 0.0;
    size_t stride = (size_t)gridDim.x * blockDim.x;
    for (size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride) {
        float v = img[i];
        if (v < lo) lo = v;
        if (v > hi) hi = v;
        double dv = (double)v;
        s1 += dv;
        double d = dv - ref_val;
        s2 += d * d;
    }
    __shared__ float slo[256], shi[256];
    slo[threadIdx.x] = lo;
    shi[threadIdx.x] = hi;
    __syncthreads();
    for (int s = blockDim.x >> 1; s > 0; s >>= 1) {
        if (threadIdx.x < s) {
            if (slo[threadIdx.x + s] < slo[threadIdx.x]) slo[threadIdx.x] = slo[threadIdx.x + s];
            if (shi[threadIdx.x + s] > shi[threadIdx.x]) shi[threadIdx.x] = shi[threadIdx.x + s];
        }
        __syncthreads();
    }
    __shared__ double sh[32];
    s1 = block_reduce_sum(s1, sh);
    __syncthreads();
    s2 = block_reduce_sum(s2, sh);
    if (threadIdx.x == 0) {
        uint32_t u_lo = float_to_sortable(slo[0]);
        uint32_t u_hi = float_to_sortable(shi[0]);
        atomicMin(&out_minmax[0], u_lo);
        atomicMax(&out_minmax[1], u_hi);
        atomicAdd(&out_sum_var[0], s1);
        atomicAdd(&out_sum_var[1], s2);
    }
}

// Helper: compute exact median of double[n] on GPU via 6-pass 11-bit radix select
inline int gpu_exact_median_f64(
    const double* d_data,
    size_t n,
    int do_abs,
    double center,
    DeviceBuf<uint32_t>& d_hist,
    PinnedBuf<uint32_t>& h_hist,
    cudaStream_t stream,
    double* out_med
) {
    if (n == 0) { *out_med = 0.0; return 0; }
    CUDA_CHECK(d_hist.ensure(4096));
    CUDA_CHECK(h_hist.ensure(4096));

    const size_t k_lo_global = (n - 1) / 2;
    const size_t k_hi_global = n / 2;
    size_t rem_lo = k_lo_global;
    size_t rem_hi = k_hi_global;
    uint64_t prefix_lo = 0, prefix_hi = 0;
    bool is_split = false;

    const int shifts[6] = {53, 42, 31, 20, 9, 0};
    const uint32_t masks[6] = {0x7ffu, 0x7ffu, 0x7ffu, 0x7ffu, 0x7ffu, 0x1ffu};
    const int prev_shifts[6] = {64, 53, 42, 31, 20, 9};
    const int blocks = 256;
    const int threads = 256;

    for (int pass = 0; pass < 6; ++pass) {
        int nbins = (int)masks[pass] + 1;
        size_t hist_elems = is_split ? (size_t)(2 * nbins) : (size_t)nbins;
        CUDA_CHECK(cudaMemsetAsync(d_hist.ptr, 0, hist_elems * sizeof(uint32_t), stream));
        size_t sh_bytes = hist_elems * sizeof(uint32_t);
        k_radix_hist_f64<<<blocks, threads, sh_bytes, stream>>>(
            d_data, n, do_abs, center,
            shifts[pass], masks[pass], prev_shifts[pass],
            prefix_lo, prefix_hi, is_split ? 1 : 0,
            d_hist.ptr, d_hist.ptr + nbins
        );
        CUDA_CHECK(cudaGetLastError());
        CUDA_CHECK(cudaMemcpyAsync(h_hist.ptr, d_hist.ptr, hist_elems * sizeof(uint32_t),
                                   cudaMemcpyDeviceToHost, stream));
        CUDA_CHECK(cudaStreamSynchronize(stream));

        if (!is_split) {
            size_t acc = 0;
            uint32_t b_lo = 0, b_hi = 0;
            bool found_lo = false;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[b];
                if (!found_lo && acc + c > rem_lo) {
                    b_lo = (uint32_t)b;
                    rem_lo -= acc;
                    found_lo = true;
                }
                if (acc + c > rem_hi) {
                    b_hi = (uint32_t)b;
                    rem_hi -= acc;
                    break;
                }
                acc += c;
            }
            int bits = (pass < 5) ? 11 : 9;
            prefix_lo = (prefix_lo << bits) | (uint64_t)b_lo;
            prefix_hi = (prefix_hi << bits) | (uint64_t)b_hi;
            if (b_lo != b_hi) is_split = true;
        } else {
            int bits = (pass < 5) ? 11 : 9;
            size_t acc0 = 0;
            uint32_t b_lo = 0;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[b];
                if (acc0 + c > rem_lo) { b_lo = (uint32_t)b; rem_lo -= acc0; break; }
                acc0 += c;
            }
            size_t acc1 = 0;
            uint32_t b_hi = 0;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[nbins + b];
                if (acc1 + c > rem_hi) { b_hi = (uint32_t)b; rem_hi -= acc1; break; }
                acc1 += c;
            }
            prefix_lo = (prefix_lo << bits) | (uint64_t)b_lo;
            prefix_hi = (prefix_hi << bits) | (uint64_t)b_hi;
        }
    }

    double v_lo = sortable_to_double(prefix_lo);
    double v_hi = sortable_to_double(prefix_hi);
    *out_med = 0.5 * (v_lo + v_hi);
    return 0;
}

// Helper: exact median of |F[0..n_frames-1, k]| where bp[k] > bp_thresh (3-pass 11-bit fp32 radix select)
inline int gpu_exact_median_f32_passband(
    const cufftComplex* d_F0,
    const float* d_bp,
    size_t spec_pix,
    int n_frames,
    float bp_thresh,
    DeviceBuf<uint32_t>& d_hist,
    PinnedBuf<uint32_t>& h_hist,
    cudaStream_t stream,
    float* out_med
) {
    CUDA_CHECK(d_hist.ensure(4097));
    CUDA_CHECK(h_hist.ensure(4097));
    const int shifts[3] = {21, 10, 0};
    const uint32_t masks[3] = {0x7ffu, 0x7ffu, 0x3ffu};
    const int prev_shifts[3] = {32, 21, 10};
    const int blocks = 128;
    const int threads = 256;

    size_t total_cnt = 0;
    size_t rem_lo = 0, rem_hi = 0;
    uint32_t prefix_lo = 0, prefix_hi = 0;
    bool is_split = false;

    for (int pass = 0; pass < 3; ++pass) {
        int nbins = (int)masks[pass] + 1;
        size_t hist_elems = is_split ? (size_t)(2 * nbins) : (size_t)nbins;
        size_t copy_elems = (pass == 0) ? (hist_elems + 1) : hist_elems;
        CUDA_CHECK(cudaMemsetAsync(d_hist.ptr, 0, copy_elems * sizeof(uint32_t), stream));
        k_radix_hist_f32_masked_mag<<<blocks, threads, hist_elems * sizeof(uint32_t), stream>>>(
            d_F0, d_bp, spec_pix, n_frames, bp_thresh,
            shifts[pass], masks[pass], prev_shifts[pass],
            prefix_lo, prefix_hi, is_split ? 1 : 0,
            d_hist.ptr, d_hist.ptr + nbins,
            (pass == 0) ? (d_hist.ptr + hist_elems) : nullptr
        );
        CUDA_CHECK(cudaGetLastError());
        CUDA_CHECK(cudaMemcpyAsync(h_hist.ptr, d_hist.ptr, copy_elems * sizeof(uint32_t),
                                   cudaMemcpyDeviceToHost, stream));
        CUDA_CHECK(cudaStreamSynchronize(stream));

        if (pass == 0) {
            total_cnt = (size_t)h_hist.ptr[hist_elems];
            if (total_cnt == 0) { *out_med = 1.0f; return 0; }
            rem_lo = (total_cnt - 1) / 2;
            rem_hi = total_cnt / 2;
        }
        int bits = (pass < 2) ? 11 : 10;
        if (!is_split) {
            size_t acc = 0;
            uint32_t b_lo = 0, b_hi = 0;
            bool found_lo = false;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[b];
                if (!found_lo && acc + c > rem_lo) { b_lo = (uint32_t)b; rem_lo -= acc; found_lo = true; }
                if (acc + c > rem_hi) { b_hi = (uint32_t)b; rem_hi -= acc; break; }
                acc += c;
            }
            prefix_lo = (prefix_lo << bits) | b_lo;
            prefix_hi = (prefix_hi << bits) | b_hi;
            if (b_lo != b_hi) is_split = true;
        } else {
            size_t acc0 = 0; uint32_t b_lo = 0;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[b];
                if (acc0 + c > rem_lo) { b_lo = (uint32_t)b; rem_lo -= acc0; break; }
                acc0 += c;
            }
            size_t acc1 = 0; uint32_t b_hi = 0;
            for (int b = 0; b < nbins; ++b) {
                uint32_t c = h_hist.ptr[nbins + b];
                if (acc1 + c > rem_hi) { b_hi = (uint32_t)b; rem_hi -= acc1; break; }
                acc1 += c;
            }
            prefix_lo = (prefix_lo << bits) | b_lo;
            prefix_hi = (prefix_hi << bits) | b_hi;
        }
    }
    *out_med = 0.5f * (sortable_to_float(prefix_lo) + sortable_to_float(prefix_hi));
    return 0;
}

// Helper: enqueue image stats reduction asynchronously (no sync!)
inline int gpu_image_stats_enqueue(
    const float* d_img,
    size_t n,
    uint32_t* d_mm2,
    double* d_sv3,
    uint32_t* h_mm2,
    double* h_sv3,
    cudaStream_t stream
) {
    h_mm2[0] = 0xffffffffu;
    h_mm2[1] = 0x00000000u;
    CUDA_CHECK(cudaMemcpyAsync(d_mm2, h_mm2, 2 * sizeof(uint32_t), cudaMemcpyHostToDevice, stream));
    CUDA_CHECK(cudaMemsetAsync(d_sv3, 0, 3 * sizeof(double), stream));
    k_image_stats_reduce<<<256, 256, 0, stream>>>(d_img, n, d_mm2, d_sv3);
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaMemcpyAsync(h_mm2, d_mm2, 2 * sizeof(uint32_t), cudaMemcpyDeviceToHost, stream));
    CUDA_CHECK(cudaMemcpyAsync(h_sv3, d_sv3, 3 * sizeof(double), cudaMemcpyDeviceToHost, stream));
    return 0;
}

inline void gpu_image_stats_finalize(size_t n, const uint32_t* h_mm2, const double* h_sv3, float out_stats4[4]) {
    double mean = h_sv3[0] / (double)n;
    double ref = h_sv3[2];
    double d_shift = mean - ref;
    double var = fmax(0.0, h_sv3[1] / (double)n - d_shift * d_shift);
    out_stats4[0] = sortable_to_float(h_mm2[0]);
    out_stats4[1] = sortable_to_float(h_mm2[1]);
    out_stats4[2] = (float)mean;
    out_stats4[3] = (float)sqrt(var);
}

} // namespace ngmc_res

// ---------------------------------------------------------------------------
// Upgraded Resident MovieGPUSession (reusable across movies!)
// ---------------------------------------------------------------------------
struct MovieGPUSession {
    int device_id = 0;
    int n_frames = 0;
    int H = 0;
    int W = 0;
    cudaStream_t stream = nullptr;
    cudaStream_t h2d_stream = nullptr;
    cudaStream_t d2h_stream = nullptr;
    cudaEvent_t  s3_compute_done_ev = nullptr;
    bool         s3_ev_recorded = false;
    ngmc_res::CufftPlanCache plans;
    ngmc_res::FastMemcpyPool memcpy_pool{16};
    ngmc_res::FastMemcpyPool d2h_memcpy_pool{12};

    // Async Stage 3 D2H worker state
    std::thread                  d2h_thread;
    std::mutex                   d2h_m;
    std::condition_variable      d2h_cv;
    bool                         d2h_stop = false;
    bool                         d2h_busy = false;
    int                          d2h_rc = 0;
    int                          d2h_output_mask = 3;
    float*                       d2h_p_nodw = nullptr;
    float*                       d2h_p_dw = nullptr;
    float*                       d2h_p_cov = nullptr;
    size_t                       d2h_img_pix = 0;
    float                        d2h_stats_nodw[4] = {0, 0, 0, 0};
    float                        d2h_stats_dw[4] = {0, 0, 0, 0};
    float                        d2h_stats_cov[4] = {0, 0, 0, 0};

    // Double-buffered resident movie banks (for overlapping Movie n+1 H2D with Movie n Stage 3!)
    ngmc_res::DeviceBuf<uint8_t> d_raw;
    ngmc_res::DeviceBuf<float>   d_frames_bank[2];
    int                          cur_bank = 0;
    ngmc_res::DeviceBuf<float>&  d_frames() { return d_frames_bank[cur_bank]; }

    // Async H2D feeder worker state
    std::thread                  h2d_thread;
    std::mutex                   h2d_m;
    std::condition_variable      h2d_cv;
    bool                         h2d_stop = false;
    bool                         h2d_busy = false;
    bool                         h2d_done = false;
    int                          h2d_rc = 0;
    int                          h2d_target_bank = 1;
    const void*                  h2d_src = nullptr;
    int                          h2d_fd = -1;
    int64_t                      h2d_file_off = 0;
    int                          h2d_dtype = 0;
    int                          h2d_nf = 0, h2d_H = 0, h2d_W = 0;
    int                          h2d_apply_gain = 0;

    ngmc_res::DeviceBuf<float>   d_gain;
    int gain_H = 0, gain_W = 0;
    bool has_gain = false;

    // Frame stats
    ngmc_res::DeviceBuf<double> d_frame_sums;
    ngmc_res::DeviceBuf<float>  d_frame_means;
    double frame0_std = 1.0;

    // Hot-pixel scratch
    ngmc_res::DeviceBuf<double>   d_mean_img;
    ngmc_res::DeviceBuf<double>   d_diff;
    ngmc_res::DeviceBuf<uint8_t>  d_bad_mask;
    ngmc_res::DeviceBuf<int>      d_bad_coords;
    ngmc_res::DeviceBuf<uint32_t> d_bad_count;

    // Generic small scratch & radix hist
    ngmc_res::DeviceBuf<uint32_t> d_hist;
    ngmc_res::PinnedBuf<uint32_t> h_hist;
    ngmc_res::DeviceBuf<double>   d_stat_f64;
    ngmc_res::PinnedBuf<double>   h_stat_f64;

    // Stage 0 resident buffers
    ngmc_res::DeviceBuf<float>        d_s0_ds;
    ngmc_res::DeviceBuf<float>        d_s0_pool;
    int s0_ds_ny = 0, s0_ds_nx = 0, s0_ds_factor = 1;
    int s0_fft_ny = 0, s0_fft_nx = 0;
    int s0_smooth_pad = 0;
    bool s0_F_valid_unpooled = false;
    ngmc_res::DeviceBuf<float>        d_s0_win;
    ngmc_res::DeviceBuf<cufftComplex> d_s0_F;
    ngmc_res::DeviceBuf<float>        d_s0_bp;
    ngmc_res::DeviceBuf<float>        d_s0_bp_max;
    ngmc_res::DeviceBuf<int>          d_s0_pi;
    ngmc_res::DeviceBuf<int>          d_s0_pj;
    ngmc_res::DeviceBuf<double>       d_s0_shifts;
    ngmc_res::DeviceBuf<cufftComplex> d_s0_cross;
    ngmc_res::DeviceBuf<float>        d_s0_cc;
    ngmc_res::DeviceBuf<double>       d_s0_dx;
    ngmc_res::DeviceBuf<double>       d_s0_dy;
    ngmc_res::DeviceBuf<double>       d_s0_psr;

    // Stage 0 fine refine resident buffers
    ngmc_res::DeviceBuf<float>        d_s0f_work;
    ngmc_res::DeviceBuf<cufftComplex> d_s0f_F_crop;
    ngmc_res::DeviceBuf<int>          d_s0f_ky_idx;
    ngmc_res::DeviceBuf<int>          d_s0f_kx_idx;
    ngmc_res::DeviceBuf<float>        d_s0f_kx;
    ngmc_res::DeviceBuf<float>        d_s0f_ky;
    ngmc_res::DeviceBuf<double>       d_s0f_W_eff;
    ngmc_res::DeviceBuf<float>        d_s0f_W_kx;
    ngmc_res::DeviceBuf<float>        d_s0f_W_ky;
    ngmc_res::DeviceBuf<float2>       d_s0f_Z;
    ngmc_res::DeviceBuf<double>       d_s0f_u;
    ngmc_res::DeviceBuf<double>       d_s0f_obj;
    ngmc_res::DeviceBuf<double>       d_s0f_grad;
    ngmc_res::DeviceBuf<double>       d_s0f_S;
    ngmc_res::DeviceBuf<double>       d_s0f_N;
    ngmc_res::PinnedBuf<double>       h_s0f_bounce;
    int s0f_n_k = 0;

    // Stage 1 resident buffers
    ngmc_res::DeviceBuf<float>        d_fp_buf;
    ngmc_res::DeviceBuf<cufftComplex> d_fp_F;
    ngmc_res::DeviceBuf<float2>       d_fp_yd;
    ngmc_res::DeviceBuf<float2>       d_fp_ya;
    ngmc_res::DeviceBuf<float2>       d_fp_M;
    ngmc_res::DeviceBuf<float>        d_fp_P;
    ngmc_res::DeviceBuf<double>       d_fp_sh;
    ngmc_res::DeviceBuf<double2>      d_fp_ex;
    ngmc_res::DeviceBuf<double2>      d_fp_ey;
    ngmc_res::DeviceBuf<float>        d_bmap;
    bool has_resident_bmap = false;
    bool s1_bmap_is_ds2 = false;
    ngmc_res::DeviceBuf<float>        d_s1_ds2;
    ngmc_res::DeviceBuf<float>        d_s1_ds2_tmp;
    ngmc_res::DeviceBuf<float>        d_s1_ds2_means;
    int s1_ds2_H = 0, s1_ds2_W = 0;
    bool has_s1_ds2 = false;
    double s1_ds2_f0_std = 1.0;

    ngmc_res::DeviceBuf<int>          d_s1_y0;
    ngmc_res::DeviceBuf<int>          d_s1_x0;
    ngmc_res::DeviceBuf<float>        d_s1_win;
    ngmc_res::DeviceBuf<int>          d_s1_ky_idx;
    ngmc_res::DeviceBuf<int>          d_s1_kx_idx;
    ngmc_res::DeviceBuf<double>       d_s1_bmap_means;
    ngmc_res::DeviceBuf<float>        d_s1_means;
    ngmc_res::DeviceBuf<float>        d_s1_tiles;
    ngmc_res::DeviceBuf<cufftComplex> d_s1_F_full;
    ngmc_res::DeviceBuf<double>       d_s1_gsh;
    ngmc_res::DeviceBuf<double>       d_s1_S;
    ngmc_res::DeviceBuf<double>       d_s1_P;

    // Stage 1 -> Stage 2 resident tile spectra & active-k compacted buffers
    ngmc_res::DeviceBuf<cufftComplex> d_F_tiles;
    ngmc_res::DeviceBuf<float>        d_kx;
    ngmc_res::DeviceBuf<float>        d_ky;
    ngmc_res::DeviceBuf<float>        d_dose_amp;
    ngmc_res::DeviceBuf<float>        d_W_eff;
    int n_tiles = 0;
    int nky = 0;
    int nkx = 0;

    // Active-k compacted Stage 2 buffers
    ngmc_res::DeviceBuf<int>          d_s2_act_idx;
    ngmc_res::DeviceBuf<cufftComplex> d_F_act;
    ngmc_res::DeviceBuf<float>        d_kx_act;
    ngmc_res::DeviceBuf<float>        d_ky_act;
    ngmc_res::DeviceBuf<float>        d_da_act;
    ngmc_res::DeviceBuf<float>        d_W_act;
    int s2_n_k_act = 0;
    bool s2_use_act = false;

    ngmc_res::DeviceBuf<float2> d_Z;
    ngmc_res::DeviceBuf<double> d_u_wt;
    ngmc_res::DeviceBuf<double> d_rho_wt;
    ngmc_res::DeviceBuf<double> d_obj_scalar;
    ngmc_res::DeviceBuf<double> d_grad_u;
    ngmc_res::DeviceBuf<double> d_scores_wt;
    ngmc_res::PinnedBuf<double> h_s2_u;
    ngmc_res::PinnedBuf<double> h_s2_rho;
    ngmc_res::PinnedBuf<double> h_s2_out; // [1 + 3*W*N] packed: obj, grad_u, scores
    // Stage 2 GPU-resident basis & theta projection buffers
    ngmc_res::DeviceBuf<double> d_s2_Q;
    ngmc_res::DeviceBuf<double> d_s2_Psi;
    ngmc_res::DeviceBuf<double> d_s2_Phi_s;
    ngmc_res::DeviceBuf<double> d_s2_theta;
    ngmc_res::DeviceBuf<double> d_s2_grad_theta;
    ngmc_res::PinnedBuf<double> h_s2_theta;
    ngmc_res::PinnedBuf<double> h_s2_gt_out; // [1 + P]
    int s2_ng = 0, s2_Ms = 0, s2_Rt = 0;

    // Stage 3 resident buffers
    ngmc_res::DeviceBuf<int>          d_s3_c0y;
    ngmc_res::DeviceBuf<int>          d_s3_c0x;
    ngmc_res::DeviceBuf<float>        d_s3_syn;
    ngmc_res::DeviceBuf<float>        d_s3_H_dose;
    ngmc_res::DeviceBuf<float>        d_s3_H_norm;
    ngmc_res::DeviceBuf<float2>       d_s3_mx;
    ngmc_res::DeviceBuf<float2>       d_s3_my;
    int s3_hdose_nf = 0, s3_hdose_fft = 0;
    ngmc_res::DeviceBuf<float>        d_s3_out_nodw;
    ngmc_res::DeviceBuf<float>        d_s3_out_dw;
    ngmc_res::DeviceBuf<float>        d_s3_wsum;
    int s3_wsum_H = 0, s3_wsum_W = 0, s3_wsum_fft = 0, s3_wsum_pad = 0, s3_wsum_ntiles = 0;
    uint64_t s3_wsum_hash = 0;
    int s3_output_mask = 3;
    ngmc_res::DeviceBuf<float>        d_s3_stack;
    ngmc_res::DeviceBuf<cufftComplex> d_s3_F_stack;
    ngmc_res::DeviceBuf<cufftComplex> d_s3_F_nodw;
    ngmc_res::DeviceBuf<cufftComplex> d_s3_F_dw;
    ngmc_res::DeviceBuf<float>        d_s3_t_nodw;
    ngmc_res::DeviceBuf<float>        d_s3_t_dw;
    ngmc_res::DeviceBuf<int>          d_s3_uint;
    ngmc_res::DeviceBuf<float>        d_s3_ufrac;
    ngmc_res::DeviceBuf<float>        d_s3_vel;
    ngmc_res::DeviceBuf<float>        d_s3_cov3;
    ngmc_res::DeviceBuf<float>        d_s3_ugrid;
    ngmc_res::DeviceBuf<float>        d_s3_cov_mask;
    ngmc_res::DeviceBuf<uint32_t>     d_s3_mm;
    ngmc_res::DeviceBuf<double>       d_s3_sv;
    ngmc_res::PinnedBuf<uint32_t>     h_s3_mm;
    ngmc_res::PinnedBuf<double>       h_s3_sv;
    // Double-buffered 2x16 MiB pinned bounce buffers for H2D (h2d_stream) and D2H (stream)
    ngmc_res::PinnedBuf<uint8_t>      h_h2d_bounce[2];
    cudaEvent_t                       h2d_ev[2] = {nullptr, nullptr};
    ngmc_res::PinnedBuf<uint8_t>      h_d2h_bounce[2];
    cudaEvent_t                       d2h_ev[2] = {nullptr, nullptr};
    // 4 reusable normal host output rings (malloc: zero page faults after warmup, absorbs ext4 jitter)
    ngmc_res::RawHostBuf<float>       h_s3_out_ring[4];
    int                               s3_ring_idx = 0;
    // Per-movie defect stats: [n_gain_bad, n_all_zero, n_hot_cold, ov_az, ov_hc, n_total]
    int                               last_defect_stats[6] = {0, 0, 0, 0, 0, 0};
    // Persistent grow-only defect scratch buffers (zero cudaMalloc/cudaFree per movie).
    ngmc_res::DeviceBuf<uint8_t>      d_def_gain_bad;
    ngmc_res::DeviceBuf<uint8_t>      d_def_all_zero;
    ngmc_res::DeviceBuf<uint8_t>      d_def_seed_a;
    ngmc_res::DeviceBuf<uint8_t>      d_def_seed_b;
    ngmc_res::DeviceBuf<uint8_t>      d_def_grown;
    ngmc_res::DeviceBuf<uint8_t>      d_def_az_final;
    ngmc_res::DeviceBuf<uint8_t>      d_def_next_bad;
    ngmc_res::DeviceBuf<int>          d_def_az_coords;
    ngmc_res::DeviceBuf<float>        d_def_tmp_j;
    ngmc_res::DeviceBuf<unsigned long long> d_def_cnts;

    void release_gpu_buffers() {
        plans.clear();
        d_raw.release();
        d_frames_bank[0].release();
        d_frames_bank[1].release();
        d_gain.release();
        d_frame_sums.release();
        d_frame_means.release();
        d_mean_img.release();
        d_diff.release();
        d_bad_mask.release();
        d_bad_coords.release();
        d_bad_count.release();
        d_hist.release();
        h_hist.release();
        d_stat_f64.release();
        h_stat_f64.release();
        d_s0_ds.release();
        d_s0_pool.release();
        d_s0_win.release();
        d_s0_F.release();
        d_s0_bp.release();
        d_s0_bp_max.release();
        d_s0_pi.release();
        d_s0_pj.release();
        d_s0_shifts.release();
        d_s0_cross.release();
        d_s0_cc.release();
        d_s0_dx.release();
        d_s0_dy.release();
        d_s0_psr.release();
        d_s0f_work.release();
        d_s0f_F_crop.release();
        d_s0f_ky_idx.release();
        d_s0f_kx_idx.release();
        d_s0f_kx.release();
        d_s0f_ky.release();
        d_s0f_W_eff.release();
        d_s0f_W_kx.release();
        d_s0f_W_ky.release();
        d_s0f_Z.release();
        d_s0f_u.release();
        d_s0f_obj.release();
        d_s0f_grad.release();
        d_s0f_S.release();
        d_s0f_N.release();
        h_s0f_bounce.release();
        d_fp_buf.release();
        d_fp_F.release();
        d_fp_yd.release();
        d_fp_ya.release();
        d_fp_M.release();
        d_fp_P.release();
        d_fp_sh.release();
        d_fp_ex.release();
        d_fp_ey.release();
        d_bmap.release();
        d_s1_ds2.release();
        d_s1_ds2_tmp.release();
        d_s1_ds2_means.release();
        has_s1_ds2 = false;
        has_resident_bmap = false;
        s1_bmap_is_ds2 = false;
        s0_F_valid_unpooled = false;
        d_s1_y0.release();
        d_s1_x0.release();
        d_s1_win.release();
        d_s1_ky_idx.release();
        d_s1_kx_idx.release();
        d_s1_bmap_means.release();
        d_s1_means.release();
        d_s1_tiles.release();
        d_s1_F_full.release();
        d_s1_gsh.release();
        d_s1_S.release();
        d_s1_P.release();
        d_F_tiles.release();
        d_kx.release();
        d_ky.release();
        d_dose_amp.release();
        d_W_eff.release();
        d_s2_act_idx.release();
        d_F_act.release();
        d_kx_act.release();
        d_ky_act.release();
        d_da_act.release();
        d_W_act.release();
        d_Z.release();
        d_u_wt.release();
        d_rho_wt.release();
        d_obj_scalar.release();
        d_grad_u.release();
        d_scores_wt.release();
        h_s2_u.release();
        h_s2_rho.release();
        h_s2_out.release();
        d_s2_Q.release();
        d_s2_Psi.release();
        d_s2_Phi_s.release();
        d_s2_theta.release();
        d_s2_grad_theta.release();
        h_s2_theta.release();
        h_s2_gt_out.release();
        d_s3_c0y.release();
        d_s3_c0x.release();
        d_s3_syn.release();
        d_s3_H_dose.release();
        d_s3_H_norm.release();
        d_s3_mx.release();
        d_s3_my.release();
        d_s3_out_nodw.release();
        d_s3_out_dw.release();
        d_s3_wsum.release();
        d_s3_stack.release();
        d_s3_F_stack.release();
        d_s3_F_nodw.release();
        d_s3_F_dw.release();
        d_s3_t_nodw.release();
        d_s3_t_dw.release();
        d_s3_uint.release();
        d_s3_ufrac.release();
        d_s3_vel.release();
        d_s3_cov3.release();
        d_s3_ugrid.release();
        d_s3_cov_mask.release();
        d_s3_mm.release();
        d_s3_sv.release();
        h_s3_mm.release();
        h_s3_sv.release();
        h_h2d_bounce[0].release();
        h_h2d_bounce[1].release();
        h_d2h_bounce[0].release();
        h_d2h_bounce[1].release();
        d_def_gain_bad.release();
        d_def_all_zero.release();
        d_def_seed_a.release();
        d_def_seed_b.release();
        d_def_grown.release();
        d_def_az_final.release();
        d_def_next_bad.release();
        d_def_az_coords.release();
        d_def_tmp_j.release();
        d_def_cnts.release();
    }
};

#endif // NGMC_RESIDENT_SESSION_CUH_
