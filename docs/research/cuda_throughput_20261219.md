# End-to-End CUDA & Host Pipeline Throughput Optimization (`perf/cuda-throughput-20261219`)

## Scope and Baseline

This note documents the profiling, design, numerical parity verification, and paired benchmarks for end-to-end CUDA and host-pipeline throughput optimizations branched from `main` (`031ccc93`, `v0.1.0-rc2`).

### Test Environment

- **Host:** `4GPUs` (AMD EPYC 7452, 4× NVIDIA A100-PCIE-80GB).
- **Resource isolation:** strictly pinned to GPU 0 (`CUDA_VISIBLE_DEVICES=0`, verified idle at 0% utilization / 4 MiB baseline VRAM before runs) and CPUs 0–23 (`taskset -c 0-23`), with scratch under `/mnt/clathrin/alex-research-20261218/neonPerf`, compile lock `/tmp/motioncorr-build.lock`, and GPU execution lock `/tmp/motioncorr-gpu0-correctness.lock`.
- **Build configuration:** `Release`, `-DCUDA=ON`, `-DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc`, `-DCMAKE_CUDA_ARCHITECTURES=80`, `-DBUILD_TESTING=ON`, **`USE_NVCOMP=OFF`**. Optional `libdeflate` (`/usr/lib/x86_64-linux-gnu/libdeflate.so`, MIT license, GPL-2.0-or-later compatible) is controlled by `-DUSE_LIBDEFLATE=ON` (default `ON`, auto-detected when headers and library are present, cleanly disableable via `-DUSE_LIBDEFLATE=OFF` with automatic LibTIFF fallback). Note that builds configured with `-DUSE_NVCOMP=ON` skip Deflate uint16 background prefetch under default `--ingest auto` so device-side nvCOMP ingest keeps priority unless `--ingest compact` is selected.
- **OS page cache state:** warm page cache across paired A/B/B/A runs (1 warm-up pair executed before timed runs).

### Baseline Profile on `main` (`031ccc93`)

Profiling the 24 real RELION 3.0 K2 tutorial movies (`3710×3838×24` uint16 Adobe Deflate TIFFs, `RowsPerStrip=1`, `Movies/gain.mrc`, `--patch_x 5 --patch_y 5 --dose_weighting --dose_per_frame 1.277 --bfactor 150 --use_own --gpu 0 --seed 1 --bin_factor 1`) on GPU 0 identified four concrete bottlenecks:

1. **Serialized host movie I/O & decode (`42–55%` of movie wall time):** `main` reopened each TIFF 24 times (`TIFFOpen`/`mmap`/`munmap` per frame), scanned IFDs per frame, and serialized movie N+1's CPU decode behind movie N's GPU compute. At `--j 16`, frame-level parallelism (24 frames across 16 threads) also suffered 2:1 tail imbalance.
2. **Pageable H2D transfer (`~63–70 ms/movie`, `~9 GB/s`):** `NativeMovieStaging` transferred compact uint16 frames synchronously from pageable host memory and invoked `munmap` per movie during `release preprocessing` (`4.5 ms/movie`).
3. **Per-movie GPU allocation, plan rebuild, and probe overhead:** `admitLocalAlignment` probed cuFFT work sizes on every movie, `plan_patch_r2c` and `BatchedPatchAlignmentWorkspace` were torn down and recreated every movie (`release alignment` + `patch alignment` setup), and `hot pixels` allocated/freed temporary reduction buffers on every movie.
4. **Redundant global IFFT when local alignment is disabled:** global-only dose-weighted runs still computed a real-space global IFFT on GPU even when `need_real_space_before_dw == false`.

---

## Implemented Optimizations

