# Empirical residual gain refinement and detector fixed-pattern analysis (2026-12-19)

## Result

- **Structure of the K2 fixed pattern (`explore.json`, 24 tutorial movies):** the 2.37 % RMS static multiplicative residual (`corr_odd_even = 0.1489`, linear in dose with slope `0.1718`, intercept `0.0403`) decomposes into three components:
  1. **Unmasked dead/outlier pixels:** 2,442 pixels (0.017 % of the detector; densest 128-bin histogram tile holds 714 px in `y=[397,529], x=[3445,3577]`, and 1,381 px fall inside `y=[380,500], x=[3520,3630]`) record exact zero counts in every movie, plus ~1,780 persistent extreme outliers (`|mean_r| > 6.5 σ_MAD`). Together they carry **~31–33 %** of the total fixed-pattern variance (`corr = 0.995` across disjoint halves).
  2. **Row/column stripes (`kx = 0`, `ky = 0`):** SNR `4.2×` (columns) and `1.7×` (rows).
  3. **Broadband per-pixel residual gain error:** **1.97 % RMS** flat across `k = 0.05–0.50` cyc/px in every detector quadrant (`corr_oe = 0.102–0.111`), with per-pixel SNR `~0.25` in the mean of 23 movies.
- **Disjoint 2-fold CV (12 train / 12 test) of `tools/refine_gain.py`:** defect `gain=0` masking + separable row/column axis Wiener + off-axis radial Wiener with a 4σ null-SE gate reduces out-of-sample fixed-pattern power to **60.5 % total** (including zeroing the defect pixels) and **87.7 % on clean non-defect pixels** (`col` 35.2 %, `row` 27.7 %, `dVar = −0.000061`). Radial-only Wiener reaches **97.3 %**. Naive unshrunk division inflates fixed-pattern power to **592.1 %** (`dVar = +0.002984`). With 23 training movies (LOO), the estimator predicts **46.6 %** total fixed-pattern power removed.
- **Measured global trajectory scale change (24/24 movies):** zeroing only the 2,442 exact-zero dead pixels (`dead_only`) stretches fitted global shifts by **`1.0517 ± 0.0024`** (range `1.033–1.070`, `rms = 0.314 px`, path `14.89 → 15.69 px`), and `wiener_gain` by **`1.0529 ± 0.0026`**. *Inferred mechanism:* the unmasked dead-pixel cluster acts as a stationary zero-shift anchor in global FFT cross-correlation. On the 2 checked movies (`00022`, `00035`), independently maximizing cross-frame coherence of dead-masked frames peaks at `1.03–1.05×` baseline's shifts across 30–3 Å; however, particle poses were held fixed and `8–3 Å` SSNR did not improve (`0.9909 ± 0.0058`).
- **RELION 5.0 3D reconstruction (matched 4,452 particles, `held22`, delete-one-movie jackknife SE):**
  - `dead_only` and `wiener_gain` show higher per-shell median point estimates at low/mid resolution (`15–10 Å`: **+2.7 %**, `10–8 Å`: **+4.1 % / +4.5 %**; no jackknife SE computed per shell), and are neutral to slightly negative in `8–3 Å` (`rho = 0.9909 ± 0.0058` and `0.9897 ± 0.0059`, ~1.6σ).
  - `wiener_gain` vs `dead_only` is indistinguishable (`rho = 0.9997 ± 0.0008`). `wiener_radial` vs `baseline` is null (`0.9993 ± 0.0014`).
  - `--local_interp cubic` stacks orthogonally: `+1.94 % ± 0.22 %` over `baseline` and `+1.93 % ± 0.35 %` over `wiener_gain`. On the primary `held22` subset, `wiener_gain_cubic` gives `rho = 1.0056 ± 0.0066` vs `baseline`, `0.9903 ± 0.0075` vs `cubic`, `d143 = 3.154 vs 3.124 Å` (baseline/cubic), and `dFSC 3.2 Å = +0.0113 ± 0.0061` (secondary `all24` `d143` is `3.186 vs 3.218 Å`).
  - **`--empirical_dw` remains falsified** even with LOMO refined gain: `wiener_gain_emp` gives `rho = 0.7989 ± 0.0618` and `dFSC 3.5 Å = −0.2155 ± 0.0267` vs `baseline` (`0.8365 ± 0.0393` vs `wiener_gain`). The remaining ~53 % fixed-pattern power (mostly broadband 1.87 % RMS per-pixel residual) still dominates high-frequency cross-frame power (`median dB(f1) = +145.4 Å²` vs `+150.5 Å²` in Wave 2B; `median dB(f24) = −74.3 Å²` vs `−70.4 Å²`).
