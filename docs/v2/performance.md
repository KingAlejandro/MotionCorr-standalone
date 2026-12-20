# Next-Gen Motion Correction (`nextgen_mc`) End-to-End Performance

**Target:** Match or beat `v1` (`v0.1.0-rc2`, `main` commit `031ccc93`) end-to-end wall time per movie on identical A100 hardware without changing `#317` (`34160a73`) numerical outputs.

## Current result (quiet host, 2026-12-19 20:22 UTC)

The busy-host ratios in section 1 overstated the speed-up: contention slowed `v1` (16 CPU threads) more than `nextgen_mc`. Re-measured on a quiet host (1-minute load `2.8–5.5`, GPUs 1–3 idle) with the same protocol, script and `v1` binary, on the final v2 head (#323 `d1297a73`, which contains this PR's driver unchanged):

| Workload | Movies | `v1` med s/movie | v2 med s/movie | v2 / `v1` | Peak VRAM (`v1` / v2) |
|---|---:|---:|---:|---:|---:|
| `r12` `4096×4096×40` MRCS | 12 | 0.6107 | 0.6123 | **1.003×** | 6,103 / 23,145 MiB |
| `tut24` `3710×3838×24` TIFF+gain | 24 | 0.3621 | 0.4050 | **1.119×** | 3,371 / 16,547 MiB |
| `r4` `4096×4096×40` MRCS | 4 | 0.7339 | 0.8374 | 1.141× | 6,103 / 23,043 MiB |
| `tut1` | 1 | 1.0037 | 1.6528 | 1.647× | 3,371 / 15,061 MiB |
| `r1` | 1 | 1.2236 | 1.7273 | 1.412× | 6,103 / 20,471 MiB |

So `nextgen_mc` matches `v1` on large batches and is 12–14% slower on batches of up to 24 tutorial-size movies. Steady-state compute is about 0.30 s/movie for both this PR (`dafdee15`) and #323 (301.8 vs 299.5 ms median, same quiet host). The deficit is fixed per-process cost: the first movie takes ~1.8 s (CUDA context, cuFFT plans, allocations, Python imports), which a 24-movie batch does not amortise. Summary data: `docs/v2/timing_20261219/summary.json` (in #323).

## 1. Busy-host paired A/B results (superseded by the quiet-host table above)

**Conditions:**
- Host: `4GPUs` (AMD EPYC 7452, 124 CPUs, 4× NVIDIA A100-PCIE-80GB).
- Slice: `CUDA_VISIBLE_DEVICES=0`, `taskset -c 0-23`, serialized with `flock /tmp/motioncorr-gpu0-correctness.lock`.
- Protocol: 1 warm-up pass per arm (warm OS page cache), then **5 paired, interleaved rounds** alternating `nextgen -> v1` and `v1 -> nextgen`. End-to-end CLI subprocess wall time including disk read, compute, and MRC/metadata write (`--dose_weighting --save_noDW`).
- `v1` binary: `/mnt/clathrin/alex-research-20261218/trackD/build-v1-cuda/motioncorr` (verified identical source SHA-256 to `031ccc93`, `--use_own --gpu 0 --j 16 --patch_x 5 --patch_y 5 --skip_logfile`).
- `nextgen_mc`: `python3 -m research.nextgen_mc.cli` (`libnextgen_mc_cuda.so`, Release `-O3 -arch=sm_80`, `libdeflate` + `libtiff`).
- Contention: **Non-quiet shared host.** Other tracks actively ran on CPUs 24–119 and GPUs 1/3 (host load average `16.0–25.6`; GPU 1/3 utilization `0–100%` across rounds) sharing `/mnt/clathrin` ext4 I/O. Final claims should be re-measured in a quiet window.

| Workload | Movies | `v1` (`031ccc93`) med [min–max] (IQR) | `nextgen_mc` med [min–max] (IQR) | `nextgen / v1` | Wins (`ng`) | Host RSS (`v1` / `ng`) | Peak VRAM (`v1` / `ng`) | Box load (1m) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Tutorial batch (`tut24`)** `3710×3838×24` TIFF+gain | 24 | 0.4239 s/m [0.3772–0.4647] (0.0145) | **0.3927 s/m** [0.3680–0.4114] (0.0058) | **0.926×** (`-7.4%`) | 4 / 5 | 1,011 / 2,409 MiB | 3,371 / 16,543 MiB | 20.7–23.8 |
| **Realistic batch (`r12`)** `4096×4096×40` MRCS | 12 | 0.7267 s/m [0.6902–0.7688] (0.0395) | **0.6157 s/m** [0.5510–0.6742] (0.0212) | **0.847×** (`-15.3%`) | 5 / 5 | 2,804 / **1,059 MiB** | 6,103 / 23,187 MiB | 16.0–18.8 |
| **Realistic mini-batch (`r4`)** `4096×4096×40` MRCS | 4 | **0.8640 s/m** [0.7592–0.9734] (0.1210) | 0.8877 s/m [0.8230–1.0000] (0.0595) | 1.027× (`+2.7%`) | 1 / 5 | 2,803 / **1,059 MiB** | 6,103 / 23,075 MiB | 23.7–24.7 |
| **Single tutorial (`tut1`)** `3710×3838×24` TIFF+gain | 1 | **1.1668 s/m** [1.0075–1.2260] (0.1029) | 1.7747 s/m [1.6972–2.1070] (0.0485) | 1.521× (`+52.1%`) | 0 / 5 | 863 / 1,143 MiB | 3,351 / 15,061 MiB | 23.2–25.6 |
| **Single 4K×40 (`r1`)** `4096×4096×40` MRCS | 1 | **1.5803 s/m** [1.2757–1.8122] (0.3791) | 2.0197 s/m [1.7491–2.3699] (0.2652) | 1.278× (`+27.8%`) | 0 / 5 | 2,802 / **486 MiB** | 6,103 / 20,515 MiB | 21.2–22.9 |

Total batch medians:
- `tut24`: `nextgen_mc` **9.424 s** (best `8.831 s`) vs `v1` **10.173 s**.
- `r12`: `nextgen_mc` **7.389 s** (best `6.612 s`) vs `v1` **8.721 s**.
- `r4`: `nextgen_mc` **3.551 s** vs `v1` **3.456 s**.

## 2. Per-Stage Breakdown: Before (`34160a73`) vs After

Steady-state per-movie median timings inside the movie loop (GPU 0, CPUs 0–23):

### Tutorial `3710×3838×24` (TIFF Adobe Deflate + `gain.mrc`)

| Phase | Baseline `#317` (`34160a73`) | Optimized (`tut24` steady-state med) | Speedup |
|---|---:|---:|---:|
| Host I/O + decode + gain + hot-pixel | 16,243 ms | **0.1 ms** wait (overlapped C++ libdeflate) | >1000× wait |
| H2D upload + GPU unpack/gain + hot-pixel | 339 ms | **5.1 ms** (async H2D + 6-pass GPU radix median) | 66.5× |
| Stage 0 (Global coarse + fine LOO Fourier) | 954 ms | **27.8 ms** | 34.3× |
| Stage 1 (Fixed-pattern + tile spectra + Fisher) | 160 ms | **63.5 ms** | 2.5× |
| Stage 2 (Direct coupled Fourier likelihood) | 338 ms | **88.3 ms** | 3.8× |
| Stage 3 (Tiled Fourier warp + coverage + stats) | 433 ms | **105.6 ms** | 4.1× |
| Write MRCs + JSON | 351 ms | overlapped (4-slot async writer ring) | hidden |
| **Total per-movie loop wall** | **18,830 ms** | **311.3 ms** (`392.7 ms` incl. proc startup/drain) | **60.5× (48× E2E)** |

### Realistic 4K×40 (`4096×4096×40` float32 MRCS, 2.68 GB/movie)

| Phase | Baseline `#317` (`34160a73`) | Optimized (`r12` steady-state med) | Speedup |
|---|---:|---:|---:|
| Host I/O | 774 ms | **0.1 ms** (direct-fd streaming pread) | >1000× |
| H2D upload | 633 ms | **2.6 ms** wait (overlapped with Stage 2) | >200× |
| Stage 0 (Global coarse + fine LOO Fourier) | 1,843 ms | **28.8 ms** | 64.0× |
| Stage 1 (Fixed-pattern + tile spectra + Fisher) | 200 ms | **84.5 ms** | 2.4× |
| Stage 2 (Direct coupled Fourier likelihood) | 916 ms | **143.3 ms** | 6.4× |
| Stage 3 (Tiled Fourier warp + coverage + stats) | 719 ms | **185.4 ms** | 3.9× |
| Write MRCs + JSON | 408 ms | overlapped (4-slot async writer ring) | hidden |
| **Total per-movie loop wall** | **5,510 ms** | **466.5 ms** (`615.7 ms` incl. proc startup/drain) | **11.8× (9.0× E2E)** |

## 3. Optimization Levers Implemented

1. **Native C++ Ingest & Fast MRC Writer** (`cuda/native_ingest.{h,cpp}`):
   - Single-open `mmap` + `TIFFClientOpen` $O(N)$ IFD walk + strip-parallel decoding via condition-variable `SleepingThreadPool` (zero OpenMP spin contention) supporting Deflate/Adobe-Deflate (`libdeflate`, MIT, with clean `NGMC_USE_LIBDEFLATE=0` fallback to LibTIFF), 8-bit LZW (reusing `src/tiff_lzw_fast.h`), and Uncompressed with in-place Y-flip.
   - Zero-allocation **direct-fd streaming MRC** path: uncompressed MRC modes (`0, 1, 2, 6`) pass the validated file descriptor straight to the GPU session's 4-thread `pread_parallel` -> 2×16 MiB double-buffered pinned H2D bounce ring. Eliminates 5.36 GB of anonymous staging RAM, 250 ms page-fault overhead, and 637 ms `munmap` TLB teardown (`r12` host RSS drops to `1,059 MiB` vs `v1`'s `2,804 MiB`).
   - `ngmc_write_mrc_2d` writes 2D MRC outputs directly from GPU-computed header stats (`min/max/mean/rms`) with zero extra Python pass.
