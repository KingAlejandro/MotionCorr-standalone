// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <cfloat>
#include <cmath>
#include <cstddef>

namespace mc_ccf {
#ifdef __CUDACC__
#define MC_CCF_INLINE __host__ __device__ inline
#else
#define MC_CCF_INLINE inline
#endif

// Coordinates are signed displacements in the search window, plus at
// most one sample for the interpolation stencil.
MC_CCF_INLINE float sample(const float *map, int nx, int ny, int x, int y)
{
    return map[static_cast<std::size_t>(y < 0 ? ny + y : y) * nx + (x < 0 ? nx + x : x)];
}

// A symmetric pair of lobes can split by a few float roundoff errors in
// the FFT. Compare every candidate with the *fixed* strict maximum. Using
// approximate equality inside a parallel max reduction is not transitive.
MC_CCF_INLINE bool reflectedPeak(const float *map, int nx, int ny,
                                int x, int y, int mx, int my, float peak)
{
    const float value = sample(map, nx, ny, x, y);
    const float tolerance = (4.f * FLT_EPSILON) * fabsf(peak);
    if (!(peak - value <= tolerance) || !(fabsf(peak) <= FLT_MAX))
        return false;
    // An adjacent sample belongs to the same subpixel fit.
    if (x >= mx - 1 && x <= mx + 1 && y >= my - 1 && y <= my + 1)
        return false;
    for (int dy = -1; dy <= 1; ++dy)
        for (int dx = -1; dx <= 1; ++dx) {
            if (dx == 0 && dy == 0) continue;
            const float a = sample(map, nx, ny, x + dx, y + dy);
            const float b = sample(map, nx, ny, mx - dx, my - dy);
            if (!(a < value && b < peak && fabsf(a - b) <= tolerance))
                return false;
        }
    return true;
}
#undef MC_CCF_INLINE
} // namespace mc_ccf
