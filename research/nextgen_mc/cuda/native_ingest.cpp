// SPDX-License-Identifier: GPL-2.0-or-later
// Native C++ movie ingest (single-open strip-parallel TIFF + parallel-pread MRC)
// with 2-slot pinned host staging and 1-movie background prefetcher for nextgen_mc.

#include "native_ingest.h"

#include <cuda_runtime.h>
#include <tiffio.h>

#ifdef NGMC_HAVE_LIBDEFLATE
#include <libdeflate.h>
#endif

#include "../../../src/tiff_lzw_fast.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <errno.h>
#include <fcntl.h>
#include <functional>
#include <mutex>
#include <string>
#ifdef __linux__
#include <sched.h>
#endif
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

inline size_t dtype_elem_size(int dtype) {
    switch (dtype) {
        case NGMC_DTYPE_UINT8:
        case NGMC_DTYPE_INT8:
            return 1;
        case NGMC_DTYPE_UINT16:
        case NGMC_DTYPE_INT16:
            return 2;
        case NGMC_DTYPE_FLOAT32:
            return 4;
        default:
            return 0;
    }
}

inline void set_err(NgmcHostMovie* out, const char* msg) {
    if (!out) return;
    std::snprintf(out->error_msg, sizeof(out->error_msg), "%s", msg ? msg : "unknown error");
}

// IEEE-754 half-precision (float16) to float32 conversion (for MRC mode 12).
inline float half_to_float(uint16_t h) {
    uint32_t sign = (uint32_t)(h & 0x8000u) << 16;
    uint32_t exp  = (h >> 10) & 0x1fu;
    uint32_t mant = h & 0x03ffu;
    uint32_t f;
    if (exp == 0) {
        if (mant == 0) {
            f = sign;
        } else {
            exp = 1;
            while ((mant & 0x0400u) == 0) {
                mant <<= 1;
                exp--;
            }
            mant &= 0x03ffu;
            f = sign | ((exp + 112u) << 23) | (mant << 13);
        }
    } else if (exp == 31) {
        f = sign | 0x7f800000u | (mant << 13);
    } else {
        f = sign | ((exp + 112u) << 23) | (mant << 13);
    }
    float out;
    std::memcpy(&out, &f, sizeof(out));
    return out;
}

// Condition-variable sleeping thread pool (lazy-spawned, zero busy-spin when idle).
class SleepingThreadPool {
public:
    explicit SleepingThreadPool(int max_threads)
        : max_threads_(max_threads > 1 ? max_threads : 1) {}

    ~SleepingThreadPool() {
        {
            std::lock_guard<std::mutex> lk(m_);
            stop_ = true;
        }
        cv_work_.notify_all();
        for (auto& t : helpers_) {
            if (t.joinable()) t.join();
        }
    }

    SleepingThreadPool(const SleepingThreadPool&) = delete;
    SleepingThreadPool& operator=(const SleepingThreadPool&) = delete;

    int max_threads() const { return max_threads_; }

    bool run_team(int requested_threads, const std::function<void(int)>& fn) {
        std::lock_guard<std::mutex> team_lk(team_m_);
        int want = std::max(1, std::min(requested_threads, max_threads_));
        if (want > 1) ensure_started_locked();
        int active = std::max(1, std::min(want, (int)helpers_.size() + 1));
        if (active == 1) {
            try { fn(0); return true; } catch (...) { return false; }
        }
        {
            std::lock_guard<std::mutex> lk(m_);
            job_ = &fn;
            active_helpers_ = active - 1;
            pending_ = active - 1;
            failed_ = false;
            ++generation_;
        }
        cv_work_.notify_all();
        bool caller_ok = true;
        try { fn(0); } catch (...) { caller_ok = false; }
        std::unique_lock<std::mutex> lk(m_);
        cv_done_.wait(lk, [this] { return pending_ == 0; });
        return caller_ok && !failed_;
    }

private:
    void ensure_started_locked() {
        if (started_) return;
        started_ = true;
        for (int tid = 1; tid < max_threads_; ++tid) {
            try {
                helpers_.emplace_back([this, tid] { helper_loop(tid); });
            } catch (...) {
                break;
            }
        }
    }
    void helper_loop(int tid) {
        uint64_t seen = 0;
        for (;;) {
            const std::function<void(int)>* job = nullptr;
            bool participate = false;
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_work_.wait(lk, [&] { return stop_ || generation_ != seen; });
                if (stop_) return;
                seen = generation_;
                participate = (tid <= active_helpers_);
                job = job_;
            }
            if (!participate) continue;
            bool ok = true;
            try { (*job)(tid); } catch (...) { ok = false; }
            {
                std::lock_guard<std::mutex> lk(m_);
                if (!ok) failed_ = true;
                if (--pending_ == 0) cv_done_.notify_one();
            }
        }
    }

    int max_threads_ = 1;
    bool started_ = false;
    std::vector<std::thread> helpers_;
    std::mutex team_m_;
    std::mutex m_;
    std::condition_variable cv_work_, cv_done_;
    const std::function<void(int)>* job_ = nullptr;
    int active_helpers_ = 0;
    int pending_ = 0;
    uint64_t generation_ = 0;
    bool stop_ = false;
    bool failed_ = false;
};

// Reusable host staging buffer allocated via anonymous mmap (no THP stalls),
// lazily pinned on the main thread via cudaHostRegister.
struct PinnedSlot {
    void* ptr = nullptr;
    size_t capacity = 0;
    bool pinned = false;
    bool needs_unpin = false;

    // Optional open file descriptor for zero-allocation streaming MRC pread directly into GPU bounce ring.
    int owned_fd = -1;

    ~PinnedSlot() { release(); }

    void release_fd() {
        if (owned_fd >= 0) {
            ::close(owned_fd);
            owned_fd = -1;
        }
    }

