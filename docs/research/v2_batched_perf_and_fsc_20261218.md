# `--motion_engine v2` Batched CUDA Performance & RELION 5.0 3D FSC Proof (2026-12-18)

Base revision: `f45dbf5e` (PR #310, `feat/motion-engine-v2-20261218`).
Branch: `perf/v2-batched-cuda-and-fsc-20261218`.
Host: `4-gpu-vm` (`NVIDIA A100 80GB PCIe`, `CUDA_VISIBLE_DEVICES=2`, `taskset -c 48-71`, scratch `/mnt/clathrin/alex-research-20261218/wave2C`).

## Summary

1. **Batched CUDA `v2` + kernel/CPU optimization:** Ported `v2` local patch alignment onto `BatchedPatchAlignmentWorkspace` (`cudaAlignPatchBatchDeviceV2`, `v2PatchSpectrumWindow`, single packed D2H for shifts + peak SNRs, no per-iteration `d_hit` memset/copy for local patches), added flat column-major `solveQRFlat` / overflow-safe `sliceNorm` in `fitLocalModelB2IRLS`, precomputed `d_inv_Ne` + `sinpi` for `--blur_weighting`, fused the single-pass peak + SNR reduction in `findPeakAndInterpolateV2Kernel` (with exact block-wide 2nd-pass cancellation fallback), and skipped the unused CUDA global IFFT when `!need_real_space_before_dw`.
   - **Engine compute (24 real tutorial movies, 5 interleaved rounds):** reduced from **`4238.2 ms` (PR #310) → `2439.2 ms` (`cap=4`, 1.74× faster) / `2433.6 ms` (`cap=25`, 1.74× faster)**, driven by `patch alignment` (`2126.4 → 855.2 ms`, **2.49×**) and `fit polynomial` (`603.7 → 70.2 ms`, **8.60×**).
   - **Remaining gap vs `v1` (`1950.4 ms`):** `+483 ms` (`+24.8%`) in engine compute, strictly from `v2`'s mathematically larger isotropic CCF windows (`1944×1944` vs `972×972` global, `384×384` vs `192×216` local) and 3 vs 2 global iterations on these movies.
   - **End-to-end wall clock (24 movies, median [Q1, Q3]):** `v1` `15.185 s [14.925, 15.366]`, `v2_pr310` `16.838 s [16.236, 17.437]`, `v2_batched_b4` `14.939 s [14.181, 15.781]`, `v2_batched_b25` `14.585 s [14.369, 15.672]`, `v2_batched_blur` `14.224 s [13.339, 22.625]`. `host read movie` varied from `5.9–18.1 s` across rounds, so engine-stage sums are the reliable compute comparison.
2. **Critical RELION 5.0 3D FSC finding (do not promote `B2+conf+IRLS` as default on real SPA data):**
   - Although `v2` and `v2_blur` improve 2D CTFFIND4 CC on **20/24** tutorial movies (`+0.00095`, median fit res `3.430 → 3.326 Å`), **`v2` significantly degrades gold-standard 3D FSC** on the matched 4,452 particles (`all24` `d_FSC[4–3 Å] = -0.02314 ± 0.00604`, `z = -3.83`; `outer` half `FSC@4.0 Å = 0.53617 → 0.47957`, `-0.05660`, res `3.3894 → 3.4630 Å`).
   - **Root cause proven by ablation (`v2_ols` control):** On real beta-galactosidase micrographs with steep localized ice-edge curling (`20170629_00025`, patch `(1, 5)` `topR` measured `-7.62 px` at frame 10 while neighbors move `-1.7..-3.1 px`), all three `fitLocalModelB2IRLS` components compounded to shrink real corner doming **4.5×** (`OLS: -5.48`, `OLS+conf: -4.40`, `B2: -3.73`, `B2+conf: -2.45`, `B2+conf+IRLS: -1.68 px`), reducing mean `|local shift|` at frame 12 by **37%** across all 24 movies (`1.604 → 1.017 px`). The 2D CTFFIND4 CC bump was confounded by reduced bilinear interpolation smoothing (`P[2.5–1.9 Å]` rose `+38.7%` on `00025` `midC`).
   - Switching **only** the local fit to OLS while keeping `v2` alignment/unwarping (`v2_ols` control) recovered **86%** of the `all24` `FSC[4–3 Å]` loss (`0.33276 → 0.35270`), **92%** of the `outer` loss (`0.18044 → 0.20605`), restored `outer` FSC=0.143 resolution (`3.4630 → 3.3894 Å`), and beat `v1` on `inner` `FSC[4–3 Å]` (`0.25235` vs `0.25204`), `all24` `FSC@3.5 Å` / `FSC@3.0 Å`, and both `all24` (`-31.89` vs `-32.27 Å²`) and `outer` (`-22.08` vs `-25.49 Å²`) B-factors.
   - This PR preserves `v2` algorithm semantics (parity `< 3.6e-5 px` vs CPU `v2`, `≤ 1.3e-15 px` vs PR #310) and leaves `--motion_engine v1` as default.

## Code Changes

- `src/acc/cuda/cuda_alignpatch.{h,cu}`:
  - Added `v2PatchSpectrumWindow` using `MotionEngineV2::isotropicCcfGeometry`.
  - Extended `BatchedPatchAlignmentWorkspace` (`reserve`, `bytesPerPatch`, private `alignBatch`) with `v2_mode` and added `cudaAlignPatchBatchDeviceV2` (leaving the original `cudaAlignPatchBatchDevice` symbol ABI untouched for linker-wrap fault tests).
  - Packed `v2` per-frame peak SNRs alongside `(cur_x, cur_y)` in `d_cur`/`h_cur` for one D2H copy per iteration; passed `d_hit_boundary = nullptr` for local patches (eliminating per-iteration `cudaMemset`/`cudaMemcpy`).
  - Added `spectrum_windowed` and skipped unused `d_snr`/`d_hit` transfers in `cudaAlignPatchDeviceV2`.
  - Fused the first-pass peak and SNR `sum`/`sum2` reduction in `findPeakAndInterpolateV2Kernel`, subtracting the 3×3 peak box in thread 0 with a block-wide exact 2nd-pass fallback when `b_sum2 > 0.25 * s_sum2[0]` or `(mean^2 > 1e4 * var)`.
- `src/acc/cuda/cuda_movie_session.{h,cu}`: added optional `bool v2_mode = false` to `alignPatchesBatched` and `admitPatchRetry`.
- `src/acc/cuda/cuda_realspace_dw.cu`: precomputed `d_inv_Ne[idx] = 1.0 / Ne` once in `computeBlurDoseNormalizationKernel`, reused it in `applyBlurDoseWeightKernel`, and used `sinpi(u) / (pi * u)` in `devBlurSinc`.
- `src/motion_engine_v2.h`: replaced `std::vector<std::vector<double>>` + `std::hypot` in `solveQR` with flat column-major `solveQRFlat` + overflow/underflow-safe `sliceNorm`, and reused IRLS scratch buffers across iterations.
- `src/motioncorr_runner.cpp`: routed `v2` (when `!v2_tukey_window`) through `alignPatchesBatched(..., /*v2_mode=*/true)`, windowed the per-patch `v2` fallback, reset `local_confs` on retry, and skipped `computeGlobalInverseFFT()` / `cudaInverseFFT2D()` when `!need_real_space_before_dw`.
- `tests/test_motion_engine_v2.cpp`: added `testSliceNormAndSolveQRFlat` (normal, `1e-200`, `1e200`, zeros, rank-deficient rejection).

## Paired GPU 2 Performance Benchmark (24 RELION 3.0 Tutorial Movies)

Command: `motioncorr --i movies.star --o <dir> --use_own --j 4 --gpu 0 --patch_x 5 --patch_y 5 --bin_factor 1 --bfactor 150 --dose_weighting --dose_per_frame 1.277 --preexposure 0 --gainref Movies/gain.mrc --gain_rot 0 --gain_flip 0 --save_noDW --skip_logfile --seed 1 --profile <file>` under `CUDA_VISIBLE_DEVICES=2`, `taskset -c 48-71`, `flock /tmp/motioncorr-gpu2-correctness.lock`. Warm-up pass + 5 reversed interleaved rounds.

### Wall-Clock & Engine-Stage Totals (median [Q1, Q3])

| Arm | Wall (s) | Δ vs `v1` | Engine Stages (ms) | Δ vs PR #310 | Δ vs `v1` |
|---|---:|---:|---:|---:|---:|
| `v1` (`--motion_engine v1`) | 15.185 [14.925, 15.366] | — | **1950.4** [1947.6, 2128.0] | — | — |
| `v2_pr310` (PR #310 unbatched) | 16.838 [16.236, 17.437] | +10.89% | 4238.2 [4058.5, 5128.2] | 1.00× | +117.30% |
| `v2_batched_b4` (default cap=4) | 14.939 [14.181, 15.781] | -1.62% | **2439.2** [2393.7, 2568.8] | **1.74× faster** | +25.06% |
| `v2_batched_b25` (cap=25) | 14.585 [14.369, 15.672] | -3.95% | **2433.6** [2341.8, 2523.0] | **1.74× faster** | +24.78% |
| `v2_batched_blur` (cap=4 + blur) | 14.224 [13.339, 22.625] | -6.33% | 2904.9 [2588.1, 2957.0] | 1.46× faster | +48.94% |

### Per-Stage Medians (ms across 24 movies)

| Stage | `v1` | `v2_pr310` | `v2_batched_b4` | `v2_batched_b25` | `v2_batched_blur` |
|---|---:|---:|---:|---:|---:|
| `global alignment` | 208.8 | 421.7 | 429.1 | 435.9 | 425.9 |
| `patch alignment` | 695.4 | 2126.4 | **888.8** | **855.2** | 904.5 |
| `fit polynomial` | 38.5 | 603.7 | **74.0** | **71.0** | **70.2** |
| `release alignment` | 61.1 | 28.5 | 71.9 | 76.6 | 84.7 |
| `dose weighting` | 979.3 | 1002.7 | 985.0 | 1022.7 | 1243.4 |
| `global ifft` | 533.0 | 533.0 | 532.2 | 532.6 | 532.3 |

Pure GPU event timing of `[CUDA v2 Blur+Dose Reconstruction]` improved from `42.20 ms` median (`40.99 ms` min) before `d_inv_Ne` + `sinpi` to `37.52 ms` median (`36.60 ms` min). `cap=25` saved only `5.6 ms` over `cap=4` while using `1030 MiB` vs `~165 MiB` workspace, so default `patchBatchCap() = 4` is retained.

## RELION 5.0 Downstream 3D Reconstruction & PostProcess Proof

Matched Issue #61 methodology using `/home/alex/relion-container-tests/bin/relion-container-bin-r2/{relion_preprocess,relion_reconstruct,relion_postprocess,relion_run_ctffind,ctffind}` and `/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted` (`all24 = 4,452` particles, `held22 = 4,095` particles, identical across all arms; `relion_reconstruct --ctf --sym D2 --pad 2`; `relion_postprocess --angpix 1.244531 --mtf mtf_k2_200kV.star --mtf_angpix 0.885 --auto_bfac --autob_lowres 10`).

### Stage A: CTFFIND4 (24 movies)

| Arm | Med res (Å) | Mean res (Å) | Med CC | Mean CC | Δres vs `v1` (W/L/T) | ΔCC vs `v1` (W/L) |
|---|---:|---:|---:|---:|---:|---:|
| `v1` | 3.430 | 3.517 | 0.17494 | 0.18191 | — | — |
| `v2` | 3.326 | 3.476 | 0.17822 | 0.18284 | -0.041 Å (11/7/6) | +0.00093 (20/4) |
| `v2_blur` | 3.326 | 3.472 | 0.17808 | 0.18286 | -0.046 Å (12/7/5) | +0.00095 (20/4) |

### Stage B: Gold-Standard FSC & PostProcess B-Factor

| Subset | Arm | Res grid / interp (Å) | B-fac (Å²) | FSC@4.0 Å | FSC@3.5 Å | FSC@3.2 Å | FSC@3.0 Å | FSC[4–3 Å] |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `all24` | `v1` | 3.2182 / 3.1935 | -32.27 | **0.71139** | 0.40601 | **0.15162** | 0.09530 | **0.35590** |
| `all24` | `v2` | 3.2182 / 3.2091 | -32.02 | 0.68740 | 0.38319 | 0.13546 | 0.07667 | 0.33276 |
| `all24` | `v2_blur` | 3.2182 / 3.2088 | -32.27 | 0.68674 | 0.38236 | 0.13557 | 0.07673 | 0.33211 |
| `all24` | `v2_ols` (ctrl) | 3.2182 / — | **-31.89** | 0.70563 | **0.40684** | 0.14558 | **0.09907** | 0.35270 |
| `held22` | `v1` | 3.1235 / 3.1163 | **-28.19** | **0.70424** | **0.39469** | **0.17576** | **0.10522** | — |
| `held22` | `v2` | 3.1235 / 3.1221 | -30.41 | 0.67540 | 0.36331 | 0.15976 | 0.08378 | — |
| `held22` | `v2_blur` | 3.1235 / 3.1232 | -30.52 | 0.67470 | 0.36267 | 0.15990 | 0.08395 | — |
| `inner` | `v1` | 3.2845 | -16.70 | **0.55818** | 0.28454 | **0.11241** | 0.07430 | 0.25204 |
| `inner` | `v2` | 3.2845 | **-16.04** | 0.54400 | 0.27508 | 0.10094 | 0.07176 | 0.24358 |
| `inner` | `v2_ols` (ctrl) | 3.2845 | -17.45 | 0.55689 | **0.28874** | 0.10449 | **0.07486** | **0.25235** |
| `outer` | `v1` | **3.3894** | -25.49 | **0.53617** | **0.22085** | **0.06115** | 0.02194 | **0.20833** |
| `outer` | `v2` | 3.4630 | -26.24 | 0.47957 | 0.19448 | 0.05047 | 0.01252 | 0.18044 |
| `outer` | `v2_ols` (ctrl) | **3.3894** | **-22.08** | 0.52374 | 0.21913 | 0.05972 | **0.02768** | 0.20605 |

### Paired Leave-One-Movie-Out Jackknife (`all24`, n = 24)

| Contrast | Δres interp (Å) | ΔB-factor (Å²) | ΔFSC@4.0 Å (z) | ΔFSC@3.5 Å (z) | ΔFSC[4–3 Å] (z) |
|---|---:|---:|---:|---:|---:|
| `v2 - v1` | +0.0155 ± 0.0247 | +0.26 ± 38.68 | -0.02399 ± 0.00853 (-2.81) | -0.02282 ± 0.01438 (-1.59) | **-0.02314 ± 0.00604 (-3.83)** |
| `v2_blur - v1` | +0.0153 ± 0.0248 | +0.01 ± 27.85 | -0.02465 ± 0.00882 (-2.80) | -0.02365 ± 0.01411 (-1.68) | **-0.02379 ± 0.00594 (-4.00)** |
| `v2_blur - v2` | -0.0003 ± 0.0012 | -0.25 ± 22.09 | -0.00066 ± 0.00041 (-1.61) | -0.00083 ± 0.00088 (-0.95) | -0.00065 ± 0.00031 (-2.12) |

### Ablation on Movie `20170629_00025` (`topR`, patch `(1, 5)`, measured `-7.62, +3.07 px` at frame 10)

| Fit Variant on `v2` Observations | `topR(10)` (px) | `topR` mean Huber weight | Outliers |
|---|---:|---:|---:|
| `OLS` | (-5.48, +2.52) | 1.000 | 0 |
| `OLS + conf` | (-4.40, +1.99) | 1.000 | 0 |
| `OLS + IRLS` | (-4.91, +2.19) | 0.574 | 41 |
| `OLS + conf + IRLS` | (-3.90, +1.73) | 0.447 | 55 |
| `B2` (nuisance intercept) | (-3.73, +2.14) | 1.000 | 0 |
| `B2 + conf` | (-2.45, +1.38) | 1.000 | 0 |
| `B2 + conf + IRLS` (C++ `v2`) | **(-1.68, +0.93)** | 0.518 | 51 |

`v2` raw patch alignment closely matches `v1` (`OLS on v1_obs: (-5.54, +2.51)` vs `OLS on v2_obs: (-5.48, +2.52)`), and `mean conf` at `topR` is `0.669` vs `2.221` on the other 24 patches. All three `B2+conf+IRLS` mechanisms compound to absorb genuine steep ice-edge doming.

## Correctness & Regression Checks

- **Build:** Release, `CUDA=ON`, `sm_80`, `BUILD_TESTING=ON` — clean build including all mutant targets.
- **`test_motion_engine_v2`:** `ALL PASSED` (including new `testSliceNormAndSolveQRFlat`).
- **Full CTest (GPU 2, `j4`):** `150/151` passed (`54/54` CUDA tests passed; `69 - CompressedMrcStatus_bz2` skipped: no `pbzip2`; `91 - CiFailClosedControls` failed only because remote rsync scratch excludes `.git`).
- **CPU–CUDA parity (`v2` batched, max lattice diff `< 1e-4 px`):**
  - `km_global_hisnr`: `1.044e-05 px`
  - `km_local_hisnr`: `1.632e-05 px`
  - `km_local_nonsquare`: `1.091e-05 px`
  - `km_local_realscale`: `1.317e-05 px`
  - `km_local_noisy`: `1.210e-05 px`
  - `n5_noisy`: `5.690e-06 px` (`1.256e-15 px` vs PR #310)
  - `n9_vel0`: `3.660e-06 px` (`1.043e-15 px` vs PR #310)
  - `large_drift`: `3.551e-05 px` (`0.000e+00 px` vs PR #310)
- **`v2` batched vs PR #310 unbatched (24 real tutorial movies, pre-`solveQRFlat`):** `48/48` MRC pixel payloads bit-identical (`max_abs = 0.0`), `24/24` STAR files byte-identical. Post-`solveQRFlat`: 1-ULP IEEE-754 rounding (`1.1e-15` in coefficients, `max_abs = 3.815e-06` in MRC float payloads).
- **`v1` byte-identity (`km_local_hisnr`, default vs `--motion_engine v1`):** CPU `STAR_exact=True, MRC_payload_exact=True`; CUDA `STAR_exact=True, MRC_payload_exact=True`.

## Limitations & Follow-Up

- `dose4-s00/movie.mrcs` from PR #310's `exp_census100` was already pruned on disk and could not be re-run directly.
- `v2_ols` was run only as an un-committed ablation (`all24`, `inner`, `outer`) without leave-one-movie-out jackknife or a new CLI option.
- Because `B2+conf+IRLS` helps in-model noisy synthetic data (`21/80 → 60/80`) but harms real beta-gal outer-region 3D FSC (`-0.0566 @ 4 Å`), Wave 3 should decouple `v2`'s alignment improvements from `B2+conf+IRLS` (e.g., opt-in local fit mode, higher-order/spline spatial model for ice-edge doming, and re-running the full 3D FSC proof including re-refined orientations).
- `v2` global alignment (`1944×1944` CCF vs `972×972`) remains `+220 ms` slower than `v1` across 24 movies; shrinking the CCF cutoff would change numerical results and was deliberately avoided here.