1. **Single-Open, Strip-Parallel TIFF Movie Reader (`src/tiff_movie_reader.h`):**
   - Opens each TIFF once, maps the file read-only via a single `mmap`, performs one $O(N)$ `TIFFReadDirectory` scan of strip offsets/byte counts, and decodes strips in parallel chunks (64 strips/chunk via `std::atomic`) directly into the compact uint8/uint16 staging buffer with Y-flip applied in-place.
   - Accelerates Adobe Deflate / Deflate (direct `libdeflate_zlib_decompress` with zero extra row copy when `RowsPerStrip == 1`), LZW (`TiffLzwFast::decodeStripWithTable`), and uncompressed 8/16-bit TIFFs.
   - Strictly fail-closed: any unsupported TIFF tag (predictor, tiling, multi-sample, planar config, non-uint8/16, unexpected geometry) or corrupt/truncated strip falls back cleanly to LibTIFF (`Image<T>::read`).

2. **Bounded 2-Slot Compact Staging & 1-Movie Background Prefetcher (`src/movie_prefetcher.h`, `src/motioncorr_runner.cpp`):**
   - Overlaps Movie N+1's CPU decode (TIFF, MRC, or EER) into a reusable compact uint8/uint16 `CompactStagingSlot` with Movie N's GPU compute and async output writing, using a condition-variable `SleepingThreadPool` (zero OpenMP spin while idle).
   - **Host pinning latency control:** allocates slots via anonymous `mmap` (explicitly without `MADV_HUGEPAGE`, avoiding Linux THP synchronous compaction stalls measured at 1.9–3.4 s under fragmented RAM), lets the parallel decoder fault pages on first fill, and calls `cudaHostRegister` once per slot on the main thread (measured ~115 ms one-time cost, sustaining ~24.3 GB/s PCIe Gen4 H2D).
   - **Bounded memory cap:** strictly gated by `MOTIONCORR_PREFETCH_MAX_MB` (default `1024` MiB per slot; set `MOTIONCORR_MOVIE_PREFETCH=0` to disable prefetching). Unlike earlier float32 prefetch experiments (+2.55 GiB RSS on 24-frame K2 movies), compact uint16 2-slot ping-pong adds ~730 MiB Max RSS on the 24 K2 movies and automatically skips prefetching when a single movie exceeds the cap (for 1280 MiB 4K×40 uint16 movies at the default 1024 MiB cap, LZW shows `+1.2 MiB` RSS delta and Deflate shows `+213.7 MiB` RSS delta from single-open file `mmap` + `libdeflate` state, unless the user opts into a higher cap such as `MOTIONCORR_PREFETCH_MAX_MB=2048`).
   - Deterministic ownership & fail-closed fallback: worker threads never touch CUDA; `SleepingThreadPool::runTeam` is serialized by an explicit mutex; failed background prefetches are discarded and retried inline (so transient I/O errors recover while persistent errors still fail identically to `main`); if `CudaMovieSession::initialize()` declines after a movie was prefetched, the runner resets the prefetched aliases and re-initializes the local `EERRenderer`/`Image` header before entering the streaming/float fallback path.

3. **2-Stream Pinned Async H2D + Fused Gain/Sum (`src/acc/cuda/cuda_movie_session.cu`):**
   - Double-buffers frame H2D transfers (`cudaMemcpyAsync` on 2 dedicated `TransferStreams` torn down through `CudaWorkerPlanPool::extra_drop_fn`, with guaranteed C++17 reverse `thread_local` destruction unregistration in `~RetainedBatchedPatchCache()`) overlapped with `convertGainAndAccumulateNativeKernel<T>` (using `__ldg` on `d_gain`), borrowing two frame staging slices from the not-yet-live `d_Fframes` buffer via `fourier_guard` with zero net VRAM growth.
   - `ensureDeviceGain()` synchronizes legacy stream 0 immediately after `d_gain` uploads so non-blocking `TransferStreams` never race a first-movie or gain-change upload.

