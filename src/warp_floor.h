// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <cmath>

namespace mc_warp {
#ifdef __CUDACC__
#define MC_WARP_INLINE __host__ __device__ inline
#else
#define MC_WARP_INLINE inline
#endif

// floor() of a real-space source coordinate as an int, for the bilinear warp.
// A plain (int)floor(v) is undefined for NaN, infinity and values outside the
// int range, which a corrupt or extrapolated motion model can produce. Here
// they saturate at +-2^30: NaN and very negative values take the "before the
// first pixel" border fallback (what x86 cvttsd2si already gave), very large
// ones the "past the last pixel" fallback. The bound leaves room for x0 + 1.
// CPU and CUDA share this function so their branch decisions cannot drift.
MC_WARP_INLINE int floorToInt(double v)
{
    const double limit = 1073741824.0; // 2^30
    if (!(v >= -limit)) return -(1 << 30); // also NaN
    if (v > limit) return 1 << 30;
    return (int)floor(v);
}
} // namespace mc_warp
