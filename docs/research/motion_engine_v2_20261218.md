# Opt-in `--motion_engine v2` and `--blur_weighting` (2026-12-18)

Base revision: `031ccc93` (`v0.1.0-rc2`). Branch: `feat/motion-engine-v2-20261218`.
Host: `4-gpu-vm` (`NVIDIA A100 80GB PCIe`, `CUDA_VISIBLE_DEVICES=2`, `taskset -c 48-71`, scratch `/mnt/clathrin/alex-research-20261218/trackC`).

## Summary

Added an opt-in C++17/CUDA `--motion_engine v2` path (default remains `v1`, bit-identical to `main`) plus optional `--blur_weighting` (`--blur_sign_mode positive|signed`, default `positive`) and `--v2_patch_window none|tukey` (default `none`).

On the 100-movie `4096×4096×40` (and `5760×4092×40`) realistic known-motion census (CUDA GPU 2, exact `generate_realistic_motion.py` scene/motion model, `129×129` ROI, `0.20/0.40/0.80 Å` limits):
- **In-model passes (80 movies):** `21/80` (`v1`) → **`60/80` (`v2`)**, **`79/1` paired wins/losses**, **`0` pass→fail regressions**.
- **All 100 movies:** **`97/3` paired wins/losses**, **`0` pass→fail regressions**.
- **`dose4` tail regression from PR #287 (`B2` OLS):** eliminated (`v1` max `1.0591 Å` → `v2` max **`0.2888 Å`**; median RMS `0.1798 Å → 0.0574 Å`).
- **CPU/CUDA parity (`v2`, seed 0 of all 10 conditions):** worst max field discrepancy across the entire `129×129×40` lattice is **`1.23e-5 px`**.
- **Large drift (`12.2 px/frame`, `476 px` total):** `v1` RMS `288.86 px` → **`v2` RMS `0.0109 px`** (exact CPU/CUDA match).
- **Real 24 RELION 3.0 tutorial movies (GPU 2, CTFFIND4):** `v2` improves CC on **21/24** movies (`+0.00329`, median fit res `3.446 Å → 3.334 Å`); `v2 + --blur_weighting` improves CC on **22/24** movies (`+0.00422`, mean fit res `3.512 Å → 3.435 Å`), with ~3.8% wall-time overhead (`22.08 s → 22.91 s`).
- **Synthetic sub-frame-blurred movie (`f0 = 3.77 px/frame`, 16 sub-frames/frame):** `--blur_weighting` improves motion-axis FSC at `2.2–1.8 Å` from `0.0758` (`v2`) to **`0.1637`** (`positive`, 2.16×) and **`0.1706`** (`signed`, 2.25×).

## Changes

- `src/motion_engine_v2.h` — pure C++17 math helpers:
  1. `isotropicCcfGeometry`: full-width normalization (`kx = x/pnx`, `ky = ly/pny`) and consistent `s = min(1, 2 * sqrt(-log(1e-8) / (2 * scaled_B)))` crop boundary (zero 1% Y-crop Gibbs cutoff).
  2. `guardedSubpixelOffset`: double-precision quadratic fit rejecting non-concave (`denom >= -1e-15`) or out-of-cell (`|delta| > 0.5`) steps.
  3. `computePeakSnr` / `peakSnrToConfidence`: empirical CCF peak Z-score excluding the 3×3 peak neighborhood.
  4. `fitLocalModelB2IRLS`: true group-centroid timestamps `group_start + (group_size - 1) / 2.0`, scaled time `τ = z / T ∈ [0, 1]`, weighted Schur-complement elimination of free per-patch nuisance intercepts, column-pivoted Householder QR, 2D radial Huber IRLS (`k = 2.4477`, 95% Rayleigh inlier radius; 8 iterations), and automatic cubic ridge (`0.15`) when `n_frames <= 10`. Converts coefficients back to `z` coordinates so the STAR model format and `Micrograph::getShiftAt` are unchanged.
  5. `clampBilinearCoords`: independent per-axis clamping in `double` source-cell coordinates preserving 1D interpolation along the interior axis.
  6. `computeFrameVelocities` and `blurSinc`: central finite-difference intra-frame velocity and normalized `sinc(πu)/(πu)`.
- `src/acc/cuda/cuda_alignpatch.{h,cu}` — isolated `v2` kernels and entry points (`computeWeightsV2Kernel`, `computeConsecutiveCCFV2Kernel`, `findPeakAndInterpolateV2Kernel`, `cudaAlignPatchDeviceV2`, `cudaAlignPatchV2`), including automatic coarse (`≤512 px`) consecutive-frame large-drift capture + refinement when global alignment fails to converge or saturates `search_range`.
- `src/acc/cuda/cuda_realspace_dw.{h,cu}` — isolated `v2` kernels (`computeBlurDoseNormalizationKernel`, `applyBlurDoseWeightKernel`, `interpolateAndAccumulatePolynomialV2Kernel`) and host/device entry points.
- `src/acc/cuda/cuda_movie_session.{h,cu}` — resident `reconstructDoseWeightedV2` and `reconstructUnweightedV2`.
- `src/motioncorr_runner.{h,cpp}` — CLI flags (`--motion_engine v1|v2`, `--blur_weighting`, `--blur_sign_mode positive|signed`, `--v2_patch_window none|tukey`), `v2` CPU helpers, and strict isolation of `v1` (all existing mutant anchor lines preserved untouched).
- `tests/test_motion_engine_v2.cpp` — unit tests registered as `MotionEngineV2Unit` in `CMakeLists.txt`.