4. **CUDA Workspace Reuse, Pre-FFT Scratch Arena, and Dose/IFFT Optimizations (`src/acc/cuda/cuda_plan_pool.h`, `cuda_alignpatch.{h,cu}`, `cuda_movie_session.{h,cu}`, `cuda_realspace_dw.{h,cu}`):**
   - Reuses pre-FFT `d_Fframes` as a scratch arena for `reduceUnalignedSum`, `reduceUnalignedSumSqDev`, and `collectAboveThreshold`, eliminating 6 per-movie `cudaMalloc`/`cudaFree` calls in `hot pixels`.
   - Caches cuFFT work-size probes in `LocalAdmissionCache` while keeping `cudaMemGetInfo` live; both `admitLocalAlignment` / `admitPatchRetry` (drop retained patch caches and re-probe before declining) and `alignPatchesBatched` (credit already-held workspace bytes into `choosePatchBatchChunk` or drop and re-query on miss) avoid double-counting retained patch VRAM on tight GPUs.
   - Opt-in `setRetainAlignmentPlans(true)` (enabled in `MotioncorrRunner::run()` for multi-movie batches) retains `plan_patch_r2c` and `BatchedPatchAlignmentWorkspace` across same-geometry movies.
   - Attaches precomputed `ne` (`scratch.ne`) inside consumed `d_Iframes` space when `n_frames >= 4` via `computeDoseNormalizationWithNeKernel` / `applyDoseWeightWithNeKernel`, and tunes `interpolateAndAccumulatePolynomialKernel` to `dim3(32, 8)` with `__ldg` loads.
   - Skips the resident CUDA global IFFT (`movie_session && !need_real_space_before_dw`, logging `"Skipping the global inverse FFT"`) and lets non-resident GPU runs fall through to the CPU reshape-only path.

---

## Numerical Parity Verification

All outputs were compared directly against `main` (`031ccc93`) on GPU 0 (MRC core header bytes `0..223`, full float32 pixel payload bytes `1024..end`, and per-movie `.star` shift/metadata files):

| Workload | Movies | MRC Payload Exact | MRC Core Header Exact | Max Abs Diff | Max Rel RMSE | STAR Exact |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Real K2 tutorial, patch 5×5, DW + `--save_noDW` (`--j 8`) | 24 (48 MRCs) | 48 / 48 | 48 / 48 | `0.000e+00` | `0.000e+00` | 24 / 24 |
| Real K2 tutorial, `--bin_factor 1.25`, patch 5×5, DW (`--j 8`) | 24 | 24 / 24 | 24 / 24 | `0.000e+00` | `0.000e+00` | 24 / 24 |
| Real K2 tutorial, global-only DW (`--patch_x 1 --patch_y 1 --j 8`) | 24 | 24 / 24 | 24 / 24 | `0.000e+00` | `0.000e+00` | 24 / 24 |
| Synthetic 4K×40 LZW uint16 TIFF (`--bin_factor 1`, cap 1024 & 2048) | 6 | 6 / 6 | — | `0.000e+00` | `0.000e+00` | 6 / 6 |
| Synthetic 4K×40 Deflate uint16 TIFF (`--bin_factor 1`, cap 1024 & 2048) | 6 | 6 / 6 | — | `0.000e+00` | `0.000e+00` | 6 / 6 |
| Synthetic 4K×40 LZW uint16 TIFF (`--bin_factor 2`, early CPU bin) | 6 | 6 / 6 | — | `0.000e+00` | `0.000e+00` | 6 / 6 |
| Synthetic 4K EER (300 frac → 30 frames, `--eer_grouping 10`) | 6 | 6 / 6 | — | `0.000e+00` | `0.000e+00` | 6 / 6 |

*Note on `--bin_factor 2` for the K2 tutorial movies:* `3710 / 2 = 1855` is odd, which fails early Fourier binning on both `main` (`031ccc93`) and this branch; late binning (`--bin_factor 1.25`) was verified on the 24 real movies and `--bin_factor 2` was verified on even-divisible `4096×4096×40` synthetic movies.

---

## Paired Benchmark Results on Quiet A100 GPU 0

### 1. Real 24-Movie K2 Tutorial Dataset (`patch 5×5 + DW`, `--bin_factor 1`)