- **Defaults are unchanged.** `src/` is unmodified; `tools/refine_gain.py` is standalone and opt-in.

## Tooling and verification

Added `tools/refine_gain.py` (subcommands `sums`, `build`, `check`) and `tests/test_refine_gain.py` (registered in `CMakeLists.txt` as `RefineGain`).

Key invariants:
- Defect pixels (`mean_raw == 0` or `|mean_r| > 6.5 σ_MAD`, estimated strictly from training movies) are written as `gain = 0` so MotionCorr's existing `defect_premask` (`src/motioncorr_runner.cpp:2056`) replaces them from valid neighbors.
- Separate scalar Wiener filters handle `kx = 0` (columns) and `ky = 0` (rows); radial shells handle off-axis modes. Every group is gated against its exact Parseval null SE under H₀ (`se_null = sqrt(half_scale * w_sum) * n_mean`, `--z-gate 4.0`). This accounts for conjugate-paired bins on `kx = 0` and `kx = nx/2` and purely real DC/Nyquist bins.
- `build --mode loo` builds strictly out-of-sample gains and reports unbiased disjoint 2-fold CV statistics.

Unit tests (`tests/test_refine_gain.py`, Python + NumPy, 0.44 s on `4GPUs`):
- Exact `gain = 1.0` negative control: `exact_identity = True`, 0 defects masked, output data array bit-identical to input (MRC header min/max/mean/rms fields are recomputed on write).
- Null z-score calibration (200 trials at `64×64`): `col_kx0`, `row_ky0`, and radial shell z-score std are all within `[0.80, 1.20]` (400-trial check: `1.049`, `1.085`, `1.024` at `64×64`; `1.141`, `1.098`, `1.052` at `63×65`).
- 2.5 % broadband low-SNR positive control (16 train / 16 test): Wiener strictly reduces out-of-sample fixed-pattern power and total variance; `--no-shrink` strictly increases both.
- Dead cluster + row/column stripes positive control: dead cluster zeroed, `col_stripe_ratio < 0.30`, `row_stripe_ratio < 0.30`, `fp_power_ratio_all < 0.15`, `total_var_delta < 0`.
- MRC header/stats round-trip.

CLI smoke check: `build --mode loo` on 6 synthetic exact-gain movies returned `exact_identity = True` on every fold and `cv_2fold.total_var_delta = 0.0`.

## Out-of-sample gain refinement (disjoint 2-fold CV, 12 train / 12 test)

| Method | FP RMS (all) | FP power % (all) | FP power % (clean) | Col stripe % | Row stripe % | Δ total var |
|---|---|---|---|---|---|---|
| `baseline` (`gain.mrc`) | 0.02408 | 100.0 % | 100.0 % | 100.0 % | 100.0 % | 0 |
| `unshrunk` (naive mean) | 0.05859 | 592.1 % | 592.1 % | 143.6 % | 65.7 % | +0.002984 |
| `radial only` | 0.02376 | 97.3 % | 97.3 % | 69.8 % | 67.2 % | −0.000013 |
| `defect + axis only` | 0.01874 | 60.6 % | 87.8 % | 35.2 % | 27.7 % | −0.000060 |
| `v2` (defect + axis + radial) | **0.01873** | **60.5 %** | **87.7 %** | **35.2 %** | **27.7 %** | **−0.000061** |