2. **Resident GPU Session & Multi-Movie Overlap** (`cuda/resident_session.cuh`, `cuda/nextgen_mc_cuda.cu`, `cli.py`, `pipeline.py`):
   - Persistent `MovieGPUSession` with grow-only `DeviceBuf<T>`, stream-bound `CufftPlanCache`, cached `d_gain` and `d_H_dose`, 2-bank `d_frames_bank[2]`, dedicated `h2d_stream` + worker thread, and a 4-slot output ring (`RawHostBuf`) feeding a 2-worker async writer pool.
   - Format-aware overlap scheduling: compressed TIFF movies decode in C++ across Stages 0–2 and start uint16 async H2D before Stage 3; uncompressed MRCs start async H2D right before Stage 2 (Stage 2 reads only `d_F_tiles`, leaving `d_frames_bank` untouched and finishing H2D before Stage 3 D2H begins).
   - Compact raw upload + GPU unpack/gain + exact 6-pass 11-bit IEEE-754 radix-select GPU median hot-pixel cleaning (`~5 ms` vs `1,289 ms` CPU).
3. **Full GPU Stage 0** (`stage0_global.py`, `cuda/nextgen_mc_cuda.cu`):
   - Downsampling, Tukey windowing, R2C FFT, whitening, pairwise C2R cross-correlation, and fine leave-one-out Fourier refinement (`_refine_global_fourier`) all execute on device inside `MovieGPUSession` (`954–1,843 ms` -> `28–29 ms`).
