// SPDX-License-Identifier: GPL-2.0-or-later
// Native C++ movie ingest (single-open strip-parallel TIFF + parallel-pread MRC)
// with 2-slot pinned host staging and 1-movie background prefetcher for nextgen_mc.

#ifndef NGMC_NATIVE_INGEST_H_
#define NGMC_NATIVE_INGEST_H_

#include <cstddef>
#include <cstdint>

extern "C" {

// Compact pixel dtype codes shared across C/CUDA/Python.
enum NgmcDtype {
    NGMC_DTYPE_UINT8   = 0,
    NGMC_DTYPE_UINT16  = 1,
    NGMC_DTYPE_INT8    = 2,
    NGMC_DTYPE_INT16   = 3,
    NGMC_DTYPE_FLOAT32 = 4,
};

struct NgmcHostMovie {
    void* data;         // Pointer into PinnedSlot (valid until slot is reused), or nullptr if direct_fd >= 0
    int n_frames;
    int ny;
    int nx;
    int dtype;          // NgmcDtype
    int slot_idx;
    int is_pinned;      // 1 if cudaHostRegister'd
    size_t n_bytes;
    double pixel_size;  // > 0 if present in MRC header, else 0.0
    int direct_fd;      // >= 0 if uncompressed MRC ready for direct streaming pread into GPU bounce ring
    int64_t direct_off; // byte offset of first requested frame in direct_fd
    char error_msg[256];
};

// Pool lifecycle
void* ngmc_ingest_pool_create(int n_threads);
void  ngmc_ingest_pool_destroy(void* pool);

// Enable/disable zero-allocation direct-fd mode for uncompressed MRC files (default 0).
void  ngmc_ingest_set_direct_mrc(void* pool, int enable);

// Synchronous read into slot_idx (0 or 1). Returns 0 on success.
int ngmc_ingest_read_sync(
    void* pool,
    const char* path,
    int first_frame,
    int last_frame,
    int slot_idx,
    NgmcHostMovie* out
);

// Start asynchronous prefetch into slot_idx (0 or 1). Returns 0 on launch.
int ngmc_ingest_prefetch_start(
    void* pool,
    const char* path,
    int first_frame,
    int last_frame,
    int slot_idx
);

// Wait for in-flight prefetch and populate *out. Returns 0 on success.
int ngmc_ingest_prefetch_wait(void* pool, NgmcHostMovie* out);

// Cancel any in-flight prefetch cleanly.
void ngmc_ingest_prefetch_cancel(void* pool);

// Pin slot_idx on the calling (main/CUDA) thread via cudaHostRegister.
// Returns 0 on success (non-fatal if unsupported).
int ngmc_ingest_pin_slot(void* pool, int slot_idx);

// Fast MRC 2D writer using precomputed (or fast C++ single-pass) header stats.
// If has_stats == 0, computes min/max/mean/rms in one C++ pass before writing.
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
);

} // extern "C"

#endif // NGMC_NATIVE_INGEST_H_