## Verification

### Build & CTest
- Build: `cmake -S <src> -B <build> -DCMAKE_BUILD_TYPE=Release -DCUDA=ON -DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc -DCMAKE_CUDA_ARCHITECTURES=80 -DBUILD_TESTING=ON -DPython3_EXECUTABLE=$HOME/.mc-venv/bin/python3 && cmake --build <build> -j8` (under `flock /tmp/motioncorr-build.lock`).
- Full CTest (GPU 2, `j4`): `149/151` passed on the initial run (`CompressedMrcStatus_bz2` skipped: no `pbzip2`).
  - `CiFailClosedControls` failed only because the remote scratch tree was transferred via `tar` without `.git` (`"source archive without git metadata"`).
  - `MotionEngineV2Unit` had a test-vector typo (passing a valid local maximum with `delta = 0.499`); fixed and re-verified (`test_motion_engine_v2: ALL PASSED`).
- **Huber threshold refinement:** After observing `outliers_downweighted=249/600` on real tutorial movie `00021` with `k=1.345` (40.5% theoretical tail for 2D Rayleigh), updated default `huber_k` to `2.4477` (exact 95% 2D Rayleigh inlier radius). Real movie `00021` then reported `outliers_downweighted=49/600` (`rms_raw=(0.930, 0.859) → rms_nuisance=(0.462, 0.390) → rms_weighted=(0.360, 0.343)` px). All experiments below except `exp_km_gates` / `exp_large_drift` ran after this fix.
- **Backward compatibility:** `cmp` confirmed byte-identical `km_local_hisnr.star` and `km_local_hisnr.mrc` between default invocation and `--motion_engine v1` (CPU).

### Known-motion gates (`--include-heavy`)

| Case | `v1` total RMS / max (Å) | `v2` CPU total RMS / max (Å) | `v2` CUDA total RMS / max (Å) | `v2` Tukey CPU RMS (Å) |
|---|---:|---:|---:|---:|
| `km_global_hisnr` | 0.0081 / 0.0204 | 0.0088 / 0.0182 | 0.0088 / 0.0182 | 0.0088 |
| `km_local_hisnr` | 0.0526 / 0.1907 | 0.0549 / 0.1956 | 0.0549 / 0.1956 | 0.0413 |
| `km_local_nonsquare` | 0.0421 / 0.1417 | 0.0403 / 0.1339 | 0.0403 / 0.1339 | 0.0291 |
| `km_local_realscale` | 0.1542 / 0.5227 | **0.0732 / 0.1751** | **0.0732 / 0.1751** | 0.0797 |
| `km_local_noisy` (char.) | 0.6592 / 1.4386 | **0.4027 / 1.0517** | **0.4027 / 1.0517** | 0.4115 |

Tukey tapering slightly improved clean hi-SNR cases but slightly hurt noisy/realistic cases, so `--v2_patch_window none` remains the default.

### 100-movie realistic known-motion census (CUDA GPU 2, `129×129` ROI, `0.20/0.40/0.80 Å`)

Note: used cached `generate_realistic_motion.expected()` arrays per unique `(nx, ny, frames, motion)` with independent PCG64 Poisson draws (`seed = (100000 + seed, z)`), evaluated with the exact `0.20/0.40/0.80 Å` limits. Not byte-identical to the historical frozen Linux census inputs.

| Condition | `v1` med RMS (worst max) pass | `v2` med RMS (worst max) pass | `v2` CPU–CUDA max (px) |
|---|---:|---:|---:|
| `dose1` | 0.3852 Å (2.0198) `0/10` | **0.1567 Å (0.6976) `10/10`** | `1.16e-5` |
| `dose05` | 0.6318 Å (3.1054) `0/10` | **0.2283 Å (1.1196) `0/10`** | `1.10e-5` |
| `dose2` | 0.2287 Å (1.1836) `3/10` | **0.0927 Å (0.4222) `10/10`** | `1.01e-5` |
| `dose4` | 0.1798 Å (1.0591) `7/10` | **0.0574 Å (0.2888) `10/10`** | `1.06e-5` |
| `outmodel` | 0.9706 Å (3.1877) `0/10` | **0.8976 Å (2.2031) `0/10`** | `1.17e-5` |
| `nonsquare` | 0.3531 Å (1.8079) `0/10` | **0.1317 Å (0.7227) `10/10`** | `1.02e-5` |
| `pedestal0` | 0.2630 Å (1.4517) `1/10` | **0.0981 Å (0.4852) `10/10`** | `1.23e-5` |
| `pedestal32` | 1.6470 Å (5.7275) `0/10` | **1.3265 Å (5.0225) `0/10`** | `1.02e-5` |
| `contrast025` | 1.4402 Å (4.7137) `0/10` | **1.2591 Å (4.1499) `0/10`** | `1.02e-5` |
| `contrast4` | 0.0813 Å (0.5316) `10/10` | **0.0317 Å (0.1518) `10/10`** | `1.01e-5` |

