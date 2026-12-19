# MotionCorr `v1` Optimizations Backport (2026-12-19)

Branch: `perf/v1-optimizations-backport-20261219` off `main` (`031ccc93`, `v0.1.0-rc2`).

## Summary

This branch backports proven sprint optimizations and correctness fixes onto `v1` without changing any `v1` motion model, CCF geometry/weighting, reflected-peak tie-breaking, dose-weighting curve, bilinear warp weight arithmetic, or STAR/MRC metadata format (preserving failure/publication semantics except for the two PR #308 input/logging fixes noted below: rejecting `--bfactor <= 0`/NaN/inf and logging per-micrograph `mic.pre_exposure`):

1. **GPU-resident early binning (`--bin_factor > 1`, from PR #311) + binned geometry retention:**
   - Keeps `CudaMovieSession` resident under default early binning, Fourier-cropping each frame directly into binned `d_Fframes` (`cropScaleFourierKernel`) with the exact `cropInFourierSpace()` index map and unbinned `1/(nx*ny)` float scale.
   - Extends `CudaWorkerPlanPool::GeometryEntry` with `(bin_nx, bin_ny)` and `fframes_bytes` so binned sessions retain their frame buffers, R2C/C2R plans, shared work area, and inverse tile across movies (`session and device ingest` steady median `0.43 ms/movie`, eliminating PR #311's ~11 ms/movie per-movie plan/alloc churn).
2. **CUDA global-IFFT elision + `#259` double-precision warp border decision + safety guards (from PR #308):**
   - Skips `computeGlobalInverseFFT()` when `!need_real_space_before_dw` (uses PR #308's cleaner elision and single `GlobalIfftElisionCuda` test, avoiding PR #311's duplicate).
   - Evaluates CUDA real-space polynomial coordinates, frame coefficients, and `mc_warp::floorToInt` in double so border branch decisions match the CPU (`#259`), while preserving exact float interpolation weights so `CudaDoseNormalization` and `CudaDoseSessionPlan` remain bit-identical.
   - Adds `mc_warp::floorToInt` NaN/overflow saturation on CPU and CUDA, `--bfactor` positive/finite validation, `mic.pre_exposure` log fix, and `#pragma omp parallel for` on the CPU even/odd sum loop. (The RELION-inherited general-model `y1 >= ny - 1` branch in `src/motioncorr_runner.cpp` is left untouched.)
3. **`v1`-safe GPU kernel & pipeline optimizations (bit-identical to `main`):**
   - **Cross-patch batched `v1` alignment (`src/acc/cuda/cuda_alignpatch.cu`):** replaces per-patch serial kernel loops with cross-patch `computeReferenceBatchedKernel`, parallel `computeCCFBatchedKernel`, `findPeakAndInterpolateBatchedKernel`, and `fourierShiftBatchedKernel` (passing active patch indices by value to keep the 7-allocation workspace contract intact); retains a `thread_local` pinned host buffer for async shift D2H/H2D transfers; optimizes `findPeakAndInterpolateDevice` with warp-shuffle reductions and a mathematically exact `thread_max` guard that skips the second reflected-peak scan for non-near-peak threads; tunes default `MOTIONCORR_PATCH_BATCH` from `4` to `8` (lowest combined alignment + teardown latency on A100 while preserving `#226` VRAM admission and halving on smaller GPUs).
   - **Coalesced `(32, 8)` 2D thread blocks and `__ldg` read-only loads (`cuda_alignpatch.cu`, `cuda_realspace_dw.cu`, `cuda_movie_session.cu`).**
   - **2-stream pinned double-buffered native H2D overlap (`applyGainDefectsAndSumNative` in `src/acc/cuda/cuda_movie_session.cu`):** overlaps pinned async H2D DMA on `ingest_copy_stream` with `convertGainAndAccumulateNativeKernel` in strict ascending frame order `0..n_frames-1` on stream 0, borrowing slot 1 from dead `d_Fframes` under `FourierStorageGuard` (zero extra VRAM; frame 0 retains synchronous `cudaMemcpy` into `stage` so fault-injection controls remain intact).
   - **`admitLocalAlignment` cuFFT workspace-size cache (`src/acc/cuda/cuda_movie_session.cu`):** caches the pure `(device, patch_w, patch_h, wx, wy, n_groups) -> (prep_work, align_work)` query integers so `release preprocessing` avoids creating/destroying two probe cuFFT plans on every movie (`110.9 -> 13.8 ms`, ~8× faster) while still calling `cudaMemGetInfo()` live every movie.

## Hardware, Build, and Commands

- **Host:** `4GPUs` (`4-gpu-vm`), NVIDIA A100 80GB PCIe GPU 3 (`CUDA_VISIBLE_DEVICES=3`), CPUs `96-119` (`taskset -c 96-119`), serialized via `flock /tmp/motioncorr-gpu3-correctness.lock` (GPU) and `flock /tmp/motioncorr-build.lock` (build). Idle GPU 3 (`0%`, 4 MiB baseline) during paired benchmarks.
- **Scratch:** `/mnt/clathrin/alex-research-20261218/neonV1Opt` (real git clones `src-main` at `031ccc93` and `src-cand` on `perf/v1-optimizations-backport-20261219`).
- **Build:**
  ```bash
  export PATH="/usr/local/cuda/bin:$HOME/.mc-venv/bin:$PATH"
  cmake -S <src> -B <build> -DCMAKE_BUILD_TYPE=Release -DCUDA=ON \
      -DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc -DCMAKE_CUDA_ARCHITECTURES=80 \
      -DBUILD_TESTING=ON -DPython3_EXECUTABLE="$HOME/.mc-venv/bin/python3"
  cmake --build <build> -j8
  ```
- **Inputs:**
  - `--bin_factor 1` modes: all 24 unmodified RELION 3.0 tutorial movies (`/home/alex/MotionCorr-standalone/relion30_tutorial/movies.star`, `3710 x 3838 x 24` uint16 Deflate TIFF + `Movies/gain.mrc`).
  - `--bin_factor 2` mode: derived `3708 x 3836 x 24` uint16 Deflate TIFFs (`rowsperstrip=1`) + cropped `3708 x 3836` `gain.mrc` (rows `2..3837`, cols `0..3707` matching the TIFF row flip), because `3710/2 = 1855` and `3838/2 = 1919` are odd and rejected identically on `main` and this branch.
- **Benchmark invocation (all modes):**
  `--i movies.star --use_own --dose_weighting --dose_per_frame 1.277 --bfactor 150 --gainref Movies/gain.mrc --gpu 0 --j 8 --seed 1 --skip_logfile --profile <jsonl> --profile_device_timing 0` plus mode flags. Warm-up pair followed by 5 alternating pairs (`main -> cand`, `cand -> main`, ...); GPU 3 memory sampled every 50 ms via `nvidia-smi`.

## Verification Results

### Full CTest Suite (`4GPUs`, real git clone)

- **CPU suite (`ctest -LE "cuda|hardware" -j8 --output-on-failure`):** **96/96 passed**, 1 skipped (`CompressedMrcStatus_bz2`, `pbzip2` absent), 0 failed — including `CiFailClosedControls`, `CpuWarpGuards`, `RunnerExposure`, and `Runner_invalid`.
- **CUDA/hardware suite (`ctest -L "cuda|hardware" -j1 --output-on-failure`):** **69/69 passed**, 0 failed — including all frozen oracles and compiled mutants:
  - `CudaDoseNormalization`, `CudaDoseSessionPlan`
  - `CudaRealspaceBorderBranch` + 8 `CudaRealspaceBorderBranchMutant_*`
  - `CudaHermitianInverse` + `CudaHermitianCCF` + all Hermitian mutants
  - `CudaPatchBatch` + 6 `CudaPatchBatchMutant_*`
  - `CudaVramAlias` + 4 `CudaVramAliasMutant_*`
  - `CudaEarlyBinning` + 5 `CudaEarlyBinningMutant_*` + `CudaEarlyBinningRunner`
  - `CudaGeometryRetention` (extended with `testBinnedReuseAndEviction`) + 3 `CudaGeometryRetentionMutant_*`
  - `CudaU16StagingEquivalence` (extended with `runPipelinedU16Check`, asserting `lastNativeIngestUsedPipeline()`) + `CudaU16StagingEquivalenceMutant_wrong_slot`
  - `GlobalIfftElisionCuda`, `CudaLocalAdmission`, `CudaDeviceGainPool`, `CudaDeviceGainCleanupFatal`, and all fault-injection suites.

### 24-Movie Numerical Parity vs `main` (`031ccc93`)

| Mode | Byte-identical MRCs | Byte-identical STARs | Differing pixels (of total) | Median relRMSE | Max relRMSE | Max global shift diff (px) | Max local coeff diff | Candidate determinism |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `bin1` `1x1` DW | **24 / 24** | **24 / 24** | **0** / 341,735,520 | `0.0` | `0.0` | `0.0` | — | 24/24 MRC, 24/24 STAR |
| `bin1` `5x5` DW | 19 / 24 | **24 / 24** | **7** / 341,735,520 | `0.0` | `4.77e-5` | `0.0` | `0.0` | 24/24 MRC, 24/24 STAR |
| `bin2` `5x5` DW | 0 / 24 | 0 / 24 | 75,967,940 (FFTW vs cuFFT) | **`9.83e-7`** | `2.03e-5` | `1.00e-5` | `8.55e-6` | 24/24 MRC, 24/24 STAR |

**Explanation of the 7 differing pixels in `bin1` `5x5` DW (out of 341,735,520):**
All 24 STAR files (global shifts and polynomial coefficients) are 100% byte-identical, and `341,735,513 / 341,735,520` pixels are bit-identical. The 7 differing pixels are exclusively PR #308's `#259` double-precision border-branch fix matching CPU semantics: 5 edge pixels (`00028` `(3707, 2946)` `+0.0202`, `00029` `(3709, 1074)` `+0.0256`, `00030` `(3487, 1)` `-0.0111`, `00036` `(2066, 3837)` `+1.0248`, `00045` `(0, 1812)` `-0.0445`) plus 2 interior integer-cell transitions (`00029` `(2642, 3796)` and `00036` `(89, 617)`) differing by 1 ULP (`0.000000`). Candidate outputs at `MOTIONCORR_PATCH_BATCH=4` and `25` are 24/24 byte-identical to each other.

### Paired Before (`main`) vs After Benchmarks on GPU 3 (Warm-up + 5 Alternating Pairs)

Values are `median [Q1, Q3]` across 5 pairs on 24 movies; engine time excludes `host read movie` and `read gain`.

| Mode | Arm | End-to-End Wall (s) | Speedup | Non-I/O Engine (ms) | Engine Speedup | Peak GPU 3 VRAM (MiB) |
|---|---|---|---:|---|---:|---:|
| `bin1` `5x5` DW | `main` | `9.263 [9.198, 9.500]` | — | `4981.6 [4918.9, 5028.6]` | — | 3371 |
| `bin1` `5x5` DW | `cand` | `9.330 [8.956, 9.366]` | 0.99×* | **`4864.1 [4744.0, 4922.5]`** | **1.02× (−117.5 ms)** | 3413 |
| `bin1` `1x1` DW | `main` | `8.947 [8.524, 9.004]` | — | `4240.2 [4155.6, 4281.4]` | — | 3295 |
| `bin1` `1x1` DW | `cand` | **`8.080 [8.019, 8.163]`** | **1.11× (−0.87 s)** | **`3584.0 [3582.6, 3600.1]`** | **1.18× (−656.2 ms)** | 3295 |
| `bin2` `5x5` DW | `main` | `85.682 [84.950, 89.534]` | — | `80326.7 [79528.6, 83883.7]` | — | 1033 |
| `bin2` `5x5` DW | `cand` | **`8.067 [8.065, 8.127]`** | **10.62×** | **`3348.6 [3322.9, 3417.8]`** | **23.99×** | 2353 |

*\*In `bin1` `5x5` DW, wall time is neutral (`0.99×` with overlapping IQRs) and the −117.5 ms non-I/O engine difference (after paying +33.1 ms for `#259` double-precision polynomial border checks) has nearly touching IQRs (`[4918.9, 5028.6]` vs `[4744.0, 4922.5] ms`) and is smaller than host TIFF decode jitter (`host read movie` median delta +119.7 ms).*

### Key Per-Stage Medians (24-Movie Total ms / Steady-State Movie Median ms)

| Stage | `bin1` `5x5` (`main` → `cand`) | `bin1` `1x1` (`main` → `cand`) | `bin2` `5x5` (`main` → `cand`) |
|---|---:|---:|---:|
| `gain and sum` | 1500.8 → **1484.1** (61.00 → **58.20**) | 1601.6 → **1521.7** (61.92 → **60.17**) | 1436.9 → 1444.3 (58.14 → **57.27**) |
| `global fft` | 633.2 → 633.4 (26.27 → 26.28) | 644.1 → **638.0** (26.40 → 26.44) | 62261.5 → **703.7** (2560.68 → **29.25**) |
| `global alignment` | 192.8 → 193.3 (8.25 → **8.20**) | 201.6 → **195.9** (8.45 → **8.26**) | 2179.9 → **83.2** (82.58 → **3.31**) |
| `global ifft` | 531.5 → 531.8 (22.14 → 22.18) | 531.5 → **1.3** (22.15 → **0.04**) | 3326.4 → **128.9** (129.03 → **5.34**) |
| `patch alignment` | 657.7 → **638.6** (26.62 → **26.10**) | — | 7947.4 → **308.6** (326.65 → **12.45**) |
| `dose weighting` | 806.6 → 839.7 (33.18 → 34.62)† | 790.7 → **784.0** (32.19 → **32.08**) | 1663.0 → **233.2** (66.38 → **9.04**) |
| `release preprocessing` | 110.9 → **13.8** (4.22 → **0.27**) | — | 0.4 → 16.1 (0.02 → 0.50) |
| `session and device ingest` | 179.4 → 190.3 (0.42 → 0.50) | 199.7 → **180.3** (0.58 → 0.58) | 0.5 → 182.0 (0.01 → **0.43**) |
| `release alignment` | 42.4 → 44.6 (1.59 → 1.63) | — | 11.4 → 35.8 (0.47 → 1.38) |

*†The +1.43 ms/movie (+33.1 ms/24 movies) in `bin1` `5x5` `dose weighting` is the double-precision polynomial evaluation required by PR #308's `#259` border-branch fix (`bin1` `1x1` with null model is −6.6 ms faster).*

## Rejected Experiments (Not Shipped)

Three candidate micro-optimizations were measured on idle GPU 3 and dropped before final commit:
- **Precomputed `d_ne` critical-dose plane in `applyDoseWeightKernel`:** added +0.28 ms/movie on A100 because reading 4 extra bytes/pixel from HBM exceeded A100 SFU `powf` latency.
- **2-pass fused `computeRefAndCCFBatchedKernel` + per-movie `cudaHostAlloc`:** thrashed L2 cache across 25 patches and paid ~1.2 ms/movie OS page-pinning overhead; replaced with parallel 2-stage cross-patch `computeReferenceBatchedKernel` + `computeCCFBatchedKernel` and a worker-retained `thread_local` pinned shift pool.
- **OpenMP multi-threaded `memcpy` inside `applyGainDefectsAndSumNative`:** caused intermittent ~300–600 ms OpenMP/NUMA stalls on `bin1` `1x1` and `bin2` `5x5`; reverted to plain `std::memcpy`, which gave consistent −17 to −80 ms gains across runs.

## Limitations

- `nvCOMP` (`USE_NVCOMP`) was not built or run on `4GPUs` (including with binned sessions); the compact uint16 host-staging route was exercised.
- `CompressedMrcStatus_bz2` was skipped because `pbzip2` is not installed on `4GPUs`.
- `--bin_factor 2` timings use the cropped `3708 x 3836` tutorial inputs (identical across `main` and candidate); fractional bin factors (e.g. `1.5`) are covered by `CudaEarlyBinning` unit tests, not end-to-end 24-movie runs.
- No direct paired `MOTIONCORR_PATCH_BATCH=4` vs `8` ablation was run on the final commit (parity across `4` and `25` was verified 24/24 byte-identical).