Note on `fp_diag.py` (detector-coordinate cross-frame power with zero-gain pixels replaced by frame mean, matching MotionCorr defect handling, true LOO gains): `dead_ax_wiener` reduced unaligned cross-frame power by 11–25 % across 20–3 Å on movies `00022` and `00035` (`wiener` radial-only: 0–7 %; `unshrunk`: +23 to +157 %).

## Real data: 7-arm RELION 5.0 3D benchmark

Hardware: `4GPUs`, GPU 1 (A100 80GB, `GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d`), CPUs 24–47, binary `wave2B/build-final/motioncorr` (SHA-256 `ebc0fbdb16484deb2c64729ea31b0897686231373fc4024df989dfb44ced6f6a`, built from `origin/feat/empirical-dw-and-cubic-warp-20261218` at commit `ff941e04bf1cf4d3e7a3e4aa5d8aa590e502a342`). Common flags: `--use_own --gpu 0 --j 8 --dose_weighting --dose_per_frame 1.277 --patch_x 5 --patch_y 5 --bfactor 150`. Downstream: CTFFIND 4.1, matched 4,452 particles, `relion_reconstruct --ctf --sym D2 --pad 2`, `relion_postprocess --auto_bfac` (288 half-maps, 144 postprocess runs for the 6-arm batch plus 48/24 for `dead_only`).

Paired against `baseline` (`held22` primary ± delete-one-movie jackknife SE):

| Arm | `rho` (8–3 Å) | `rho` (`all24`) | Δ`d143` (Å) | ΔFSC 4.0 | ΔFSC 3.5 | ΔFSC 3.2 | ΔFSC 3.0 |
|---|---|---|---|---|---|---|---|
| `cubic` | **1.0194 ± 0.0022** | 1.0173 | +0.000 ± 0.068 | +0.0047 ± 0.0011 | +0.0050 ± 0.0021 | +0.0073 ± 0.0028 | +0.0081 ± 0.0030 |
| `wiener_radial` | 0.9993 ± 0.0014 | 0.9992 | +0.000 ± 0.055 | −0.0005 ± 0.0007 | −0.0013 ± 0.0010 | +0.0019 ± 0.0012 | −0.0005 ± 0.0017 |
| `dead_only` | 0.9909 ± 0.0058 | 0.9935 | +0.031 ± 0.080 | −0.0036 ± 0.0023 | −0.0064 ± 0.0052 | +0.0036 ± 0.0047 | +0.0016 ± 0.0050 |
| `wiener_gain` | 0.9897 ± 0.0059 | 0.9920 | +0.031 ± 0.080 | −0.0035 ± 0.0024 | −0.0064 ± 0.0054 | +0.0030 ± 0.0052 | +0.0015 ± 0.0052 |
| `wiener_gain_cubic` | 1.0056 ± 0.0066 | 1.0111 | +0.031 ± 0.053 | +0.0010 ± 0.0027 | −0.0004 ± 0.0053 | +0.0113 ± 0.0061 | +0.0096 ± 0.0063 |
| `wiener_gain_emp` | 0.7989 ± 0.0618 | 0.8512 | +0.230 ± 0.218 | −0.1180 ± 0.0130 | −0.2155 ± 0.0267 | −0.0735 ± 0.0334 | −0.0668 ± 0.0209 |

Per-shell median SSNR ratio vs `baseline` (`held22`):

