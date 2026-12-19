// SPDX-License-Identifier: GPL-2.0-or-later
/* Discriminating GPU tests for retained patch workspace + TransferStreams:
 *
 *   1. Thread-exit destruction order: initializes CudaWorkerPlanPool BEFORE
 *      RetainedBatchedPatchCache on spawned std::threads, populates both
 *      TransferStreams and retained BatchedPatchAlignmentWorkspace/PatchPrepEntry,
 *      and verifies clean thread exit with zero use-after-free when
 *      ~RetainedBatchedPatchCache() runs before ~CudaWorkerPlanPool().
 *   2. Explicit pool.dropAll() followed by reuse on a later movie and clean
 *      thread exit.
 *   3. Exact numerical parity of 2-stream applyGainDefectsAndSumU16 against a
 *      host reference on first movie and across a gain_generation change
 *      (verifying stream-0 d_gain upload visibility to non-blocking streams).
 */

#include "src/acc/cuda/cuda_movie_session.h"
#include "src/acc/cuda/cuda_plan_pool.h"
#include "src/image.h"
#include "src/multidim_array.h"

#include <cmath>
#include <cstdio>
#include <sstream>
#include <thread>
#include <vector>

namespace {

int g_failures = 0;

void check(bool cond, const char *msg) {
    if (!cond) {
        std::fprintf(stderr, "FAIL: %s\n", msg);
        ++g_failures;
    } else {
        std::printf("PASS: %s\n", msg);
    }
}

void buildMovieAndGain(int nx, int ny, int n_frames, int seed,
                       std::vector<Image<unsigned short>> &frames,
                       MultidimArray<float> &gain,
                       MultidimArray<float> &expected_sum) {
    frames.resize(n_frames);
    gain.reshape(ny, nx);
    expected_sum.reshape(ny, nx);
    expected_sum.initZeros();
    for (int y = 0; y < ny; ++y) {
        for (int x = 0; x < nx; ++x) {
            const float g = 0.75f + 0.01f * static_cast<float>((x * 7 + y * 13 + seed) % 50);
            DIRECT_A2D_ELEM(gain, y, x) = g;
        }
    }
    for (int f = 0; f < n_frames; ++f) {
        frames[f]().reshape(ny, nx);
        for (int y = 0; y < ny; ++y) {
            for (int x = 0; x < nx; ++x) {
                const unsigned short v = static_cast<unsigned short>((f * 17 + x * 3 + y * 5 + seed) % 251);
                DIRECT_A2D_ELEM(frames[f](), y, x) = v;
                DIRECT_A2D_ELEM(expected_sum, y, x) += static_cast<float>(v) * DIRECT_A2D_ELEM(gain, y, x);
            }
        }
    }
}

bool runOneMovie(int nx, int ny, int n_frames, int seed, uint64_t gain_gen,
                 bool expect_exact_sum, std::ostringstream &log) {
    std::vector<Image<unsigned short>> frames;
    MultidimArray<float> gain, expected_sum, got_sum;
    buildMovieAndGain(nx, ny, n_frames, seed, frames, gain, expected_sum);

    CudaMovieSession session(nx, ny, n_frames, 0, log);
    session.setRetainAlignmentPlans(true);
    session.setGainGeneration(gain_gen);
    if (!session.initialize()) return false;
    if (!session.applyGainDefectsAndSumU16(frames, &gain, got_sum, true)) return false;

    if (expect_exact_sum) {
        for (int y = 0; y < ny; ++y) {
            for (int x = 0; x < nx; ++x) {
                if (std::fabs(DIRECT_A2D_ELEM(got_sum, y, x) - DIRECT_A2D_ELEM(expected_sum, y, x)) > 1e-4f) {
                    std::fprintf(stderr, "Gain sum mismatch at (%d,%d): got %g expected %g\n",
                                 x, y, DIRECT_A2D_ELEM(got_sum, y, x), DIRECT_A2D_ELEM(expected_sum, y, x));
                    return false;
                }
            }
        }
    }

    if (!session.computeGlobalForwardFFT()) return false;
    if (!session.computeGlobalInverseFFT()) return false;

    const int pw = 32, ph = 32;
    const int n_groups = n_frames;
    std::vector<int> g_start(n_groups), g_size(n_groups, 1);
    for (int i = 0; i < n_groups; ++i) g_start[i] = i;

    if (!session.admitLocalAlignment(pw, ph, n_groups, 150.0, 1.0)) return false;
    std::vector<CudaMovieSession::PatchBox> boxes = {
        {0, 0, pw, ph}, {32, 0, pw, ph}, {0, 32, pw, ph}, {32, 32, pw, ph}
    };
    std::vector<CudaMovieSession::PatchBatchOutcome> outcomes;
    session.alignPatchesBatched(boxes, n_groups, g_start.data(), g_size.data(),
                                150.0, 5, 1.0, 4, outcomes);
    if (outcomes.size() != boxes.size()) return false;
    for (const auto &o : outcomes) {
        if (!o.done) return false;
    }
    if (!session.releasePatchAlignmentWorkspace()) return false;
    session.release();
    return true;
}

} // namespace