4. **Stage 1–3 Execution Structure (Math-Identical)**:
   - Resident `d_bmap` sentinel in Stage 1 (zero 57 MB D2H+H2D round-trip), 3D-grid tile extraction (zero 64-bit divisions), 1.5 GB tile batch cap.
   - Active-$k$ compaction (`W_eff > 0` is 30–47% on tutorial, 17–22% on 4K×40) + shared-memory per-frame displacement cache in Stage 2 (`~1.1 ms/eval`), plus exact algebraic CPU speedups (factored Kronecker + outlier-delta `build_fisher_hessian`, `cho_factor`/`cho_solve`, Schur-complement + `eigh` MacKay EB, BLAS-factored `point_displacement_covariance`, `OPENBLAS_NUM_THREADS=1` to eliminate 64-thread futex thrashing on 24 CPUs).
   - Stage 3 3D-grid extraction, cached `d_H_dose`, GPU border-only coverage mask (`0.1 ms` vs `303–477 ms` CPU), and sync-free GPU stats reduction. Exact `sinf`/`expf`/`sqrtf` retained in `k_stage3_combine_fourier_fast` to preserve `< 1e-4` DW relRMSE.

## 4. Numerical Parity & Unit Tests

### 30-Movie Parity vs Unmodified `#317` (`34160a73`)

Verified end-to-end through `run_movie_batch_cuda` (overlapped prefetch + direct-fd MRC + async H2D + fast MRC write) against reference `.npz` outputs captured from unmodified `34160a73`:

| Dataset | Movies | Field `max \|Δu_f0\|` (gate `≤ 1e-3 px`) | Field median `\|Δu_f0\|` | DW `max relRMSE` (gate `≤ 1e-4`) | noDW `max relRMSE` (gate `≤ 1e-4`) | Gate |
|---|---:|---:|---:|---:|---:|---|
| Tutorial (`3710×3838×24`, TIFF+gain) | 24 | **5.647e-4 px** | 3.747e-5 px | **8.601e-5** | **7.315e-5** | **PASS** |
| Realistic (`4096×4096×40`, MRCS) | 6 | **6.852e-4 px** | 6.928e-5 px | **7.210e-5** | **5.949e-5** | **PASS** |

Per-fixture realistic breakdown:

| Fixture | `max \|Δu_f0\|` (px) | DW relRMSE | noDW relRMSE | Coverage diff pixels |
|---|---:|---:|---:|---:|
| `dose05-s00` | 2.497e-6 | 5.867e-7 | 5.711e-7 | 0 |
| `dose1-s00` | 2.530e-6 | 8.654e-7 | 8.242e-7 | 0 |
| `dose2-s00` | 4.987e-5 | 1.518e-5 | 9.581e-6 | 1 |
| `outmodel-s00` | 8.868e-5 | 6.187e-6 | 4.540e-6 | 1 |
| `exp_r3_doming-d1-s00` | 6.852e-4 | 7.210e-5 | 5.949e-5 | 23 |
| `zero_control-s00` | 9.791e-5 | 4.301e-5 | 1.879e-5 | 23 |

*Diagnostic coverage mask note:* Across `24 × 14.2M = 341.7M` tutorial pixels and `6 × 16.8M = 100.7M` realistic pixels, `29` and `48` extreme border pixels (`< 5e-7` fraction) differ by `1/N` where bilinearly interpolated border coordinates fall within float32 rounding (`~1e-7 px`) of `0.0` or `W-1`/`H-1` (discrete step-function tie).

### Unit Tests

All **14/14** unit tests in `research/nextgen_mc/tests/test_nextgen_mc.py` pass on `4GPUs` GPU 0, none skipped (7 original tests including CPU fp64 oracle; 4 new discriminating tests: TIFF/MRC bit-exact ingest & error handling, GPU vs CPU hot-pixel cleaning, GPU vs NumPy Stage 0, overlapped multi-movie batch driver; 3 review regressions: output stems never collide, multi-sample TIFF is rejected, resident odd-width ds=1 Stage 0 falls back to host frames). Fallback compilation with `NGMC_USE_LIBDEFLATE=0` also succeeds cleanly.

## 5. What Remains Slower Than `v1` and Why

1. **Single-movie (`tut1`, `r1`) and tiny-batch (`r4`) CLI wall time:** `nextgen_mc` pays `~0.8–1.0 s` of fixed one-time overhead per process that `v1` (compiled C++ binary) avoids or minimizes: Python + NumPy/SciPy import (`~0.17 s`), CUDA context init (`~0.28 s`), first-movie cuFFT plan creation + device buffer `cudaMalloc` (`~0.30 s`), and final output write drain + `cudaFree` teardown (`~0.25 s`). On `tut1` (`1.77 s` vs `1.17 s`) and `r1` (`2.02 s` vs `1.58 s`) this dominates; on `r4` (`3.55 s` vs `3.46 s`, `+2.7%`) it nearly cancels out; on `r12` (`0.616` vs `0.727 s/m`, `-15.3%`) and `tut24` (`0.393` vs `0.424 s/m`, `-7.4%`), steady-state throughput (`0.311 s/m` tutorial, `0.467 s/m` 4K×40) wins decisively.
2. **Extra disk output volume:** `nextgen_mc` writes three full-resolution 2D MRCs per movie (`_DW.mrc`, `.mrc`, `_coverage.mrc`) plus `_Bmot.mrc` and JSON — 50% more full-frame output bytes than `v1`'s two MRCs (`_DW.mrc`, `.mrc`), increasing final write-drain latency on busy shared storage.

## 6. Stage 0 GPU Adaptive Temporal Pooling (K3 Low-Dose, 2026-12-20)

PR #326 added adaptive temporal pooling to Stage 0 (`research/nextgen_mc/stage0_global.py`) to recover low-SNR K3 capture when the initial pairwise graph fails its consistency check (`residual > 2 * ds`). In #326, pooled pairwise correlations fell back to NumPy on CPU (`~3.5 s/movie` in Stage 0, `4.02 s/movie` end-to-end on EMPIAR-10579 K3 movies).