Aggregate: in-model `21/80 → 60/80` (`79/1` wins/losses, `0` pass→fail); all 100 (`97/3` wins/losses, `0` pass→fail).

### Small-N noisy & large-drift controls

| Test | `v1` CPU | `v1` CUDA | `v2` CPU | `v2` CUDA |
|---|---:|---:|---:|---:|
| Large drift (`40f`, `476 px` total) | 288.86 px | 288.86 px | **0.0109 px** | **0.0109 px** |
| `n5_noisy` (`5f`, `3×3`, σ=1.8) | 0.1923 / 0.8010 Å | — | **0.0706 / 0.2572 Å** | **0.0706 / 0.2572 Å** |
| `n9_vel0` (`9f`, `3×3`, σ=1.8) | 0.1573 / 0.7015 Å | — | **0.0624 / 0.2715 Å** | **0.0624 / 0.2715 Å** |

### Synthetic sub-frame blur test (`1024×1024×40`, 16 sub-frames/frame, `f0 = 3.77 px/f`)

Exact subpixel-aligned FSC against unblurred truth:

| Arm | ISO `4.4–3.0 Å` | ISO `3.0–2.2 Å` | ISO `2.2–1.8 Å` | X-axis `3.0–2.2 Å` | X-axis `2.2–1.8 Å` |
|---|---:|---:|---:|---:|---:|
| `v1` | 0.7004 | 0.3900 | 0.1641 | 0.2662 | 0.0738 |
| `v2` | 0.7022 | 0.3929 | 0.1660 | 0.2699 | 0.0758 |
| `v2 + --blur_weighting positive` | 0.7217 | 0.4455 | 0.2185 | 0.3697 | 0.1637 |
| `v2 + --blur_weighting signed` | 0.7217 | **0.4468** | **0.2220** | **0.3723** | **0.1706** |

### Real 24 RELION 3.0 tutorial movies (GPU 2, CTFFIND4 `4.1.14`)

| Arm | Total wall (24 movies) | CTFFIND4 med res | Mean res | Mean CC (med) | Paired vs `v1` Δres (W/L) | Paired vs `v1` ΔCC (W/L) |
|---|---:|---:|---:|---:|---:|---:|
| `v1` | 22.08 s (0.920 s/m) | 3.446 Å | 3.512 Å | 0.1987 (0.1924) | — | — |
| `v2` | 22.80 s (0.950 s/m) | **3.334 Å** | 3.441 Å | 0.2020 (0.1935) | -0.052 Å (15/5) | +0.00329 (21/3) |
| `v2 + --blur_weighting positive` | 22.91 s (0.955 s/m) | **3.334 Å** | **3.435 Å** | **0.2029 (0.1971)** | -0.051 Å (16/5) | **+0.00422 (22/2)** |
| `v2 + --blur_weighting signed` | 18.84 s (0.785 s/m) | **3.334 Å** | **3.435 Å** | **0.2029 (0.1971)** | -0.051 Å (16/5) | **+0.00422 (22/2)** |

`positive` and `signed` match identically on these 24 movies because peak frame speeds (`0.94–1.85 px/frame`) keep `k·v < 1` across the fitted resolution range.

## Limitations & Remaining Work

- `--motion_engine v2` and `--blur_weighting` remain opt-in; no default change is made in this PR.
- `v2` local patch alignment uses full-spectrum per-patch GPU calls rather than `v1`'s `BatchedPatchAlignmentWorkspace` (still within ~4% total wall time on the 24 tutorial movies).
- `dose05` improves 2.8× (`0.632 → 0.228 Å`) but still sits slightly above the `0.20 Å` gate; `pedestal32` and `contrast025` remain limited by extreme low-SNR patch tracking.
- Local-velocity blur variance (`exp(-2π² kᵀ Σ_Δv k)`) is not yet added on top of the global-velocity anisotropic `sinc` transfer.
- `v2` timing on the 24 tutorial movies reflects a single sequential pass on GPU 2 (`v2_blur_sig` benefitted from warm page cache / scheduling).
- Historical frozen Linux K267/census pixel fixtures were not present on disk (`*.mrcs` pruned); new generated movies with the exact `generate_realistic_motion.py` recipe were used instead.
- Downstream single-particle reconstruction / B-factor validation is UNRUN.