| Arm | 30–15 | 15–10 | 10–8 | 8–6 | 6–5 | 5–4.5 | 4.5–4 | 4–3.7 | 3.7–3.4 | 3.4–3.2 | 3.2–3.0 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `cubic` | 0.996 | 1.005 | 1.002 | 1.004 | 1.011 | 1.015 | 1.022 | 1.037 | 1.023 | 1.063 | 1.048 |
| `wiener_radial` | 0.992 | 1.003 | 1.007 | 1.001 | 1.001 | 1.000 | 0.995 | 0.998 | 0.995 | 1.007 | 1.003 |
| `dead_only` | 1.006 | **1.027** | **1.041** | 0.994 | 1.000 | 0.990 | 0.989 | 0.985 | 0.971 | 0.997 | 0.963 |
| `wiener_gain` | 1.006 | **1.027** | **1.045** | 0.996 | 1.000 | 0.990 | 0.986 | 0.986 | 0.971 | 0.994 | 0.969 |
| `wiener_gain_cubic` | 1.007 | **1.032** | **1.047** | 0.999 | 1.011 | 1.005 | 1.011 | 1.021 | 0.996 | 1.055 | 1.018 |
| `wiener_gain_emp` | 1.000 | 1.005 | 1.001 | 0.926 | 0.924 | 0.861 | 0.731 | 0.544 | 0.389 | 0.442 | 0.378 |

Note: the `15–10 Å` and `10–8 Å` gains above are per-shell median point estimates without jackknife SE. The benchmark runs were generated before the `rfft2` conjugate-symmetry null-SE fix in `tools/refine_gain.py` (which only affects the 4σ null gate; real K2 `col_kx0` and `row_ky0` groups sit far above 4σ, so the generated MRC gains are unaffected).

Global trajectories (24 movies, paired against `baseline`):

| Arm | Scale `s_arm / s_base` | RMS diff (px) | Mean path (px) |
|---|---|---|---|
| `baseline` | 1.00000 | 0.0000 | 14.894 |
| `wiener_radial` | 1.00218 ± 0.00037 | 0.0261 | 14.913 |
| `dead_only` | **1.05172 ± 0.00240** | 0.3142 | 15.690 |
| `wiener_gain` | **1.05292 ± 0.00255** | 0.3199 | 15.707 |

## Why `--empirical_dw` still failed

With `M = 23` movies at `~26 e/px`, the broadband white per-pixel gain residual (`1.97 %` RMS) has per-pixel SNR `~0.25`. Even optimal Wiener shrinkage leaves `~82–88 %` of that broadband variance in place. Reducing broadband white residual gain power by `>80 %` via multi-movie averaging alone would require `M ≳ 400` movies. Because that broadband component dominates high-frequency cross-frame power after dead-pixel masking, reference-free `--empirical_dw` still sees inflated coherence between late frames (median `dB(f1) = +145.4 Å²`, `dB(f24) = −74.3 Å²`, `w4(f1) = 0.095` vs GG `0.511`, `w4(f24) = 0.105` vs GG `0.016`).

## Limitations and next steps

- One dataset (24 K2 tutorial movies, 200 kV, `22.9–27.6 e/px`). On larger sessions (`M ≳ 200–500`), broadband Wiener weights rise toward 1 and residual gain refinement removes far more high-frequency fixed-pattern power.
- Particle poses and CTF parameters are fixed from the tutorial refinement (not re-refined per arm); re-refining poses after removing the 5.2 % dead-spot trajectory bias was not run.
- `--refine_gain` is kept as the standalone helper `tools/refine_gain.py` rather than wired into `src/`; default `v1` is untouched.
- For reference-free empirical dose weighting on small movie sets (`M ~ 20–50`), the next step is subtracting detector-coordinate fixed-pattern cross-power directly inside the estimator rather than relying on multi-movie gain averaging alone.

## Files

- `tools/refine_gain.py`: standalone empirical-Bayes gain refinement tool (`sums`, `build`, `check`).
- `tests/test_refine_gain.py`: negative/positive controls and MRC round-trip tests (`RefineGain` in `CMakeLists.txt`).
- `docs/research/fixed_pattern_gain_20261219/results.json`: all endpoints, jackknife SEs, per-shell ratios, CTFFIND, trajectories, empirical-DW comparison, and 2-fold CV stats.
- Raw scratch, gains, half-maps and logs: `4GPUs:/mnt/clathrin/alex-research-20261218/wave3A`.