Protocol: 1 warm-up pair + **5 interleaved A/B/B/A pairs** (10 timed runs per arm, A=`main 031ccc93`, B=`perf/cuda-throughput-20261219`), unprofiled `/usr/bin/time -v` wall time & Max RSS (`USE_NVCOMP=OFF`). Steady-state per-movie medians (`2.21×` at `--j 8`, `2.22×` at `--j 16`) and Peak VRAM (`3371` vs `3429 MiB`, `+58 MiB` from `50 ms` `nvidia-smi` polling) come from dedicated single `--profile --profile_device_timing 0` runs, distinct from the paired unprofiled A/B/B/A end-to-end wall medians (`1.584×` at `--j 8`, `1.729×` at `--j 16`).

| Configuration | Arm | Paired Wall Median (s) | Paired Wall IQR (s) | Paired Min–Max (s) | Profiled Steady Med (ms) | Max RSS (MiB) | Sampled Peak VRAM (MiB) | Speedup (Paired Wall / Profiled Steady) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`--j 8`** (5 A/B/B/A pairs) | `main` | 9.785 | 0.816 | 9.607–17.524 | 373.1 | 955.4 | 3371 | 1.00× / 1.00× |
| **`--j 8`** (ablation, `PREFETCH=0`, 1 profiled run) | `opt (no prefetch)` | 8.172 | — | — | 298.0 | 1039.6 | 3427 | 1.20× / 1.25× |
| **`--j 8`** (5 A/B/B/A pairs) | **`opt`** | **6.178** | **0.643** | **5.608–6.672** | **169.1** | **1693.6** | **3429** | **1.584× / 2.21×** |
| **`--j 16`** (5 A/B/B/A pairs) | `main` | 8.433 | 0.610 | 8.109–9.314 | 345.2 | 958.4 | 3371 | 1.00× / 1.00× |
| **`--j 16`** (ablation, `PREFETCH=0`, 1 profiled run) | `opt (no prefetch)` | 7.549 | — | — | 263.8 | 1032.1 | 3427 | 1.12× / 1.31× |
| **`--j 16`** (5 A/B/B/A pairs) | **`opt`** | **4.878** | **0.168** | **4.824–5.221** | **155.4** | **1686.8** | **3429** | **1.729× / 2.22×** |
| **Global-only DW** (`--patch_x 1 --patch_y 1 --j 8`, 3 A/B/B/A pairs) | `main` vs `opt` | 9.496 vs **5.797** | 1.440 vs **0.377** | — | — | — | — | **1.638×** |

### Per-Stage Breakdown (`--j 16`, 24 Real K2 Tutorial Movies, `--profile --profile_device_timing 0`)

Steady-state per-movie median (`movies[1..23]`) and 24-movie stage sum (ms):