    void unpin_main_thread() {
        if (pinned && ptr) {
            (void)cudaHostUnregister(ptr);
            pinned = false;
        }
        needs_unpin = false;
    }

    void release() {
        release_fd();
        unpin_main_thread();
        if (ptr && capacity > 0) {
            ::munmap(ptr, capacity);
            ptr = nullptr;
            capacity = 0;
        }
    }

    // Reserve at least need_bytes. Note: if called from a background thread when
    // already pinned and too small, we defer unpin/munmap or only grow when unpinned.
    // To guarantee background threads NEVER touch CUDA, call ensure_capacity_unpinned
    // safely: if already large enough, reuse directly (zero CUDA calls, zero mmap!).
    bool ensure_capacity(size_t need_bytes) {
        release_fd();
        if (need_bytes == 0) return true;
        if (ptr && capacity >= need_bytes) return true;
        // Round up to 2 MiB boundary to minimize resizes across slightly varying movie sizes.
        const size_t align = 2ULL * 1024ULL * 1024ULL;
        size_t alloc_sz = ((need_bytes + align - 1) / align) * align;
        void* p = ::mmap(nullptr, alloc_sz, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) return false;
        if (ptr && capacity > 0) {
            // Note: only release immediately if not pinned; if pinned, stash for main thread!
            if (!pinned) {
                ::munmap(ptr, capacity);
            } else {
                retired_ptrs.push_back({ptr, capacity});
            }
        }
        ptr = p;
        capacity = alloc_sz;
        pinned = false;
        return true;
    }

    struct RetiredBuf { void* p; size_t sz; };
    std::vector<RetiredBuf> retired_ptrs;

    void drain_retired_main_thread() {
        for (auto& rb : retired_ptrs) {
            (void)cudaHostUnregister(rb.p);
            ::munmap(rb.p, rb.sz);
        }
        retired_ptrs.clear();
    }

    int pin_main_thread() {
        drain_retired_main_thread();
        if (!ptr || capacity == 0) return 0;
        if (pinned) return 0;
        cudaError_t err = cudaHostRegister(ptr, capacity, cudaHostRegisterDefault);
        if (err == cudaSuccess) {
            pinned = true;
            return 0;
        }
        // Clear sticky error if host register unsupported
        (void)cudaGetLastError();
        return -1;
    }
};

// Scoped OS helpers
struct ScopedFd {
    int fd = -1;
    explicit ScopedFd(int f) : fd(f) {}
    ~ScopedFd() { if (fd >= 0) ::close(fd); }
    ScopedFd(const ScopedFd&) = delete;
    ScopedFd& operator=(const ScopedFd&) = delete;
};

struct ScopedMmap {
    const uint8_t* base = nullptr;
    size_t size = 0;
    ~ScopedMmap() {
        if (base && size > 0) ::munmap(const_cast<uint8_t*>(base), size);
    }
};

struct MemTiffHandle {
    const uint8_t* buf = nullptr;
    toff_t size = 0;
    toff_t pos = 0;
};

tsize_t mem_read_proc(thandle_t h, tdata_t data, tsize_t size) {
    auto* m = reinterpret_cast<MemTiffHandle*>(h);
    if (size <= 0 || m->pos >= m->size) return 0;
    toff_t avail = m->size - m->pos;
    tsize_t n = ((toff_t)size <= avail) ? size : (tsize_t)avail;
    std::memcpy(data, m->buf + m->pos, (size_t)n);
    m->pos += n;
    return n;
}
tsize_t mem_write_proc(thandle_t, tdata_t, tsize_t) { return 0; }
toff_t mem_seek_proc(thandle_t h, toff_t off, int whence) {
    auto* m = reinterpret_cast<MemTiffHandle*>(h);
    toff_t next = 0;
    if (whence == SEEK_SET) next = off;
    else if (whence == SEEK_CUR) next = m->pos + off;
    else if (whence == SEEK_END) next = m->size + off;
    else return (toff_t)-1;
    if (next > m->size) return (toff_t)-1;
    m->pos = next;
    return next;
}
int mem_close_proc(thandle_t) { return 0; }
toff_t mem_size_proc(thandle_t h) { return reinterpret_cast<MemTiffHandle*>(h)->size; }
int mem_map_proc(thandle_t h, tdata_t* base, toff_t* size) {
    auto* m = reinterpret_cast<MemTiffHandle*>(h);
    *base = const_cast<uint8_t*>(m->buf);
    *size = m->size;
    return 1;
}
void mem_unmap_proc(thandle_t, tdata_t, toff_t) {}

static std::once_flag g_tiff_warn_once;
static void silence_tiff_warnings_once() {
    std::call_once(g_tiff_warn_once, [] {
        TIFFSetWarningHandler(nullptr);
    });
}

inline bool is_packed_4bit_geom(uint16_t bits, uint32_t w, uint32_t h) {
    return bits == 8 && (
        (w == 5760 && h == 8184)  || (w == 8184  && h == 5760) ||
        (w == 4092 && h == 11520) || (w == 11520 && h == 4092) ||
        (w == 3710 && h == 7676)  || (w == 7676  && h == 3710) ||
        (w == 3838 && h == 7420)  || (w == 7420  && h == 3838));
}

inline int tiff_to_ngmc_dtype(uint16_t bits, uint16_t fmt) {
    if (bits == 8 && fmt == SAMPLEFORMAT_UINT) return NGMC_DTYPE_UINT8;
    if (bits == 8 && fmt == SAMPLEFORMAT_INT) return NGMC_DTYPE_INT8;
    if (bits == 16 && fmt == SAMPLEFORMAT_UINT) return NGMC_DTYPE_UINT16;
    if (bits == 16 && fmt == SAMPLEFORMAT_INT) return NGMC_DTYPE_INT16;
    if (bits == 32 && fmt == SAMPLEFORMAT_IEEEFP) return NGMC_DTYPE_FLOAT32;
    return -1;
}

