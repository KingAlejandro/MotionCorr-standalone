// SPDX-License-Identifier: GPL-2.0-or-later
#ifndef MOTIONCORR_MOVIE_PAGES_H
#define MOTIONCORR_MOVIE_PAGES_H

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cerrno>
#include <sys/mman.h>
#include <unistd.h>

// Large private input buffers incur hundreds of thousands of first-touch
// faults per movie. Ask Linux to use transparent huge pages where possible.
// Only advise whole pages inside this allocation. Never round into a neighbour.
inline void adviseMoviePages(void *buffer, std::size_t bytes)
{
#if defined(__linux__) && defined(MADV_HUGEPAGE)
    if (bytes < 8u * 1024 * 1024) return;
    const int saved = errno;
    const long page = sysconf(_SC_PAGESIZE);
    if (page > 0) {
        const std::size_t skip = (page - reinterpret_cast<std::uintptr_t>(buffer) % page) % page;
        if (bytes > skip) {
            const std::size_t length = (bytes - skip) / page * page;
            if (length) (void)madvise(static_cast<char *>(buffer) + skip, length, MADV_HUGEPAGE);
        }
    }
    errno = saved;
#else
    (void)buffer;
    (void)bytes;
#endif
}

// Only hint fresh movie allocations. Under glibc, smaller blocks or
// allocator overrides can keep these pages in a shared heap arena.
inline void adviseMovieHeap(void *buffer, std::size_t bytes)
{
#if defined(__GLIBC__) && defined(__linux__)
    if (bytes <= 32u * 1024 * 1024 || std::getenv("MOTIONCORR_MALLOC_REUSE") ||
        std::getenv("MALLOC_MMAP_THRESHOLD_") || std::getenv("GLIBC_TUNABLES")) return;
    adviseMoviePages(buffer, bytes);
#else
    (void)buffer;
    (void)bytes;
#endif
}
#endif