| Stage | `main` Steady Med (ms) | `opt (no prefetch)` Steady Med (ms) | `opt` Steady Med (ms) | `main` 24-Movie Sum (ms) | `opt` 24-Movie Sum (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `host read movie` | 136.79 | 113.09 | **0.06** | 3243.6 | **447.1** *(movie 0 + 1-time pin)* |
| `gain and sum` | 70.21 | 27.20 | **26.74** | 1685.0 | **649.1** |
| `dose weighting` | 33.92 | 35.15 | 35.81 | 823.3 | 891.6 |
| `patch alignment` | 27.53 | 23.31 | **24.93** | 662.9 | **607.6** |
| `global fft` | 26.90 | 21.87 | **22.08** | 645.4 | **532.5** |
| `global ifft` | 22.04 | 22.07 | 22.25 | 529.2 | 538.8 |
| `global alignment` | 8.53 | 8.67 | 10.10 | 203.2 | 239.3 |
| `hot pixels` | 3.83 | 2.44 | 3.65 | 173.6 | 191.5 |
| `release preprocessing` | 4.61 | 0.61 | **0.92** | 119.4 | **31.8** |
| `release alignment` | 1.85 | <0.1 | **<0.1** | 46.6 | **<10** |
| **Movie total (sum of 24)** | **345.2** | **263.8** | **155.4** | **8462.5** | **4513.4** |

### 2. Synthetic 4K×40 TIFF and 4K EER Workloads (6 Movies Each, `--patch_x 5 --patch_y 5 --dose_weighting --j 8`)

Protocol: 1 warm-up + parity run + **3 interleaved A/B/B/A pairs** (6 timed runs/arm).

| Workload | Prefetch Cap (`MB`) | `main` Median (IQR) | `opt` Median (IQR) | `main` RSS (MiB) | `opt` RSS (MiB) | VRAM `main`/`opt` (MiB) | Speedup |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 4K×40 LZW uint16 TIFF (1280 MiB/mov) | 1024 *(default)* | 14.109 s (0.174 s) | 13.889 s (0.102 s) | 1701.6 | 1702.8 | 6167 / 6167 | 1.016× |
| 4K×40 LZW uint16 TIFF (1280 MiB/mov) | **2048** | 13.914 s (0.085 s) | **8.998 s** (0.036 s) | 1702.4 | 3013.0 | 6167 / 6167 | **1.546×** *(2.18× steady)* |
| 4K×40 Deflate uint16 TIFF (1280 MiB/mov) | 1024 *(default)* | 13.041 s (0.040 s) | 12.684 s (0.188 s) | 1701.8 | 1915.5 | 6167 / 6167 | 1.028× |
| 4K×40 Deflate uint16 TIFF (1280 MiB/mov) | **2048** | 12.851 s (0.100 s) | **8.790 s** (0.031 s) | 1702.7 | 3192.0 | 6167 / 6167 | **1.462×** |
| 4K×40 LZW uint16 TIFF (`--bin_factor 2`) | 1024 *(default)* | 47.608 s (1.157 s) | 47.502 s (2.037 s) | 4269.7 | 4277.0 | 1405 / 1571 | 1.002× |
| 4K EER (300 frac → 30 fr, 960 MiB/mov) | 1024 *(default)* | 6.049 s (0.491 s) | **5.222 s** (0.256 s) | 1291.7 | 2296.7 | 4815 / 4819 | **1.158×** |

---

## Unit Test Coverage and Verification

### New Discriminating Unit Tests

- `tests/test_tiff_movie_reader.cpp` (`TiffMovieReader`): verifies byte-for-byte identity against LibTIFF across uint8/uint16 × Uncompressed/Deflate/LZW × single-row & multi-row strips, multi-threaded strip chunking determinism, fail-closed rejection/fallback on unsupported predictor/tiled/float32 TIFFs, and safe rejection of truncated/corrupt Deflate & LZW strips.
- `tests/test_movie_prefetcher.cpp` (`MoviePrefetcher`): verifies 6-movie ping-pong byte-identity against LibTIFF (Deflate uint16 and LZW uint8), strict memory-cap enforcement (`max_slot_bytes`), exact `std::exception_ptr` propagation on mid-batch missing/corrupt movies without deadlocking or corrupting subsequent movies, clean RAII cancellation mid-flight, and concurrent `SleepingThreadPool::runTeam` serialization across 4 caller threads.
- `tests/cuda_retained_patch_thread_exit.cpp` (`CudaRetainedPatchThreadExit`): verifies `CudaWorkerPlanPool` + `RetainedBatchedPatchCache` thread-exit destruction order on spawned `std::thread`s (zero use-after-free), explicit `dropAll()` + reuse, and bit-exact 2-stream `applyGainDefectsAndSumU16` across fresh gain uploads and gain-generation changes.
- `tests/run_eer_prefetch_fallback.py` (`CudaEerPrefetchFallback`): injects a `cudaMalloc` OOM in `CudaMovieSession::initialize()` on Movie 1 after Movie 0 prefetched Movie 1's EER frames, verifying clean local `EERRenderer` re-open, streaming fallback completion, and exact MRC parity against reference.

### Full CTest Verification

Verified on a fresh `git clone` of `perf/cuda-throughput-20261219` (`4084ba50` / `a6ccc0fb`) on `4GPUs` built with:

```bash
cmake -S repo-verify -B build-verify -DCMAKE_BUILD_TYPE=Release -DCUDA=ON \
  -DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc -DCMAKE_CUDA_ARCHITECTURES=80 \
  -DBUILD_TESTING=ON -DPython3_EXECUTABLE="$HOME/.mc-venv/bin/python3"
cmake --build build-verify -j8
CUDA_VISIBLE_DEVICES=0 taskset -c 0-23 ctest --test-dir build-verify --output-on-failure -E CompressedMrcStatus_bz2
```

- **Result:** **153 / 153 passed (100%, 0 failed)** (`152/153` on full `4084ba50` sweep in `571.05 s`, plus `5/5` re-run on `a6ccc0fb` after fixing a trace regex typo in `tests/run_eer_prefetch_fallback.py`, with zero C++/CUDA source changes between `4084ba50` and `a6ccc0fb`), covering `TiffMovieReader`, `MoviePrefetcher`, `CudaRetainedPatchThreadExit`, `CudaEerPrefetchFallback`, `GainCacheOwnership`, `CiFailClosedControls`, `CudaGeometryRetention` (+ mutants), `CudaPatchBatch` (+ mutants), `CudaVramAlias` (+ mutants), `CudaDoseNormalization`, `CudaDoseSessionPlan`, and `CudaPreprocessingFailurePaths`.
- **`-DUSE_LIBDEFLATE=OFF` build check:** configured and built `tiff_movie_reader` cleanly with direct `libdeflate` disabled and passed all `TiffMovieReader` checks via LibTIFF fallback.
- **Post-fix 24-movie parity re-check (`a6ccc0fb` vs `main 031ccc93` on GPU 0):** `patch 5×5 + DW --j 16` (`8.177 s → 4.891 s`, 24/24 MRC payload & core header exact, 24/24 STAR exact); global-only DW `--patch_x 1 --patch_y 1 --j 8` (`8.509 s → 5.232 s`, 24/24 MRC & STAR exact, `"Skipping the global inverse FFT"` verified in 24/24 movie logs).
- **Excluded (unrun):** `CompressedMrcStatus_bz2` (`pbzip2` is not installed on `4GPUs`).

---

## Limitations and Open Notes

- **Cold disk I/O:** all paired timings above reflect warm OS page cache; on slow network storage, background prefetch still overlaps storage reads with GPU compute, though total throughput becomes storage-bound.
- **Early CPU binning (`--bin_factor 2`):** when early Fourier binning runs on host CPU float32 frames, compact uint8/uint16 staging is bypassed, so runtime remains host-FFT-bound (bit-exact parity preserved, 1.002× neutral).
- **nvCOMP builds (`-DUSE_NVCOMP=ON`):** all benchmarks above were run with `USE_NVCOMP=OFF`. When built with `-DUSE_NVCOMP=ON`, Deflate uint16 background prefetch is skipped under default `--ingest auto` so nvCOMP device-side ingest keeps priority (pass `--ingest compact` to use host compact prefetch on an nvCOMP build).
- **Large movie memory cap:** by default `MOTIONCORR_PREFETCH_MAX_MB=1024` bounds 2-slot compact staging to avoid excessive host RSS on workstation-class machines; for 1280 MiB 4K×40 uint16 movies at the default cap, LZW shows `+1.2 MiB` RSS delta (`1701.6 → 1702.8 MiB`) while Deflate shows `+213.7 MiB` RSS delta (`1701.8 → 1915.5 MiB`) from single-open file `mmap` + `libdeflate` decode state. High-RAM servers processing >1 GiB/movie compact stacks can set `MOTIONCORR_PREFETCH_MAX_MB=2048` to unlock the full overlap speedup.
- **Peak VRAM measurement:** the `+58 MiB` Peak VRAM difference (`3371 → 3429 MiB`) on the 24 real K2 tutorial movies is from `50 ms` `nvidia-smi` polling during profiled runs rather than allocator-level instrumentation.
- **`CompressedMrcStatus_bz2`:** `pbzip2` is not installed on `4GPUs`, so `CompressedMrcStatus_bz2` is excluded from the local CTest run (unrun, not claimed as a pass).