This branch (`perf/v2-stage0-pool-gpu-20261220`, branched from `eval/dataset2-20261220` and kept independent of PR #327) moves temporal pooling onto the GPU inside `MovieGPUSession` via `k_temporal_pool_frames` and `ngmc_session_stage0_pairwise_pooled` (averaging resident `d_s0_ds` into a separate `d_s0_pool` buffer so full-frame fine LOO refinement is preserved, computing the exact passband whitening median across all pooled groups, and fixing a tail-block `__syncthreads()` bug in `k_s0_build_bp`). Non-pooled datasets (tutorial, DEV/TEST census) never trigger pooling and remain on the unchanged unpooled path.

### Quiet-Window 3-Way Timing (8 × EMPIAR-10579 K3 `2046×2880×76` MRCS)

Measured on `4GPUs` (`CUDA_VISIBLE_DEVICES=0`, `taskset -c 0-23`, `OPENBLAS_NUM_THREADS=1`, `flock /tmp/motioncorr-gpu0-correctness.lock`, GPUs 1–3 at `0%` throughout, 1-minute load `2.04–11.09` settling to `2.04–3.91` in rounds 4–5). Protocol: 1 warm-up + 5 paired rotating rounds across 8 distinct K3 movies spanning all three triggered group sizes (`3× group=4`, `2× group=8`, `3× group=16`).

| Arm | Median s/movie [min–max] (IQR) | Stage 0 med (ms/m) | Speedup vs `#326` | Ratio vs `v1` | Peak VRAM |
|---|---:|---:|---:|---:|---:|
| `#326` CPU pooled (`dataset2/candidate`) | 4.0201 [3.9888–4.1756] (0.1207) | 3,532.3 | 1.00× | 4.776× | 21,563 MiB |
| `v1` (`031ccc93`) | 0.8418 [0.8264–0.8970] (0.0453) | — | 4.78× | 1.000× | 4,363 MiB |
| **GPU pooled (`perf/v2-stage0-pool-gpu-20261220`)** | **0.6494** [0.6298–0.6700] (0.0253) | **58.8** | **6.19×** (**60.1×** Stage 0) | **0.771×** (**1.30×** faster, 5/5 wins) | 21,857 MiB |

### Parity & Tests

- **K3 run-to-run floor (`#326` run1 vs run2, n=8):** `max |Δu_f0| = 0.000e+00 px`, `DW relRMSE = 1.51e-8`, `noDW relRMSE = 1.50e-8`, `group_mismatch = 0`.
- **K3 GPU pooled vs frozen `#326` (`dataset2/arms/v2_capture_fix`, n=8):** `max |Δu_f0| = 2.29e-7 px` (gate `≤ 1e-3 px`), `DW relRMSE = 8.65e-8` (gate `≤ 1e-4`), `noDW relRMSE = 8.99e-8` (gate `≤ 1e-4`), `8/8` identical `stage0_temporal_group_size` (`4, 4, 4, 8, 8, 16, 16, 16`).
- **Tutorial no-trigger parity (`tut24` vs `#326`, n=24):** `0/24` pooling triggers, `max |Δu_f0| = 0.000e+00 px`, `DW relRMSE = 2.00e-8`, `noDW relRMSE = 1.99e-8`, identical defect stats.
- **Unit tests:** `45/45` passed (`0` skipped) on GPU 0, including the new `test_low_dose_many_frame_known_motion_gpu_matches_cpu` test using the `#319` low-dose real-drift fixture (verifying zero CPU fallback and GPU-vs-CPU parity).
3. **Peak GPU VRAM:** Double-buffered `d_frames_bank[2]` + resident tile/reconstruction buffers peak at `16.5 GiB` (tutorial) and `23.2 GiB` (4K×40) vs `v1`'s `3.4–6.1 GiB`. Fits comfortably on 80 GB A100 and 24+ GB GPUs; for 12–16 GB GPUs, a single-bank flag (`enable_prefetch=False` / single `d_frames_bank`) would cut 4K×40 VRAM by `2.68 GiB` and reducing Stage 1/3 batch caps would cut another `6–8 GiB`.
4. **Shared-host measurement noise:** All runs were collected under active multi-tenant load (`load 16–25.6`, GPUs 1/3 up to 100%). Interleaved A/B pairing controls for drift, but quiet-window re-measurement is recommended before publishing final production throughput numbers.