int main() {
    int n_dev = 0;
    if (cudaGetDeviceCount(&n_dev) != cudaSuccess || n_dev < 1) {
        std::fprintf(stderr, "FAIL: no CUDA device available\n");
        return 1;
    }

    // 1. Spawn multiple worker threads that initialize CudaWorkerPlanPool before
    //    RetainedBatchedPatchCache, populate TransferStreams + retained patch
    //    workspace + patch_prep, and exit naturally.
    for (int iter = 0; iter < 3; ++iter) {
        bool ok = false;
        bool prep_held = false;
        bool extra_registered = false;
        std::thread worker([&]() {
            // Explicitly construct CudaWorkerPlanPool first (reverse-order UAF repro).
            mc_cuda::CudaWorkerPlanPool &pool = mc_cuda::getWorkerPlanPool();
            std::ostringstream log;
            ok = runOneMovie(64, 64, 4, 10 + iter, static_cast<uint64_t>(iter + 1), true, log);
            prep_held = pool.patch_prep.held();
            extra_registered = (pool.extra_drop_fn != nullptr);
            // Thread exits here: ~RetainedBatchedPatchCache() must unregister
            // from `pool` before ~CudaWorkerPlanPool() runs.
        });
        worker.join();
        check(ok && prep_held && extra_registered,
              "spawned thread retained patch cache + TransferStreams and exited cleanly");
    }

    // 2. Multi-movie reuse with gain generation change, explicit dropAll(), then
    //    another movie and clean thread exit.
    {
        bool ok1 = false, ok2 = false, ok3 = false;
        bool dropped_clean = false;
        std::thread worker([&]() {
            mc_cuda::CudaWorkerPlanPool &pool = mc_cuda::getWorkerPlanPool();
            std::ostringstream log;
            ok1 = runOneMovie(64, 64, 4, 100, 1, true, log);
            // Movie 2 reuses retained patch workspace & plans, with a NEW gain generation
            // (exercises stream-0 d_gain upload synchronization before non-blocking streams).
            ok2 = runOneMovie(64, 64, 4, 200, 2, true, log);
            dropped_clean = pool.dropAll(nullptr) && !pool.patch_prep.held();
            // Movie 3 recreates TransferStreams + retained patch workspace after dropAll().
            ok3 = runOneMovie(64, 64, 4, 300, 3, true, log);
        });
        worker.join();
        check(ok1 && ok2 && dropped_clean && ok3,
              "multi-movie retained patch reuse, gain-change sync, dropAll(), and thread exit");
    }

    std::printf("\n%s (%d failures)\n", g_failures ? "FAILED" : "PASSED", g_failures);
    return g_failures ? 1 : 0;
}
