# Next-Gen Motion Correction (`nextgen_mc`) End-to-End Performance

**Target:** Match or beat `v1` (`v0.1.0-rc2`, `main` commit `031ccc93`) end-to-end wall time per movie on identical A100 hardware without changing `#317` (`34160a73`) numerical outputs.

## Current result (quiet host, 2026-12-19 20:22 UTC)

Superseded by Section 7 (2× numeric defaults: 1.98–2.37× faster than this v2 on batches, 1.81–2.43× faster than `v1`), and before that for batch throughput and VRAM by Section 6 (#327: 1.22–1.57× faster than `v1` on multi-movie batches, 33–38% lower peak VRAM) and for K3 low-dose movies by Section 6.6 (#328).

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
3. **Peak GPU VRAM:** Double-buffered `d_frames_bank[2]` + resident tile/reconstruction buffers peak at `16.5 GiB` (tutorial) and `23.2 GiB` (4K×40) vs `v1`'s `3.4–6.1 GiB`. Fits comfortably on 80 GB A100 and 24+ GB GPUs; for 12–16 GB GPUs, a single-bank flag (`enable_prefetch=False` / single `d_frames_bank`) would cut 4K×40 VRAM by `2.68 GiB` and reducing Stage 1/3 batch caps would cut another `6–8 GiB`.
4. **Shared-host measurement noise:** All runs were collected under active multi-tenant load (`load 16–25.6`, GPUs 1/3 up to 100%). Interleaved A/B pairing controls for drift, but quiet-window re-measurement is recommended before publishing final production throughput numbers.

---

## 6. Throughput, VRAM and GPU Stage 0 Pooling (#327, #328; 2026-12-20)

#327 (6.1–6.5) and #328 (6.6) were developed and timed on separate branches from the same v2 base and are combined in `v2`. Their timings below are per-branch; neither branch was timed with the other's changes, so the combined effect on K3 (#327 pipeline changes on top of #328 GPU pooling) is unmeasured. Merged-head test and parity results are in `docs/v2/README.md`.

### #327: 2× efficiency investigation (`perf/v2-2x-20261220`)

**Goal:** Push `nextgen_mc` (`v2`) end-to-end CLI throughput toward `2×` over the `79e233a6`/`d1297a73` baseline (`tut24 ≤ 0.2025 s/movie`, `r12 ≤ 0.306 s/movie`) with zero scientific change (all 30 reference movies within `max |Δu_f0| ≤ 1e-3 px`, DW/noDW `relRMSE ≤ 1e-4`, identical defect counts, defaults unchanged).

**Outcome:** Verified **1.32–1.47×** end-to-end speedup on batches (**1.47×** on `r12` [best `1.59×`], **1.32–1.35×** on `tut24`, **1.37×** on `r4`, **1.19–1.20×** on single movies), **1.22×–1.57× faster than `v1`** on all multi-movie batches (`tut24`, `r4`, `r12`), and **33–38% lower peak VRAM** (`9.5–15.4 GiB`, down from `15.1–23.1 GiB`), at `~1e-7` numerical parity. Full `2×` end-to-end is blocked by A100 cuFFT and fixed startup/drain floors under unmodified algorithms and defaults (quantified in Section 6.5).

### 6.1 Quiet-Host Paired 3-Way Timing (v2 baseline vs v2 optimized vs `v1`)

**Conditions:** `4GPUs` (AMD EPYC 7452, A100-PCIE-80GB), `CUDA_VISIBLE_DEVICES=0`, `taskset -c 0-23`, `OPENBLAS_NUM_THREADS=1`, serialized with `flock /tmp/motioncorr-gpu0-correctness.lock`. Coordinated quiet window (`QUIET_REQUEST`): GPUs 1–3 at `0%` utilization across all rounds; 1-minute load `3.5–6.3`. Protocol: 1 warm-up + 5 rotating 3-way rounds (`new`, `base` = `final_timing/repo`, `v1` = `031ccc93`), full CLI subprocess wall time including disk reads, compute, and MRC/JSON writes.

| Workload | Movies | v2 baseline med [min–max] | **v2 optimized med [min–max]** | Speedup vs v2 base | `v1` (`031ccc93`) med | Speedup vs `v1` | Peak VRAM (base → **new**) | 1m load |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`tut24`** `3710×3838×24` TIFF+gain | 24 | 0.3958 s/m [0.3896–0.4090] | **0.3003 s/m** [0.2962–0.3031] | **1.32×** | 0.3665 s/m | **1.22×** | 16,547 → **10,941 MiB** (-33.9%) | 5.2–6.3 |
| **`r12`** `4096×4096×40` MRCS | 12 | 0.5868 s/m [0.5752–0.5889] | **0.3982 s/m** [0.3697–0.4136] | **1.47×** | 0.6235 s/m | **1.57×** | 23,145 → **15,407 MiB** (-33.4%) | 4.7–6.1 |
| **`r4`** `4096×4096×40` MRCS | 4 | 0.8445 s/m [0.8181–0.8621] | **0.6155 s/m** [0.6084–0.6268] | **1.37×** | 0.7305 s/m | **1.19×** | 23,043 → **15,305 MiB** (-33.6%) | 3.5–4.7 |
| **`tut1`** single TIFF+gain | 1 | 1.6542 s [1.6468–1.7108] | **1.3904 s** [1.3840–1.4223] | **1.19×** | 1.0210 s | 0.73× | 15,061 → **9,457 MiB** (-37.2%) | 4.1–5.1 |
| **`r1`** single 4K×40 MRCS | 1 | 1.7532 s [1.7282–1.7810] | **1.4557 s** [1.3926–1.4617] | **1.20×** | 1.2242 s | 0.84× | 20,471 → **12,733 MiB** (-37.8%) | 3.5–4.3 |

Total batch medians:
- `tut24`: **7.207 s** vs `9.500 s` v2 baseline (`8.797 s` `v1`).
- `r12`: **4.778 s** (best `4.436 s`) vs `7.041 s` v2 baseline (`7.482 s` `v1`).
- `r4`: **2.462 s** vs `3.378 s` v2 baseline (`2.922 s` `v1`).

### 6.2 Before / After Per-Stage Profile (Quiet Host, Median Run)

Because Stage 3 now uses asynchronous D2H (`ngmc_session_stage3_reconstruct_pinned_ex(..., async_d2h=1)`) and returns immediately after enqueueing kernels on `s->stream`, Movie $n$'s Stage 3 GPU kernels finish concurrently with Movie $n+1$'s `finish_async_load` / Stage 0 start (shifting apparent wall time from `s3` into `up`/`s0` while reducing total steady-state wall time). Comparing combined `up + s0 + s3` and individual `s1`/`s2` medians:

| Workload | Metric | v2 baseline | **v2 optimized** | Delta |
|---|---|---:|---:|---:|
| **`tut24`** (24 movies) | First movie wall | 728 ms | **594 ms** | -134 ms (-18%) |
| | Steady-state loop wall/movie | 305.0 ms | **243.9 ms** | -61.1 ms (-20%) |
| | `up + s0 + s3` (async-overlapped) | 125.7 ms (`9.5+25.2+91.0`) | **110.4 ms** (`84.1+22.4+3.9`) | -15.3 ms |
| | Stage 1 (`stage1_weights`) | 75.8 ms | **67.1 ms** | -8.7 ms |
| | Stage 2 (`stage2_solver`) | 95.8 ms | **59.3 ms** | **-36.5 ms (-38%)** |
| | Outside-loop (`startup + drain + teardown`) | 1,170 ms | **855 ms** | **-315 ms (-27%)** |
| **`r12`** (12 movies) | First movie wall | 920 ms | **622 ms** | **-298 ms (-32%)** |
| | Steady-state loop wall/movie | 472.6 ms | **298.0 ms** | **-174.6 ms (-37%)** |
| | `up + s0 + s3` (async-overlapped) | 172.0 ms (`2.5+26.3+143.2`) | **134.5 ms** (`59.6+68.4+6.5`) | **-37.5 ms** |
| | Stage 1 (`stage1_weights`) | 100.1 ms | **81.3 ms** | **-18.8 ms (-19%)** |
| | Stage 2 (`stage2_solver`) | 188.4 ms | **74.0 ms** | **-114.4 ms (-61%)** |
| | Outside-loop (`startup + drain + teardown`) | 975 ms | **905 ms** | -70 ms |

### 6.3 Optimizations Shipped

1. **Stage 2 GPU/CPU Solver (`stage2_solver.py`, `resident_session.cuh`, `nextgen_mc_cuda.cu`, `wrapper.py`):**
   - GPU-resident basis evaluation (`k_stage2_eval_u_wt`) and gradient projection (`k_stage2_proj_grad`), plus split line-search (`stage2_eval_obj_theta` / `stage2_finish_grad_theta`) that skips gradient computation on all rejected backtracking trials and skips LOO score computation except once per outer round.
   - Precomputed active-$k$ temporal Fisher blocks `_compute_K_blocks` (reused across outer rounds), cached prior blocks (`_PRIOR_CACHE`) with block-diagonal whitening via direct F-order LAPACK `dtrtrs`, fast broadcast Kronecker assembly (eliminating `np.kron` overhead), direct F-order LAPACK `dpotrf` + `dpotrs` Newton solve, F-order `dpotrf` + `dtrtri` MacKay EB, and `dpotrf` + `dpotri` Laplace covariance.
2. **Stage 1 (`stage1_weights.py`, `resident_session.cuh`, `nextgen_mc_cuda.cu`):**
   - Eliminated `k_copy_sub_mean_batch` + `d_fp_buf` (~800 MiB VRAM) by running fixed-pattern `cufftExecR2C` directly on `d_frames` (DC $k=0$ is zeroed by Wiener solve); 1D separable fp64 phase tables (`k_fp_build_phase_1d` + `k_fp_accum_batch_sep`); vectorized `float4` tile mean (`k_tile_mean_2d`) and tile extraction (`k_extract_windowed_tiles_fp_vec4`); exact-divisor `batch_cap` (`15` for 225 tiles, `16` for 144 tiles, saving 600 wasted `512×512` FFTs on `r12` and ~2–3 GiB VRAM); cached `_make_dose_amp` and `_finalize_fisher_weights` invariants.
3. **Stage 3 (`stage3_reconstruct.py`, `resident_session.cuh`, `nextgen_mc_cuda.cu`, `wrapper.py`):**
   - Pre-normalized `d_s3_H_norm` (`k_stage3_build_hnorm`), 1D separable phase tables (`k_stage3_build_phase_1d` + `k_stage3_combine_fourier_sep_pure`), vectorized 4-float/thread tile extraction (`k_stage3_extract_tiles_vec4`), exact-divisor `batch_cap` (`27` for 729 tiles, `32` for 576 tiles, cutting ~3.5 GiB VRAM), cached `d_s3_wsum` (skips 1/3 of overlap-add `atomicAdd`s after Movie 0), cached B-spline `Phi_s` for Stage 3 tile centers, 65×65 coverage grid, and intra-tile spread check.
   - Asynchronous Stage 3 D2H (`d2h_stream` + `d2h_thread` + dedicated `d2h_memcpy_pool` eliminating `FastMemcpyPool` mutex contention with H2D).
4. **Pipeline, Startup & Teardown (`cli.py`, `nextgen_mc_cuda.cu`):**
   - Overlapped CUDA device context initialization (`_preinit_cuda_device`) with `numpy`/`scipy`/`io`/`pipeline` imports (`-180 ms` startup).
   - Started Movie $n+1$ direct-fd MRC async H2D immediately before Stage 0 (guarded by `s3_compute_done_ev`) and moved `finish_async_load` hot-pixel cleaning/stats onto `h2d_stream`.
   - Parallelized per-movie MRC writes (`_DW.mrc`, `.mrc`, `_coverage.mrc`) across a 6-worker `writer_pool`, hid `ingest_pool.close()` during the final movie's compute, and overlapped `session.release_gpu()` with the final movie's parallel disk writes.

### 6.4 Numerical Parity vs Run-to-Run Floor & Unit Tests

Measured on all 24 tutorial movies (`tut24`) and all 6 realistic 4K×40 fixtures (`r6`) against unmodified `79e233a6` reference outputs:

| Suite | Comparison | `max \|Δu_f0\|` (gate `≤ 1e-3 px`) | `med \|Δu_f0\|` | DW `max relRMSE` (gate `≤ 1e-4`) | noDW `max relRMSE` (gate `≤ 1e-4`) | Defect mismatch | Result |
|---|---|---:|---:|---:|---:|---:|---|
| `tut24` (24 movies) | Run-to-run floor (`79e233a6` vs itself) | 0.000e+00 px | 0.000e+00 px | 1.991e-8 | 1.980e-8 | 0 | Floor |
| `tut24` (24 movies) | **Optimized vs `79e233a6`** | **2.039e-6 px** | 1.527e-7 px | **1.127e-7** | **1.155e-7** | **0** | **PASS** |
| `r6` (6 fixtures) | Run-to-run floor (`79e233a6` vs itself) | 0.000e+00 px | 0.000e+00 px | 1.960e-8 | 1.957e-8 | 0 | Floor |
| `r6` (6 fixtures) | **Optimized vs `79e233a6`** | **3.929e-7 px** | 1.261e-7 px | **1.002e-7** | **9.617e-8** | **0** | **PASS** |

- **Unit tests:** **42/42 PASS (0 skipped)** on `4GPUs` GPU 0 (`python3 -m unittest discover -s research/nextgen_mc/tests -v`, 13.4 s), including 3 new discriminating tests covering GPU-resident Stage 2 theta/split eval vs CPU fp64 oracle, Stage 1 separable fixed-pattern + vec4 tiles vs CPU, and Stage 3 vec4 + separable combine + async D2H + `release_gpu` vs synchronous reference.

### 6.5 Remaining Bottlenecks (What Blocks 2× Under Fixed Algorithms & Gates)

1. **Pure A100 cuFFT + HBM floor (`~160 ms/m` on `tut24`, `~202 ms/m` on `r12`):**
   - On `r12` (`4096²×40`), Stage 3 executes `729 × 40 = 29,160` fp32 `384×384` R2C FFTs (`60.5 ms` in cuFFT alone; 5.76× area overlap = 17.2 GB) plus `extract_vec4` + `combine` + `C2R` + `overlap` (`~40 ms`, total `~100 ms`), Stage 1 executes `4096²×40` fixed-pattern (`~16 ms`) + `225 × 40 = 9,000` `512×512` R2C FFTs + mean/extract/crop (`~60 ms`), and Stage 0 takes `~26 ms`. Pure GPU compute before Stage 2 is already `~202 ms/m`.
   - On `tut24` (`3710×3838×24`), `3710 = 2×5×7×53` and `3838 = 2×19×101` (and Stage 0 `ds=4` `926×958` has primes `463` and `479`), forcing cuFFT Bluestein paths in Stage 0 (`~25 ms`) and Stage 1 fixed-pattern (`~25 ms`), plus Stage 1 tiles (`~38 ms`) and Stage 3 (`~72 ms`) = `~160 ms/m` pure GPU compute before Stage 2 (`~59 ms/m`).
   - Microbenchmarks of `cufftXtSetCallback` (242 ms vs 110 ms separate) and custom radix-2 shared-memory fused FFTs (216 ms vs 142 ms) were slower than cuFFT's radix-8/16 SASS. FP16 cuFFT would breach the `1e-4` DW relRMSE gate.
2. **Stage 2 active-$k$ HBM bandwidth + single-thread LAPACK (`59–74 ms/m`):**
   - GPU likelihood/gradient evaluations (`~24–29 ms/m`) are HBM-bandwidth bound reading `d_F_act`; switching phase computation from `__sincosf` to separable 1D `sincosf` did not speed up the kernel and shifted 1 knife-edge movie (`20170629_00029`, `du = 3.37e-3 px`), so it was rejected. CPU linear algebra (`dpotrf`/`dtrtri`/`dpotrs`/Hessian/K-blocks under `OPENBLAS_NUM_THREADS=1`) accounts for `~28 ms/m`.
3. **Fixed per-process startup, cuFFT plan compilation, and 3-MRC drain (`~0.85–0.91 s` + `~0.35 s` Movie 0 plan creation):**
   - Amortized over 12 movies (`r12`), fixed overhead is `~100 ms/m`; over 24 movies (`tut24`), `~50 ms/m`. Reaching `2×` E2E (`0.2025 s/m` on `tut24`, `0.306 s/m` on `r12`) would require algorithmic changes outside the parity/defaults constraint: e.g. padding Bluestein FFT dimensions to smooth sizes, increasing Stage 3 tile stride / reducing overlap, persistent daemon mode to amortize Python/CUDA/cuFFT-plan startup, or FP16/mixed-precision Stage 3 FFTs.

### 6.6 Stage 0 GPU Adaptive Temporal Pooling on K3 (#328)

PR #326 added adaptive temporal pooling to Stage 0 (`research/nextgen_mc/stage0_global.py`) to recover low-SNR K3 capture when the initial pairwise graph fails its consistency check (`residual > 2 * ds`). In #326, pooled pairwise correlations fell back to NumPy on CPU (`~3.5 s/movie` in Stage 0, `4.02 s/movie` end-to-end on EMPIAR-10579 K3 movies).

#328 (`perf/v2-stage0-pool-gpu-20261220`, branched from #326 and independent of #327) moves temporal pooling onto the GPU inside `MovieGPUSession` via `k_temporal_pool_frames` and `ngmc_session_stage0_pairwise_pooled` (averaging resident `d_s0_ds` into a separate `d_s0_pool` buffer so full-frame fine LOO refinement is preserved, computing the exact passband whitening median across all pooled groups, and fixing a tail-block `__syncthreads()` bug in `k_s0_build_bp`). Non-pooled datasets (tutorial, DEV/TEST census) never trigger pooling and remain on the unchanged unpooled path.

#### Quiet-window 3-way timing (8 × EMPIAR-10579 K3 `2046×2880×76` MRCS)

Measured on `4GPUs` (`CUDA_VISIBLE_DEVICES=0`, `taskset -c 0-23`, `OPENBLAS_NUM_THREADS=1`, `flock /tmp/motioncorr-gpu0-correctness.lock`, GPUs 1–3 at `0%` throughout, 1-minute load `2.04–11.09` settling to `2.04–3.91` in rounds 4–5). Protocol: 1 warm-up + 5 paired rotating rounds across 8 distinct K3 movies spanning all three triggered group sizes (`3× group=4`, `2× group=8`, `3× group=16`).

| Arm | Median s/movie [min–max] (IQR) | Stage 0 med (ms/m) | Speedup vs `#326` | Ratio vs `v1` | Peak VRAM |
|---|---:|---:|---:|---:|---:|
| `#326` CPU pooled (`dataset2/candidate`) | 4.0201 [3.9888–4.1756] (0.1207) | 3,532.3 | 1.00× | 4.776× | 21,563 MiB |
| `v1` (`031ccc93`) | 0.8418 [0.8264–0.8970] (0.0453) | — | 4.78× | 1.000× | 4,363 MiB |
| **GPU pooled (`perf/v2-stage0-pool-gpu-20261220`)** | **0.6494** [0.6298–0.6700] (0.0253) | **58.8** | **6.19×** (**60.1×** Stage 0) | **0.771×** (**1.30×** faster, 5/5 wins) | 21,857 MiB |

#### Parity and tests

- **K3 run-to-run floor (`#326` run1 vs run2, n=8):** `max |Δu_f0| = 0.000e+00 px`, `DW relRMSE = 1.51e-8`, `noDW relRMSE = 1.50e-8`, `group_mismatch = 0`.
- **K3 GPU pooled vs frozen `#326` (`dataset2/arms/v2_capture_fix`, n=8):** `max |Δu_f0| = 2.29e-7 px` (gate `≤ 1e-3 px`), `DW relRMSE = 8.65e-8` (gate `≤ 1e-4`), `noDW relRMSE = 8.99e-8` (gate `≤ 1e-4`), `8/8` identical `stage0_temporal_group_size` (`4, 4, 4, 8, 8, 16, 16, 16`).
- **Tutorial no-trigger parity (`tut24` vs `#326`, n=24):** `0/24` pooling triggers, `max |Δu_f0| = 0.000e+00 px`, `DW relRMSE = 2.00e-8`, `noDW relRMSE = 1.99e-8`, identical defect stats.
- **Unit tests:** `45/45` passed (`0` skipped) on GPU 0, including the new `test_low_dose_many_frame_known_motion_gpu_matches_cpu` test using the `#319` low-dose real-drift fixture (verifying zero CPU fallback and GPU-vs-CPU parity).

## 7. 2× numeric: faster defaults with small validated numerical changes (2026-12-21)

**Result.** With new numerical defaults (`perf/v2-2x-numeric-20261221`, `4d6b2890`), v2 is **1.98–2.37× faster than v2 before the speed PRs** (`a5896eb7`) on multi-movie batches. That makes it **1.81–2.43× faster than `v1`** on batches and **2.59× on K3**. The known-motion census and the RELION refinement benchmark stay within the gates below. `--legacy_numerics` restores the previous defaults. With it, the DEV census reproduces `0.074008 Å` exactly.

### 7.1 Quiet-host paired timing

`4GPUs`, one A100 (`CUDA_VISIBLE_DEVICES=0`, `GPU-eddb42fe`), `OPENBLAS_NUM_THREADS=1`, inside `flock /tmp/motioncorr-bench.lock` with `QUIET_REQUEST` set, GPUs 1–3 at 0%. Each workload ran 1 warm-up plus 5 rounds, rotating the arm order. Medians are in s/movie. The arms are this branch (`new`), merged `v2` (`90c72fdb`), v2 before #327/#328 (`base`: engine code of `d1297a73`, identical to `a5896eb7`) and `v1` (`031ccc93`, `--j 16`). Raw data: `perf_2x_numeric_20261221/timing_quiet.json`.

| Workload | new | `90c72fdb` | base | `v1` | new vs base | new vs `v1` | Peak VRAM new |
|---|---:|---:|---:|---:|---:|---:|---:|
| `tut24` 3710×3838×24 TIFF+gain | 0.1994 | 0.3018 | 0.3947 | 0.3627 | **1.98×** | **1.82×** | 8.5 GiB (`v1` 3.3) |
| `r12` 4096²×40 MRCS | 0.2573 | 0.4056 | 0.6095 | 0.6242 | **2.37×** | **2.43×** | 12.2 GiB (`v1` 6.0) |
| `r4` 4096²×40 | 0.4149 | 0.5895 | 0.8474 | 0.7499 | **2.04×** | 1.81× | 12.2 GiB |
| `tut1` (1 movie) | 1.1101 | 1.3968 | 1.6495 | 1.0159 | 1.49× | 0.92× | 7.1 GiB |
| `r1` (1 movie) | 1.0238 | 1.4390 | 1.7679 | 1.2363 | 1.73× | 1.21× | 9.7 GiB |
| K3 8×2046×2880×76 (pooled Stage 0) | 0.3237 | 0.4608 | — | 0.8389 | 1.42× vs `90c72fdb` | **2.59×** | 11.5 GiB (`v1` 4.3) |

`tut24` reaches 1.98×, just under 2× (rounds ranged 0.194–0.203 s/movie for new and 0.389–0.417 for base). A single tutorial movie is still 8% slower than `v1` because of fixed start-up cost (`first_movie_wall` 0.44 s for new vs 0.58 s for `90c72fdb`).

### 7.2 What changed (all default, each with an opt-out flag)

| Stage | Old default | New default | Opt-out |
|---|---|---|---|
| 0 | `max_ds=4`, `band=6`, `fine_iters=8`, unpadded FFT | `max_ds=8`, `band=4`, `fine_iters=5`, 2,3,5-smooth padded FFT | `--stage0_exact` |
| 1 | full-res frames, tile stride 0.5, unpadded fixed-pattern FFT | 2× anti-aliased decimation, stride 0.75, smooth-padded fixed-pattern FFT | `--stage1_fullres`, `--stage1_stride_ratio 0.5`, `--stage1_no_smooth_pad` |
| 2 | `max_iters=80`, `tol_step=1e-4`, `tol_rel_obj=1e-7`, 3 EB rounds | 40, 1e-3, 1e-5, 2 EB rounds (median iterations 9 → 6 on DEV) | `--stage2_exact` |
| 3 | 50%-overlap Hann tiles, pad 32 | Tukey partition-of-unity tiles, pad 24, blend 32 | `--stage3_exact_hann` |
| all | | | `--legacy_numerics` |

Plus runtime changes that do not alter numbers, such as lazy imports and a parallel output path. Per-lever opt-out timing (3 rounds, `perf_2x_numeric_20261221/timing_quiet.json` → `ablation`): the Stage 3 Tukey tiling saves 12.5 / 35.3 ms per movie (tut24 / r12) and Stage 1 decimation saves 15.1 / 7.5 ms. Every other single lever is within ±6 ms, inside the noise of 3 rounds. `--legacy_numerics` costs +102 / +117 ms per movie. The single-lever opt-outs add up to much less than that, so the levers interact (for example, decimation and padding together change which cuFFT paths run). The remaining gap is not attributed lever by lever.

### 7.3 Acceptance gates

| Gate | Criterion | Result |
|---|---|---|
| Known-motion DEV census (24 movies, truth protocol `use_dose_env=False`) | overall ≤ +2%, every class ≤ +5% vs `0.074008 Å`, 0 failures | **PASS**: 0.07257 Å (−1.95%), worst class `inmodel_d05` +0.89%, 0/24 failures (`truth_dev.json`, re-run on the committed code) |
| RELION 5 refinement, 24 K2 tutorial movies, same seeds and seed→GPU mapping as `v2_candidate3` (101 and 202 on GPU 3, 303 on GPU 1) | paired ρ ≥ 0.99 vs `v2_candidate3` | **PASS**: paired ρ 0.9964 ± 0.0040 SD (3 seeds); LOMO 0.9990 ± 0.0088 SE; d0.143 3.144 Å for both arms. Against `v1`: LOMO 1.1285 ± 0.0285 (z +4.50), paired 1.1102 ± 0.0209 (`refine_vs_*.json`) |
| GPU unit/parity tests and `tools/mceval` tests | all pass, 0 skipped, real `.so` | **PASS**: 56/56 engine tests, 40/40 mceval tests |

The refinement used the RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`). The control rows in `refine_vs_*.md` read "missing" because the noise controls were not re-run; the calibration from `docs/v2/eval_refinement.md` applies. Neon's first refinement pass used a different seed→GPU mapping from the reference arm (paired ρ 0.9958). It was re-run with the matching mapping, and the table reports the re-run.

**TEST census (4th evaluation, scored once after the defaults were frozen):** 0.0998 Å vs 0.1031 Å for the previous v2 (`d1297a73`), −3.2% overall; every one of the 14 classes is equal or better (`frames5` +0.1%, others −0.0% to −6.6%), 0/36 failures, high-band transfer 0.9947 vs 0.9952 (`truth_test.json`).

### 7.4 Not covered

- K3 science was not re-gated. The Stage 0 defaults changed, and #326's K3 fix sits in Stage 0. The K3 timing run above produced different pooling group sizes on 2 of 8 movies than `90c72fdb` did. Run a K3 refinement check (as in `eval_dataset2.md`) before relying on K3 results with these defaults.
- Single-movie latency is still above `v1` on the tutorial (0.92×).