enum class StripCodec : uint8_t { None = 0, Deflate = 1, Lzw = 2 };

struct StripSpan {
    uint64_t offset = 0;
    uint32_t raw_size = 0;
};

struct FramePlan {
    int out_index = 0;
    uint32_t rows_per_strip = 0;
    uint32_t n_strips = 0;
    size_t strip_begin = 0;
    StripCodec codec = StripCodec::None;
};

struct StripTask {
    int out_index = 0;
    uint32_t strip_begin = 0;
    uint32_t strip_end = 0;
    uint32_t rows_per_strip = 0;
    size_t span_base = 0;
    StripCodec codec = StripCodec::None;
};

bool pread_all(int fd, uint8_t* dst, size_t nbytes, off_t offset) {
    size_t done = 0;
    while (done < nbytes) {
        ssize_t r = ::pread(fd, dst + done, nbytes - done, offset + (off_t)done);
        if (r < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (r == 0) return false;
        done += (size_t)r;
    }
    return true;
}

// Fast parallel-pread (or zero-allocation direct-fd) MRC reader (modes 0, 1, 2, 6, 12).
int read_mrc_into_slot(
    const char* path,
    int first_frame,
    int last_frame,
    PinnedSlot& slot,
    int slot_idx,
    SleepingThreadPool& pool,
    bool allow_direct_fd,
    NgmcHostMovie* out
) {
    ScopedFd fd(::open(path, O_RDONLY));
    if (fd.fd < 0) {
        set_err(out, "Failed to open MRC file");
        return -1;
    }
    uint8_t header[1024];
    if (!pread_all(fd.fd, header, 1024, 0)) {
        set_err(out, "Truncated MRC header");
        return -2;
    }

    int32_t nx = 0, ny = 0, nz = 0, mode = 0;
    int32_t mx = 0, my = 0, mz = 0;
    float cella_x = 0.0f;
    int32_t nsymbt = 0;
    std::memcpy(&nx, header + 0, 4);
    std::memcpy(&ny, header + 4, 4);
    std::memcpy(&nz, header + 8, 4);
    std::memcpy(&mode, header + 12, 4);
    std::memcpy(&mx, header + 28, 4);
    std::memcpy(&my, header + 32, 4);
    std::memcpy(&mz, header + 36, 4);
    std::memcpy(&cella_x, header + 40, 4);
    std::memcpy(&nsymbt, header + 92, 4);

    if (nx <= 0 || ny <= 0 || nz <= 0 || nsymbt < 0) {
        set_err(out, "Invalid MRC dimensions or nsymbt");
        return -3;
    }

    int f0 = std::max(0, first_frame - 1);
    int f1 = (last_frame <= 0) ? nz : std::min(nz, last_frame);
    if (f0 >= f1) {
        set_err(out, "Empty frame range for MRC");
        return -4;
    }
    int nf = f1 - f0;

    int dst_dtype = -1;
    size_t src_elem = 0;
    bool is_f16 = false;
    switch (mode) {
        case 0: dst_dtype = NGMC_DTYPE_INT8;    src_elem = 1; break;
        case 1: dst_dtype = NGMC_DTYPE_INT16;   src_elem = 2; break;
        case 2: dst_dtype = NGMC_DTYPE_FLOAT32; src_elem = 4; break;
        case 6: dst_dtype = NGMC_DTYPE_UINT16;  src_elem = 2; break;
        case 12: dst_dtype = NGMC_DTYPE_FLOAT32; src_elem = 2; is_f16 = true; break;
        default:
            set_err(out, "Unsupported MRC mode");
            return -5;
    }

    size_t frame_pix = (size_t)nx * (size_t)ny;
    size_t dst_elem = dtype_elem_size(dst_dtype);
    size_t dst_bytes = (size_t)nf * frame_pix * dst_elem;
    size_t src_bytes = (size_t)nf * frame_pix * src_elem;
    off_t data_off = (off_t)1024 + (off_t)nsymbt + (off_t)f0 * (off_t)(frame_pix * src_elem);

    struct stat st{};
    if (::fstat(fd.fd, &st) != 0 || (off_t)st.st_size < data_off + (off_t)src_bytes) {
        set_err(out, "Truncated MRC payload");
        return -6;
    }

    // Fast path for uncompressed MRC modes (0, 1, 2, 6): hand the validated open fd
    // directly to the GPU session's 2x16 MiB pinned bounce streamer (zero 2.68 GB RAM
    // allocation, zero mmap/munmap TLB stalls, single parallel pread straight to pinned DMA).
    if (allow_direct_fd && !is_f16) {
        slot.release_fd();
        slot.owned_fd = fd.fd;
        fd.fd = -1;
        out->data = nullptr;
        out->n_frames = nf;
        out->ny = ny;
        out->nx = nx;
        out->dtype = dst_dtype;
        out->slot_idx = slot_idx;
        out->is_pinned = 0;
        out->n_bytes = dst_bytes;
        out->pixel_size = (mx > 0 && cella_x > 0.0f) ? (double)(cella_x / (float)mx) : 0.0;
        out->direct_fd = slot.owned_fd;
        out->direct_off = (int64_t)data_off;
        out->error_msg[0] = '\0';
        return 0;
    }

    if (!slot.ensure_capacity(dst_bytes)) {
        set_err(out, "Out of host memory allocating MRC staging slot");
        return -7;
    }

    uint8_t* dst_base = reinterpret_cast<uint8_t*>(slot.ptr);
    std::atomic<bool> failed(false);

    if (!is_f16) {
        const size_t chunk_bytes = 8ULL * 1024ULL * 1024ULL;
        const size_t n_chunks = (src_bytes + chunk_bytes - 1) / chunk_bytes;
        std::atomic<size_t> next_chunk(0);
        int workers = std::min<int>(pool.max_threads(), (int)n_chunks);
        pool.run_team(workers, [&](int) {
            for (;;) {
                if (failed.load(std::memory_order_relaxed)) return;
                size_t c = next_chunk.fetch_add(1, std::memory_order_relaxed);
                if (c >= n_chunks) return;
                size_t off = c * chunk_bytes;
                size_t len = std::min(chunk_bytes, src_bytes - off);
                if (!pread_all(fd.fd, dst_base + off, len, data_off + (off_t)off)) {
                    failed.store(true, std::memory_order_relaxed);
                    return;
                }
            }
        });
    } else {
        std::atomic<int> next_f(0);
        int workers = std::min<int>(pool.max_threads(), nf);
        pool.run_team(workers, [&](int) {
            std::vector<uint16_t> tmp(frame_pix);
            for (;;) {
                if (failed.load(std::memory_order_relaxed)) return;
                int f = next_f.fetch_add(1, std::memory_order_relaxed);
                if (f >= nf) return;
                off_t foff = data_off + (off_t)f * (off_t)(frame_pix * 2);
                if (!pread_all(fd.fd, reinterpret_cast<uint8_t*>(tmp.data()), frame_pix * 2, foff)) {
                    failed.store(true, std::memory_order_relaxed);
                    return;
                }
                float* fdst = reinterpret_cast<float*>(dst_base) + (size_t)f * frame_pix;
                for (size_t i = 0; i < frame_pix; ++i) fdst[i] = half_to_float(tmp[i]);
            }
        });
    }

    if (failed.load()) {
        set_err(out, "MRC parallel pread failed");
        return -8;
    }

    out->data = slot.ptr;
    out->n_frames = nf;
    out->ny = ny;
    out->nx = nx;
    out->dtype = dst_dtype;
    out->slot_idx = slot_idx;
    out->is_pinned = slot.pinned ? 1 : 0;
    out->n_bytes = dst_bytes;
    out->pixel_size = (mx > 0 && cella_x > 0.0f) ? (double)(cella_x / (float)mx) : 0.0;
    out->error_msg[0] = '\0';
    return 0;
}

// Fast single-open strip-parallel TIFF reader (Deflate/Adobe-Deflate via libdeflate,
// 8-bit LZW via TiffLzwFast, Uncompressed) with LibTIFF fallback for any other layout.
int read_tiff_into_slot(
    const char* path,
    int first_frame,
    int last_frame,
    PinnedSlot& slot,
    int slot_idx,
    SleepingThreadPool& pool,
    NgmcHostMovie* out
) {
    silence_tiff_warnings_once();

    ScopedFd fd(::open(path, O_RDONLY));
    if (fd.fd < 0) {
        set_err(out, "Failed to open TIFF file");
        return -1;
    }
    struct stat st{};
    if (::fstat(fd.fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0) {
        set_err(out, "Invalid TIFF file stat");
        return -2;
    }
    const size_t file_size = (size_t)st.st_size;
    void* mapped = ::mmap(nullptr, file_size, PROT_READ, MAP_PRIVATE, fd.fd, 0);
    if (mapped == MAP_FAILED) {
        set_err(out, "Failed to mmap TIFF file");
        return -3;
    }
    ScopedMmap mmap_guard;
    mmap_guard.base = reinterpret_cast<const uint8_t*>(mapped);
    mmap_guard.size = file_size;
    (void)::madvise(mapped, file_size, MADV_SEQUENTIAL);

    MemTiffHandle mem_handle{mmap_guard.base, (toff_t)file_size, 0};
    TIFF* tif = TIFFClientOpen(
        path, "r", reinterpret_cast<thandle_t>(&mem_handle),
        mem_read_proc, mem_write_proc, mem_seek_proc,
        mem_close_proc, mem_size_proc, mem_map_proc, mem_unmap_proc
    );
    if (!tif) {
        set_err(out, "TIFFClientOpen failed");
        return -4;
    }
    struct ScopedTiff {
        TIFF* t = nullptr;
        ~ScopedTiff() { if (t) TIFFClose(t); }
    } tiff_guard{tif};

    const bool byte_swapped = (TIFFIsByteSwapped(tif) != 0);

    // Walk all directories once to count frames and check fast-path eligibility.
    uint32_t base_w = 0, base_h = 0;
    uint16_t base_bits = 0, base_fmt = SAMPLEFORMAT_UINT;
    int base_dtype = -1;
    int total_dirs = 0;
    bool fast_ok = !byte_swapped;

    std::vector<FramePlan> all_plans;
    std::vector<StripSpan> spans;

    int f0 = std::max(0, first_frame - 1);
    int f1_limit = (last_frame <= 0) ? 0x7fffffff : last_frame;

    int dir_idx = 0;
    for (;;) {
        bool wanted = (dir_idx >= f0 && dir_idx < f1_limit);
        if (dir_idx == 0 || wanted) {
            uint32_t w = 0, h = 0;
            uint16_t bits = 0, fmt = SAMPLEFORMAT_UINT;
            if (TIFFGetField(tif, TIFFTAG_IMAGEWIDTH, &w) != 1 ||
                TIFFGetField(tif, TIFFTAG_IMAGELENGTH, &h) != 1) {
                set_err(out, "Missing TIFF width/height");
                return -5;
            }
            TIFFGetFieldDefaulted(tif, TIFFTAG_BITSPERSAMPLE, &bits);
            TIFFGetFieldDefaulted(tif, TIFFTAG_SAMPLEFORMAT, &fmt);
            if (is_packed_4bit_geom(bits, w, h)) {
                set_err(out, "Packed 4-bit TIFF not supported on fast path");
                return -6;
            }
            int dt = tiff_to_ngmc_dtype(bits, fmt);
            if (dt < 0) {
                set_err(out, "Unsupported TIFF sample format");
                return -7;
            }
            if (dir_idx == 0) {
                base_w = w; base_h = h; base_bits = bits; base_fmt = fmt;
                base_dtype = dt;
            } else if (w != base_w || h != base_h || bits != base_bits || fmt != base_fmt) {
                set_err(out, "Inconsistent TIFF frame geometry/dtype");
                return -8;
            }

            if (wanted && fast_ok) {
                if (TIFFIsTiled(tif)) {
                    fast_ok = false;
                } else {
                    uint16_t comp = COMPRESSION_NONE;
                    uint16_t predictor = PREDICTOR_NONE;
                    uint16_t fill_order = FILLORDER_MSB2LSB;
                    uint16_t spp = 1;
                    uint16_t planar = PLANARCONFIG_CONTIG;
                    uint32_t rps = 0;
                    TIFFGetFieldDefaulted(tif, TIFFTAG_COMPRESSION, &comp);
                    if (comp != COMPRESSION_NONE)
                        TIFFGetFieldDefaulted(tif, TIFFTAG_PREDICTOR, &predictor);
                    TIFFGetFieldDefaulted(tif, TIFFTAG_FILLORDER, &fill_order);
                    TIFFGetFieldDefaulted(tif, TIFFTAG_SAMPLESPERPIXEL, &spp);
                    TIFFGetFieldDefaulted(tif, TIFFTAG_PLANARCONFIG, &planar);
                    TIFFGetFieldDefaulted(tif, TIFFTAG_ROWSPERSTRIP, &rps);

                    if (predictor != PREDICTOR_NONE || fill_order != FILLORDER_MSB2LSB ||
                        spp != 1 || planar != PLANARCONFIG_CONTIG || rps == 0) {
                        fast_ok = false;
                    } else {
                        uint32_t eff_rps = (rps > base_h) ? base_h : rps;
                        size_t elem_sz = dtype_elem_size(base_dtype);
                        size_t row_bytes = (size_t)base_w * elem_sz;
                        tmsize_t scan_sz = TIFFScanlineSize(tif);
                        tstrip_t n_strips = TIFFNumberOfStrips(tif);
                        uint64_t exp_strips = ((uint64_t)base_h + eff_rps - 1ULL) / eff_rps;
                        if (scan_sz <= 0 || (size_t)scan_sz != row_bytes ||
                            (uint64_t)n_strips != exp_strips) {
                            fast_ok = false;
                        } else {
                            StripCodec codec = StripCodec::None;
                            if (comp == COMPRESSION_NONE) {
                                codec = StripCodec::None;
                            } else if (comp == COMPRESSION_ADOBE_DEFLATE || comp == COMPRESSION_DEFLATE) {
#ifdef NGMC_HAVE_LIBDEFLATE
                                codec = StripCodec::Deflate;
#else
                                fast_ok = false;
#endif
                            } else if (comp == COMPRESSION_LZW) {
                                tsize_t strip_sz = TIFFStripSize(tif);
                                if (base_bits == 8 && strip_sz > 0 &&
                                    (uint64_t)strip_sz <= TiffLzwFast::kMaxFastStripBytes) {
                                    codec = StripCodec::Lzw;
                                } else {
                                    fast_ok = false;
                                }
                            } else {
                                fast_ok = false;
                            }

                            if (fast_ok) {
                                uint64_t* offsets = nullptr;
                                uint64_t* counts = nullptr;
                                if (TIFFGetField(tif, TIFFTAG_STRIPOFFSETS, &offsets) != 1 ||
                                    TIFFGetField(tif, TIFFTAG_STRIPBYTECOUNTS, &counts) != 1 ||
                                    !offsets || !counts) {
                                    fast_ok = false;
                                } else {
                                    FramePlan fp;
                                    fp.out_index = (int)all_plans.size();
                                    fp.rows_per_strip = eff_rps;
                                    fp.n_strips = (uint32_t)n_strips;
                                    fp.strip_begin = spans.size();
                                    fp.codec = codec;
                                    spans.reserve(spans.size() + n_strips);
                                    for (tstrip_t s = 0; s < n_strips; ++s) {
                                        uint64_t off = offsets[s];
                                        uint64_t cnt = counts[s];
                                        if (cnt == 0 || cnt > 0xffffffffULL ||
                                            off > file_size || cnt > file_size - off) {
                                            fast_ok = false;
                                            break;
                                        }
                                        spans.push_back({off, (uint32_t)cnt});
                                    }
                                    if (fast_ok) all_plans.push_back(fp);
                                }
                            }
                        }
                    }
                }
            }
        }
        ++dir_idx;
        if (dir_idx >= f1_limit) {
            total_dirs = dir_idx;
            break;
        }
        if (TIFFReadDirectory(tif) != 1) {
            total_dirs = dir_idx;
            break;
        }
    }

    int f1 = std::min(total_dirs, f1_limit);
    if (f0 >= f1 || base_w == 0 || base_h == 0) {
        set_err(out, "Empty TIFF frame range");
        return -9;
    }
    int nf = f1 - f0;
    size_t elem_sz = dtype_elem_size(base_dtype);
    size_t row_bytes = (size_t)base_w * elem_sz;
    size_t frame_bytes = (size_t)base_h * row_bytes;
    size_t total_bytes = (size_t)nf * frame_bytes;

    if (!slot.ensure_capacity(total_bytes)) {
        set_err(out, "Out of host memory allocating TIFF staging slot");
        return -10;
    }
    uint8_t* dst_base = reinterpret_cast<uint8_t*>(slot.ptr);

    // Execute fast strip-parallel decode if eligible.
    bool decoded_ok = false;
    if (fast_ok && (int)all_plans.size() == nf) {
        const uint32_t kStripsPerChunk = 64u;
        std::vector<StripTask> tasks;
        tasks.reserve((size_t)nf * 64);
        for (const auto& fp : all_plans) {
            for (uint32_t s = 0; s < fp.n_strips; s += kStripsPerChunk) {
                uint32_t e = std::min<uint32_t>(fp.n_strips, s + kStripsPerChunk);
                tasks.push_back({fp.out_index, s, e, fp.rows_per_strip, fp.strip_begin, fp.codec});
            }
        }

        int workers = std::max(1, std::min<int>(pool.max_threads(), (int)tasks.size()));
        std::atomic<size_t> next_task(0);
        std::atomic<bool> failed(false);

        pool.run_team(workers, [&](int) {
#ifdef NGMC_HAVE_LIBDEFLATE
            struct ScopedDecomp {
                libdeflate_decompressor* d = nullptr;
                ~ScopedDecomp() { if (d) libdeflate_free_decompressor(d); }
            } decomp;
#endif
            TiffLzwFast::Workspace lzw_ws;
            std::vector<uint8_t> strip_scratch;

            for (;;) {
                if (failed.load(std::memory_order_relaxed)) return;
                size_t tidx = next_task.fetch_add(1, std::memory_order_relaxed);
                if (tidx >= tasks.size()) return;

                const StripTask& task = tasks[tidx];
                uint8_t* frame_dst = dst_base + (size_t)task.out_index * frame_bytes;
                const size_t ny = (size_t)base_h;

                for (uint32_t s = task.strip_begin; s < task.strip_end; ++s) {
                    const size_t first_row = (size_t)s * task.rows_per_strip;
                    const size_t n_rows = std::min<size_t>(task.rows_per_strip, ny - first_row);
                    const size_t expected_bytes = n_rows * row_bytes;
                    const StripSpan sp = spans[task.span_base + s];
                    const uint8_t* src_raw = mmap_guard.base + sp.offset;

                    if (task.codec == StripCodec::None) {
                        if (sp.raw_size != expected_bytes) {
                            failed.store(true, std::memory_order_relaxed);
                            return;
                        }
                        for (size_t r = 0; r < n_rows; ++r) {
                            size_t dest_row = ny - 1 - (first_row + r);
                            std::memcpy(frame_dst + dest_row * row_bytes, src_raw + r * row_bytes, row_bytes);
                        }
                    } else if (task.codec == StripCodec::Lzw) {
                        size_t raw_sz = sp.raw_size;
                        if (lzw_ws.raw_buf.size() < raw_sz + TiffLzwFast::kInputSlackBytes)
                            lzw_ws.raw_buf.resize(raw_sz + TiffLzwFast::kInputSlackBytes);
                        std::memcpy(lzw_ws.raw_buf.data(), src_raw, raw_sz);
                        std::memset(lzw_ws.raw_buf.data() + raw_sz, 0, TiffLzwFast::kInputSlackBytes);
                        lzw_ws.ensureOutput(expected_bytes);
                        bool ok = TiffLzwFast::decodeStripWithTable(
                            lzw_ws.raw_buf.data(), raw_sz, lzw_ws.dec_buf.data(),
                            expected_bytes, lzw_ws.ensureTable16()
                        );
                        if (!ok) {
                            failed.store(true, std::memory_order_relaxed);
                            return;
                        }
                        const uint8_t* dec = lzw_ws.dec_buf.data() + TiffLzwFast::kLiteralPrefixBytes;
                        for (size_t r = 0; r < n_rows; ++r) {
                            size_t dest_row = ny - 1 - (first_row + r);
                            std::memcpy(frame_dst + dest_row * row_bytes, dec + r * row_bytes, row_bytes);
                        }
                    }
#ifdef NGMC_HAVE_LIBDEFLATE
                    else if (task.codec == StripCodec::Deflate) {
                        if (!decomp.d) {
                            decomp.d = libdeflate_alloc_decompressor();
                            if (!decomp.d) {
                                failed.store(true, std::memory_order_relaxed);
                                return;
                            }
                        }
                        size_t actual_out = 0;
                        if (n_rows == 1) {
                            size_t dest_row = ny - 1 - first_row;
                            enum libdeflate_result res = libdeflate_zlib_decompress(
                                decomp.d, src_raw, sp.raw_size,
                                frame_dst + dest_row * row_bytes, expected_bytes, &actual_out
                            );
                            if (res != LIBDEFLATE_SUCCESS || actual_out != expected_bytes) {
                                failed.store(true, std::memory_order_relaxed);
                                return;
                            }
                        } else {
                            if (strip_scratch.size() < expected_bytes)
                                strip_scratch.resize(expected_bytes);
                            enum libdeflate_result res = libdeflate_zlib_decompress(
                                decomp.d, src_raw, sp.raw_size,
                                strip_scratch.data(), expected_bytes, &actual_out
                            );
                            if (res != LIBDEFLATE_SUCCESS || actual_out != expected_bytes) {
                                failed.store(true, std::memory_order_relaxed);
                                return;
                            }
                            for (size_t r = 0; r < n_rows; ++r) {
                                size_t dest_row = ny - 1 - (first_row + r);
                                std::memcpy(frame_dst + dest_row * row_bytes,
                                            strip_scratch.data() + r * row_bytes, row_bytes);
                            }
                        }
                    }
#endif
                }
            }
        });
        decoded_ok = !failed.load();
    }

    // Fail-closed LibTIFF fallback (handles predictors, 16-bit LZW, tiled, etc.).
    if (!decoded_ok) {
        if (TIFFIsTiled(tif)) {
            set_err(out, "Tiled TIFF fallback not implemented; use Python tifffile");
            return -11;
        }
        std::vector<uint8_t> strip_buf;
        for (int f = 0; f < nf; ++f) {
            if (TIFFSetDirectory(tif, (tdir_t)(f0 + f)) != 1) {
                set_err(out, "LibTIFF TIFFSetDirectory failed");
                return -12;
            }
            // row_bytes assumes one sample per pixel; reject RGB/multi-sample frames
            // rather than scattering interleaved channels across rows.
            uint16_t f_spp = 1;
            TIFFGetFieldDefaulted(tif, TIFFTAG_SAMPLESPERPIXEL, &f_spp);
            if (f_spp != 1) {
                set_err(out, "TIFF with SamplesPerPixel != 1 is not supported");
                return -15;
            }
            uint32_t rps = base_h;
            TIFFGetFieldDefaulted(tif, TIFFTAG_ROWSPERSTRIP, &rps);
            if (rps == 0 || rps > base_h) rps = base_h;
            tmsize_t strip_sz = TIFFStripSize(tif);
            if (strip_sz <= 0) {
                set_err(out, "Invalid LibTIFF strip size");
                return -13;
            }
            if (strip_buf.size() < (size_t)strip_sz) strip_buf.resize((size_t)strip_sz);
            uint8_t* frame_dst = dst_base + (size_t)f * frame_bytes;
            tstrip_t n_strips = TIFFNumberOfStrips(tif);
            for (tstrip_t s = 0; s < n_strips; ++s) {
                size_t first_row = (size_t)s * rps;
                if (first_row >= base_h) break;
                size_t n_rows = std::min<size_t>(rps, (size_t)base_h - first_row);
                tmsize_t got = TIFFReadEncodedStrip(tif, s, strip_buf.data(), (tmsize_t)(n_rows * row_bytes));
                if (got < (tmsize_t)(n_rows * row_bytes)) {
                    set_err(out, "LibTIFF TIFFReadEncodedStrip failed");
                    return -14;
                }
                for (size_t r = 0; r < n_rows; ++r) {
                    size_t dest_row = (size_t)base_h - 1 - (first_row + r);
                    std::memcpy(frame_dst + dest_row * row_bytes,
                                strip_buf.data() + r * row_bytes, row_bytes);
                }
            }
        }
    }

    out->data = slot.ptr;
    out->n_frames = nf;
    out->ny = (int)base_h;
    out->nx = (int)base_w;
    out->dtype = base_dtype;
    out->slot_idx = slot_idx;
    out->is_pinned = slot.pinned ? 1 : 0;
    out->n_bytes = total_bytes;
    out->pixel_size = 0.0;
    out->error_msg[0] = '\0';
    return 0;
}

bool ends_with_ci(const std::string& s, const char* suf) {
    size_t slen = std::strlen(suf);
    if (s.size() < slen) return false;
    for (size_t i = 0; i < slen; ++i) {
        if (std::tolower((unsigned char)s[s.size() - slen + i]) != std::tolower((unsigned char)suf[i]))
            return false;
    }
    return true;
}

struct NativeIngestPool {
    SleepingThreadPool workers;
    PinnedSlot slots[2];

    // Background 1-movie prefetch state
    bool direct_mrc = false;
    std::thread bg_thread;
    std::mutex bg_m;
    std::condition_variable bg_cv;
    bool bg_stop = false;
    bool bg_has_job = false;
    bool bg_done = false;
    std::string bg_path;
    int bg_first = 1;
    int bg_last = -1;
    int bg_slot = 0;
    int bg_rc = 0;
    NgmcHostMovie bg_res{};

    explicit NativeIngestPool(int n_threads) : workers(n_threads) {}

    void ensure_bg_started() {
        if (!bg_thread.joinable()) {
            bg_thread = std::thread([this] { bg_loop(); });
        }
    }

    ~NativeIngestPool() {
        {
            std::lock_guard<std::mutex> lk(bg_m);
            bg_stop = true;
        }
        bg_cv.notify_all();
        if (bg_thread.joinable()) bg_thread.join();
        slots[0].drain_retired_main_thread();
        slots[1].drain_retired_main_thread();
        slots[0].release();
        slots[1].release();
    }

    int read_into_slot(const char* path, int first_frame, int last_frame, int slot_idx, NgmcHostMovie* out) {
        std::memset(out, 0, sizeof(*out));
        out->direct_fd = -1;
        out->direct_off = 0;
        if (slot_idx < 0 || slot_idx > 1) {
            set_err(out, "Invalid slot_idx (must be 0 or 1)");
            return -1;
        }
        std::string p(path ? path : "");
        if (ends_with_ci(p, ".tif") || ends_with_ci(p, ".tiff")) {
            return read_tiff_into_slot(path, first_frame, last_frame, slots[slot_idx], slot_idx, workers, out);
        }
        if (ends_with_ci(p, ".mrc") || ends_with_ci(p, ".mrcs")) {
            return read_mrc_into_slot(path, first_frame, last_frame, slots[slot_idx], slot_idx, workers, direct_mrc, out);
        }
        set_err(out, "Unsupported movie extension");
        return -99;
    }

    void bg_loop() {
        for (;;) {
            std::string path;
            int f0 = 1, f1 = -1, sidx = 0;
            {
                std::unique_lock<std::mutex> lk(bg_m);
                bg_cv.wait(lk, [this] { return bg_stop || (bg_has_job && !bg_done); });
                if (bg_stop) return;
                path = bg_path;
                f0 = bg_first;
                f1 = bg_last;
                sidx = bg_slot;
            }
            NgmcHostMovie res{};
            int rc = read_into_slot(path.c_str(), f0, f1, sidx, &res);
            {
                std::lock_guard<std::mutex> lk(bg_m);
                bg_rc = rc;
                bg_res = res;
                bg_done = true;
            }
            bg_cv.notify_all();
        }
    }
};

} // namespace

extern "C" {

void* ngmc_ingest_pool_create(int n_threads) {
    if (n_threads <= 0) {
        const char* env = std::getenv("NGMC_INGEST_THREADS");
        if (env && env[0]) n_threads = std::atoi(env);
    }
    if (n_threads <= 0) {
        unsigned hw = std::thread::hardware_concurrency();
#ifdef __linux__
        cpu_set_t mask;
        CPU_ZERO(&mask);
        if (sched_getaffinity(0, sizeof(mask), &mask) == 0) {
            int avail = CPU_COUNT(&mask);
            if (avail > 0) hw = (unsigned)avail;
        }
#endif
        n_threads = (int)std::max(4u, std::min(24u, hw ? hw : 8u));
    }
    return new NativeIngestPool(n_threads);
}

void ngmc_ingest_pool_destroy(void* vpool) {
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    delete p;
}

void ngmc_ingest_set_direct_mrc(void* vpool, int enable) {
    if (!vpool) return;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    p->direct_mrc = (enable != 0);
}

int ngmc_ingest_read_sync(
    void* vpool,
    const char* path,
    int first_frame,
    int last_frame,
    int slot_idx,
    NgmcHostMovie* out
) {
    if (!vpool || !out) return -1;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    return p->read_into_slot(path, first_frame, last_frame, slot_idx, out);
}

int ngmc_ingest_prefetch_start(
    void* vpool,
    const char* path,
    int first_frame,
    int last_frame,
    int slot_idx
) {
    if (!vpool || !path || slot_idx < 0 || slot_idx > 1) return -1;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    std::unique_lock<std::mutex> lk(p->bg_m);
    p->ensure_bg_started();
    // Wait if a previous job wasn't collected yet
    p->bg_cv.wait(lk, [p] { return !p->bg_has_job; });
    p->bg_path = path;
    p->bg_first = first_frame;
    p->bg_last = last_frame;
    p->bg_slot = slot_idx;
    p->bg_done = false;
    p->bg_has_job = true;
    lk.unlock();
    p->bg_cv.notify_all();
    return 0;
}

int ngmc_ingest_prefetch_wait(void* vpool, NgmcHostMovie* out) {
    if (!vpool || !out) return -1;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    std::unique_lock<std::mutex> lk(p->bg_m);
    if (!p->bg_has_job) {
        set_err(out, "No in-flight prefetch");
        return -2;
    }
    p->bg_cv.wait(lk, [p] { return p->bg_done; });
    int rc = p->bg_rc;
    *out = p->bg_res;
    p->bg_has_job = false;
    p->bg_done = false;
    lk.unlock();
    p->bg_cv.notify_all();
    return rc;
}

void ngmc_ingest_prefetch_cancel(void* vpool) {
    if (!vpool) return;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    std::unique_lock<std::mutex> lk(p->bg_m);
    if (p->bg_has_job) {
        p->bg_cv.wait(lk, [p] { return p->bg_done; });
        p->bg_has_job = false;
        p->bg_done = false;
    }
    lk.unlock();
    p->bg_cv.notify_all();
}

int ngmc_ingest_pin_slot(void* vpool, int slot_idx) {
    if (!vpool || slot_idx < 0 || slot_idx > 1) return -1;
    auto* p = reinterpret_cast<NativeIngestPool*>(vpool);
    return p->slots[slot_idx].pin_main_thread();
}

int ngmc_write_mrc_2d(
    const char* path,
    const float* image,
    int ny,
    int nx,
    float pixel_size,
    int has_stats,
    float dmin,
    float dmax,
    float dmean,
    float rms
) {
    if (!path || !image || ny <= 0 || nx <= 0) return -1;
    const size_t n = (size_t)ny * (size_t)nx;
    if (!has_stats) {
        float lo = image[0], hi = image[0];
        double ref = (double)image[0];
        double s1 = 0.0, s2 = 0.0;
        for (size_t i = 0; i < n; ++i) {
            float v = image[i];
            if (v < lo) lo = v;
            if (v > hi) hi = v;
            double dv = (double)v;
            s1 += dv;
            double d = dv - ref;
            s2 += d * d;
        }
        double mean = s1 / (double)n;
        double d_shift = mean - ref;
        double var = std::max(0.0, s2 / (double)n - d_shift * d_shift);
        dmin = lo;
        dmax = hi;
        dmean = (float)mean;
        rms = (float)std::sqrt(var);
    }

    uint8_t header[1024];
    std::memset(header, 0, sizeof(header));
    int32_t dims[4] = {nx, ny, 1, 2};
    std::memcpy(header + 0, dims, 16);
    int32_t grid[3] = {nx, ny, 1};
    std::memcpy(header + 28, grid, 12);
    float apix = (pixel_size > 0.0f) ? pixel_size : 1.0f;
    float cella[3] = {(float)nx * apix, (float)ny * apix, apix};
    std::memcpy(header + 40, cella, 12);
    float cellb[3] = {90.0f, 90.0f, 90.0f};
    std::memcpy(header + 52, cellb, 12);
    int32_t mapc[3] = {1, 2, 3};
    std::memcpy(header + 64, mapc, 12);
    float stats3[3] = {dmin, dmax, dmean};
    std::memcpy(header + 76, stats3, 12);
    int32_t nversion = 20140;
    std::memcpy(header + 108, &nversion, 4);
    std::memcpy(header + 208, "MAP ", 4);
    header[212] = 0x44;
    header[213] = 0x41;
    std::memcpy(header + 216, &rms, 4);

    ScopedFd fd(::open(path, O_WRONLY | O_CREAT | O_TRUNC, 0666));
    if (fd.fd < 0) return -2;

    auto write_all = [&](const uint8_t* buf, size_t len) -> bool {
        size_t done = 0;
        while (done < len) {
            ssize_t w = ::write(fd.fd, buf + done, len - done);
            if (w < 0) {
                if (errno == EINTR) continue;
                return false;
            }
            done += (size_t)w;
        }
        return true;
    };

    if (!write_all(header, sizeof(header))) return -3;
    if (!write_all(reinterpret_cast<const uint8_t*>(image), n * sizeof(float))) return -4;
    return 0;
}

} // extern "C"
