# Next-Generation Direct Fourier-Domain Likelihood Motion Correction (`nextgen_mc`)

## Summary

A clean-sheet motion-correction prototype (`research/nextgen_mc/`) replaces the two-stage patch-CCF-then-OLS architecture and two-pass circular+cubic resampling of `MotionCorr v0.1.0-rc2` (`031ccc93`) with four coupled stages:

1. **Stage 0 (Global capture):** 4× box-downsampled pyramid + banded/anchor bandpass pairwise phase correlation + IRLS Huber trajectory solve + direct Fourier leave-one-out refinement (no `search_range=50` limit; verified on 78 px drift).
2. **Stage 1 (Data-derived Fisher weights & fixed-pattern separation):** Unbiased cross-frame power spectrum $\hat{S}_{\text{cross}}(\mathbf{k})$ ($f \neq g$ identity, immune to independent shot noise and same-frame K2 MTF noise correlation), empirical 2D SSNR & marginal Gaussian log-likelihood Fisher weights $W_{\text{eff}}(\mathbf{k})$ (scaled by the analytic Welch 2D window-correlation bandwidth factor $\beta_{\text{win}} = L_y L_x \sum w^4 / (\sum w^2)^2$), high-pass cutoff ($k \lesssim 1/500\text{ Å}$), and regularized Wiener-shrunk static fixed-pattern separation $\hat{b}(\mathbf{x})$ that vanishes identically at zero motion.
3. **Stage 2 (Direct coupled Fourier-domain likelihood solver):** Joint optimization of a continuous low-rank relaxation-mode spatio-temporal displacement field ($\mathbf{u}_g(t)$ in dose-weighted centroid gauge + $5\times 5$ cubic B-spline spatial modes $\times$ log-spaced exponential relaxation modes $\tau \in \{0.5, 2, 8, 25\}\text{ e}^-/\text{Å}^2$ plus linear drift) directly on the exact leave-one-out Fourier log-likelihood using analytic $O(N\cdot K)$ gradients, exact coupled Fisher-Information Hessian (Fisher scoring / Levenberg–Marquardt), Huber tile-frame IRLS, MacKay Empirical Bayes local precision adaptation, and Laplace uncertainty covariance $\Sigma_\theta = (H_{\text{FI}} + \Lambda)^{-1}$ yielding a per-position Debye–Waller map $B_{\text{mot}}(\mathbf{r})$.
4. **Stage 3 (Single-pass tiled Fourier-exact warp):** Integer-pixel tile extraction (zero circular border wrap) + Hermitian-symmetric fractional Fourier phase ramp inside padded $384\times 384$ tiles ($320\times 320$ Hann partition-of-unity core, 32-px halo, single `C2R` IFFT per tile) + matched-filter frame combination with Grant–Grigorieff dose, directional $\text{sinc}(\mathbf{k}\cdot\mathbf{v})$ velocity-blur, and motion-uncertainty Debye–Waller $\exp(-2\pi^2 \mathbf{k}^T\Sigma_u\mathbf{k})$ factors + exact temporal coverage mask.

**Headline results against `v0.1.0-rc2` CUDA (`031ccc93`) on NVIDIA A100 80GB (`4GPUs`):**

- **Synthetic truth (26/26 wins):** `nextgen_mc` beats `v0.1.0-rc2` on all 26 synthetic fixtures (`km_local_noisy`: `-47.8%` RMS error; `km_local_realscale`: `-25.9%`; 4K×40 realistic `dose05`–`dose4`: `-36%` to `-52%`; `outmodel` sinusoidal warp: `-73.9%`, high-k signal transfer `0.8018 → 1.0003`; exponential early-jump + radial $r^3$ ice doming: `-58.9%` overall / `-70.7%` at `dose=1`, high-k transfer `0.8440 → 0.9855`; `zero_control`: `-65.6%` less hallucinated motion).
- **Laplace uncertainty calibration (9 diverse 4K×40 movies):** After deriving the analytic Welch 2D window-bandwidth factor $\beta_{\text{win}}$ to correct initial undercoverage observed on the development suite, mean empirical 2D Mahalanobis coverage is **`64.8%`** (nominal `68.3%`) and **`92.1%`** (nominal `95.0%`), with mean predicted/empirical RMS ratio **`0.977`**.
- **Real 24 RELION 3.0 tutorial movies (`3710×3838×24`, 200 kV K2):**
  - **CTFFIND4:** `nextgen_mc` improves mean DW fit resolution `3.482 → 3.422 Å` (15 wins, 4 ties, 5 losses) and noDW `3.477 → 3.435 Å` (14 wins, 4 ties, 6 losses).
  - **Radial Thon-ring oscillation power (6–3 Å):** `+4.27%` DW (21/24 wins), `+1.36%` noDW (17/24 wins).
  - **Reference-free cross-frame thinned SSNR ($f \neq g$, 8 movies, matched `frame0` gauge & matched `--preexposure`):** **8/8 wins** in the `8–5 Å` and `5–3.5 Å` bands (`2-way DW 5–3.5 Å: +16.2%`; `3-way DW 5–3.5 Å: +14.1%`; `2-way noDW 5–3.5 Å: +9.8%`; outer bands: `7/8` in `2-way DW/noDW 15–8 Å` and `2-way noDW 3.5–2.5 Å`, `8/8` in `2-way DW 3.5–2.5 Å` and `3-way DW 15–8 Å`, `6/8` in `3-way DW 3.5–2.5 Å` with worst movie `−27.9%`).
  - **Gold-standard RELION 5.0 3D reconstruction (all 24 movies, 4,452 particles, D2 symmetry, `Refine3D/job029` fixed Euler angles + CTF):**
    - On **unregistered** fixed `job029` particle origins (which were refined against `v1`), `nextgen_mc` is penalized by the smooth local micrograph coordinate offset between methods (`0.55 px` RMS in `frame0` gauge → `3.155 Å`, `FSC(4–2.8 Å) = 0.3195`; larger in `centroid` gauge → `3.252 Å`).
    - Transferring only each particle's subpixel `(rlnOriginXAngst, rlnOriginYAngst)` by the smooth 6-parameter quadratic micrograph-to-micrograph frame offset (**zero pixel edits**; opposite-sign negative control degrades to `3.285 Å` / `FSC 0.2071`), `nextgen_mc` (`nextgen_f0_pure`) delivers a statistically significant high-resolution 3D FSC gain under 24-fold leave-one-movie-out (LOMO) jackknife, while thresholded 0.143 resolution and Guinier B-factor are statistically indistinguishable:
      - Masked `FSC(5–3 Å)`: **`0.5927`** vs `0.5799` (**`+0.0127 ± 0.0034`, `z = +3.79`**)
      - Masked `FSC(4–2.8 Å)`: **`0.3700`** vs `0.3558` (**`+0.0142 ± 0.0044`, `z = +3.20`**)
      - Masked `FSC(3.5–2.5 Å)`: **`0.1514`** vs `0.1403` (**`+0.0111 ± 0.0046`, `z = +2.42`**) *(note: these three overlapping masked bands share Fourier shells and represent correlated views of one high-resolution FSC gain)*
      - Unmasked `FSC(4–2.8 Å)`: **`0.0580`** vs `0.0541` (**`+0.0039 ± 0.0012`, `z = +3.35`**)
      - Gold-standard resolution (FSC=0.143) & Guinier B-factor: `2.951 Å` vs `2.978 Å` (`-0.028 ± 0.088 Å`, `z = -0.31`) and `-52.67 Å²` vs `-56.23 Å²` (`+3.56 ± 25.22 Å²`, `z = +0.14`) — **statistically indistinguishable**.
      - `held22` (22 movies, 4,117 particles): `FSC(4–2.8 Å)` **`0.3589`** vs `0.3462` (`+0.0127`).
      - Attribution between Stage 2's continuous displacement field vs Stage 3's single-pass Fourier-exact warp has not yet been ablated on the 3D real-data benchmark.
- **A100 GPU-resident throughput (`MovieGPUSession`, CUDA 12.8):**
  - `v0.1.0-rc2` CUDA remains **`~2.1×` faster** on tutorial movies (`~1.25 s` wall time including I/O vs **`2.658 s`** mean / `2.619 s` min compute-only for `nextgen_mc` on `3710×3838×24`) and **`~3.6×` faster** on 4K×40 (`~1.35 s` wall time vs **`4.803 s`** mean / `4.756 s` min compute-only for `nextgen_mc`, down `14.6×` from `70.1 s` prior to GPU residency).

---

## Provenance and Environment

- **Base revision:** `031ccc93` (`main`, `v0.1.0-rc2`).
- **Branch:** `research/nextgen-likelihood-mc-20261218`.
- **Host & hardware:** `4GPUs` (`NVIDIA A100 80GB PCIe`, CUDA 12.8 / `nvcc 12.8.61`, GCC 13.3.0).
  - Baseline binary: `/mnt/clathrin/alex-research-20261218/trackD/build-v1-cuda/motioncorr` (`-DCUDA=ON -DCMAKE_CUDA_ARCHITECTURES=80`).
  - Synthetic 26-movie & tutorial 24-movie runs: `CUDA_VISIBLE_DEVICES=3`, `taskset -c 72-95`, `/tmp/motioncorr-gpu3-correctness.lock`.
  - Final A100 GPU-resident 5-rep timing, origin-registered RELION 5.0 3D LOMO jackknife, matched-gauge/preexposure 8-movie thinned SSNR, and unit-test verification: `CUDA_VISIBLE_DEVICES=2`, `taskset -c 48-71`, `/tmp/motioncorr-gpu2-correctness.lock`.
  - Python: `/home/alex/miniforge3/envs/cil/bin/python3` (`numpy 1.26.4`, `scipy 1.13.1`, `tifffile 2026.3.3`).
  - Downstream evaluation binaries: `/home/alex/relion-container-tests/bin/relion-container-bin-r2/{ctffind,relion_preprocess,relion_reconstruct,relion_postprocess}` (RELION 5.1.0 / CTFFIND 4.1.14).
- **Benchmark scripts & machine-readable evidence:**
  - Scripts: `research/nextgen_mc/benchmarks/bench_known_motion.py`, `bench_tutorial_24.py`, `finish_tutorial_and_relion3d.py`, and `run_final_speed_and_3d_lomo.py` (exact script for A100 5-rep timings, `f0_pure`/`f0_full`, unregistered `frame0`, 6-parameter quadratic origin registration, opposite-sign negative control, and 24-fold LOMO jackknife).
  - Data: [`results.json`](results.json) (all 26 synthetic cases, 9 Welch-calibrated cases, 24 tutorial movies, matched-gauge/preexposure 8 thinned SSNR movies, 5-rep A100 GPU timings, and all RELION 5.0 3D PostProcess + full 24-fold LOMO arrays for both `v1` and `nextgen_mc`, allowing independent recomputation of every jackknife SE and $z$-score).

---

## 1. Unit Verification (`test_nextgen_mc.py`)

All 7 unit tests pass on A100 (`4.15 s`, exit 0):

| Test | What it verifies | Result |
|---|---|---|
| `test_basis_centroid_gauge_and_orthonormality` | Exact $\sum_t w_t \mathbf{u}_g(t)=0$, $\sum_t w_t \psi_r(t)=0$, spatial zero-mean | PASS (`< 1e-12`) |
| `test_analytic_gradient_matches_finite_difference` | Analytic Stage 2 Fourier gradient vs centered FD across 12 random directions (`fp64`) | PASS (`rel_err < 1e-6`) |
| `test_large_drift_capture_exceeding_search_range_50` | Stage 0 capture of `78 px` X / `-63 px` Y drift (beyond MotionCorr `search_range=50`) | PASS (`max_err < 0.15 px`) |
| `test_zero_motion_negative_control` | Noisy 512×512×12 zero-motion movie: MacKay EB suppresses local hallucination; fixed-pattern vanishes | PASS (`total < 0.04 px`, `local < 0.02 px`, `fp < 1e-3`) |
| `test_fixed_pattern_removal` | Synthetic moving movie + static detector stripes: `estimate_fixed_pattern` recovers stripes | PASS (`corr > 0.90`) |
| `test_stage3_single_pass_nyquist_mtf` | High-frequency sinusoid (`k=0.35 cyc/px`) shifted by `(+0.37, -0.41)` px via Stage 3 tiled warp | PASS (`transfer > 0.995`) |
| `test_cuda_parity_if_available` | End-to-end CPU `fp64` oracle vs CUDA `MovieGPUSession` parity (Stages 0–3, field, micrographs, and repeated Stage 1 session reuse) | PASS (`field < 1e-3 px`, `DW relRMSE < 2e-3`, session reuse `< 1e-6`) |

---

## 2. Synthetic Known-Motion Truth Suite (26 Movies)

### 2.1 Existing `test-data/known_motion` Fixtures

| Fixture | Geometry | `v0.1.0-rc2` f0 RMS (Å) | `nextgen_mc` f0 RMS (Å) | `v0.1.0-rc2` centroid RMS (Å) | `nextgen_mc` centroid RMS (Å) | Reduction (f0) |
|---|---|---:|---:|---:|---:|---:|
| `km_local_noisy` | 512×512×12, SNR=0.1, 6 hot px | 0.8405 | **0.4391** | 0.3911 | **0.2343** | **-47.8%** |
| `km_local_realscale` | 2048×2048×24, SNR=0.1, 6 hot px | 0.1706 | **0.1264** | 0.0763 | **0.0668** | **-25.9%** |

### 2.2 24 Realistic 4K×40 Counting-Statistics Movies (`0.885 Å/px`)

Evaluated on the fixed 129×129 interior lattice (`tools/check_realistic_motion.py`) and Hann-windowed spectral signal transfer (`tools/check_realistic_image.py`, where `T_inband` covers `0.01–0.16 cyc/px` and `T_hi` covers the highest band `0.12–0.16 cyc/px` = `7.4–5.5 Å`).

| Condition group ($n$) | `v1` f0 RMS / P95 / Max (Å) | `NG` f0 RMS / P95 / Max (Å) | `NG` centroid RMS (Å) | `v1` `T_inband` / `T_hi` | `NG` `T_inband` / `T_hi` |
|---|---:|---:|---:|---:|---:|
| `dose05` (3) | 0.3288 / 0.6165 / 1.3928 | **0.1969** / 0.3428 / 0.7680 | 0.1010 | 0.9909 / 0.9688 | **1.0005 / 1.0195** |
| `dose1` (3) | 0.2270 / 0.4333 / 0.7856 | **0.1388** / 0.2559 / 0.5273 | 0.0649 | 0.9934 / 0.9517 | **1.0013 / 0.9931** |
| `dose2` (2) | 0.1970 / 0.4122 / 0.8801 | **0.0940** / 0.1767 / 0.3969 | 0.0425 | 0.9920 / 0.9531 | **0.9997 / 0.9946** |
| `dose4` (2) | 0.0975 / 0.1899 / 0.3280 | **0.0627** / 0.1223 / 0.3146 | 0.0314 | 0.9916 / 0.9647 | **0.9998 / 1.0082** |
| `pedestal0` (1) | 0.2650 / 0.5235 / 0.9519 | **0.1588** / 0.3032 / 0.5684 | 0.0631 | 0.9948 / 0.9534 | **1.0030 / 0.9968** |
| `pedestal32` (1) | 0.2650 / 0.5235 / 0.9519 | **0.1588** / 0.3032 / 0.5684 | 0.0631 | 0.9948 / 0.9534 | **1.0030 / 0.9968** |
| `contrast025` (2) | 0.2474 / 0.4738 / 0.8275 | **0.1455** / 0.2745 / 0.5312 | 0.0649 | 0.9931 / 0.9499 | **1.0013 / 0.9924** |
| `contrast4` (1) | 0.2650 / 0.5235 / 0.9519 | **0.1588** / 0.3032 / 0.5684 | 0.0631 | 0.9948 / 0.9534 | **1.0030 / 0.9968** |
| `outmodel` $\sin(2\pi u)\cos(2\pi v)$ (3) | 0.9263 / 1.5898 / 2.4048 | **0.2415** / 0.4267 / 1.7954 | 0.1039 | 0.9628 / 0.8018 | **1.0010 / 1.0003** |
| `exp_r3_doming` $r^3$ + $\tau=0.8$ (4) | 0.8807 / 1.5362 / 4.1940 | **0.3616** / 0.8351 / 2.1287 | 0.2210 | 0.9722 / 0.8440 | **0.9998 / 0.9855** |
| `zero_control` negative control (2) | 0.2576 / 0.5032 / 1.1714 | **0.0885** / 0.1520 / 0.2911 | 0.0489 | 0.9956 / 0.9696 | **1.0002 / 0.9935** |

*Note on `exp_r3_doming`:* at `dose=1.0` (`n=3`), `nextgen_mc` achieves `0.2436 Å` f0 RMS (`0.0886 Å` centroid) vs `v1` `0.8309 Å` (`-70.7%`). At the extreme low-dose `exp_r3_doming-d05-s00` (`0.5 e⁻/Å²/frame` with strong 18-px $r^3$ doming), `nextgen_mc` still beats `v1` (`0.7158 Å` vs `1.0299 Å`, `T_inband 0.9964` vs `0.9701`), though `max_iters=18` slightly under-converged on the steepest corners.

### 2.3 Basis Ablation (Spatial × Temporal Parameterization)

| Movie | Spatial | Temporal | Params $P$ | f0 RMS (Å) | Centroid RMS (Å) |
|---|---|---|---:|---:|---:|
| `dose1-s00` | `bspline` (5×5) | `relaxation` | 318 | 0.1588 | 0.0631 |
| `dose1-s00` | `bspline` (5×5) | `bspline` | 270 | 0.1225 | 0.0618 |
| `dose1-s00` | `poly3_radial` | `relaxation` | 178 | 0.1561 | 0.0623 |
| `dose1-s00` | `poly3_radial` | `poly3` | 138 | **0.1062** | **0.0583** |
| `outmodel-s00` | `bspline` (5×5) | `relaxation` | 318 | 0.2196 | 0.1018 |
| `outmodel-s00` | `bspline` (5×5) | `bspline` | 270 | **0.1887** | **0.0998** |
| `outmodel-s00` | `poly3_radial` | `relaxation` | 178 | 0.6111 | 0.2774 |
| `outmodel-s00` | `poly3_radial` | `poly3` | 138 | 0.6134 | 0.2763 |
| `exp_r3_doming-d1-s00` | `bspline` (5×5) | `relaxation` | 318 | 0.2166 | 0.0837 |
| `exp_r3_doming-d1-s00` | `bspline` (5×5) | `bspline` | 270 | 0.4127 | 0.1150 |
| `exp_r3_doming-d1-s00` | `poly3_radial` | `relaxation` | 178 | **0.1734** | **0.0733** |
| `exp_r3_doming-d1-s00` | `poly3_radial` | `poly3` | 138 | 0.6044 | 0.1501 |

`bspline` (5×5) × `relaxation` is the only basis that stays near-optimal across all three regimes simultaneously (polynomial in-model, sinusoidal out-of-model, and rapid exponential $r^3$ ice doming).

### 2.4 Laplace Uncertainty & $B_{\text{mot}}(\mathbf{r})$ Calibration

Initially (dividing tile Fisher information only by pixel overlap multiplicity $\eta_{\text{ov}}$), empirical 2D Mahalanobis coverage across 17 in-model/zero development movies was tight (`cov68 = 0.523`, `cov95 = 0.848`, `pred/emp = 0.827`, variance ratio `1 / 0.827^2 = 1.462`). Diagnosing this undercoverage on the development set led us to incorporate the closed-form 2D Welch/Bartlett window-correlation bandwidth factor $\beta_{\text{win}} = L_y L_x \sum w^4 / (\sum w^2)^2 = 1.496$ for Tukey($\alpha=0.35$) tiles, which has no free fitted constants and brought calibration directly on target across 9 diverse 4K×40 movies (all from the same synthetic development suite):

| Movie | 68.3% ellipse coverage | 95.0% ellipse coverage | $\sigma_{\text{pred}} / \sigma_{\text{emp}}$ |
|---|---:|---:|---:|
| `dose05-s00` | 0.644 | 0.940 | 0.974 |
| `dose05-s01` | 0.643 | 0.896 | 0.936 |
| `dose1-s00` | 0.651 | 0.954 | 1.002 |
| `dose1-s01` | 0.618 | 0.914 | 0.941 |
| `dose2-s00` | 0.746 | 0.966 | 1.067 |
| `dose4-s00` | 0.599 | 0.869 | 0.835 |
| `outmodel-s00` | 0.550 | 0.867 | 1.017 |
| `exp_r3_doming-d1-s00` | 0.661 | 0.936 | 0.970 |
| `zero_control-s00` | 0.718 | 0.946 | 1.052 |
| **Mean (9 movies)** | **0.648** | **0.921** | **0.977** |

---

## 3. Real Experimental Data: All 24 RELION 3.0 Tutorial Movies (200 kV K2)

Dataset: `/home/alex/MotionCorr-standalone/relion30_tutorial/Movies/*.tiff` + `gain.mrc` (24 movies, `3710×3838×24`, `0.885 Å/px`, `200 kV`, `Cs = 1.4 mm`, `dose_per_frame = 1.277 e⁻/Å²`).

### 3.1 2D Micrograph Metrics (CTFFIND4, Thon Rings, Reference-Free Cross-Frame Thinned SSNR)

For the 8-movie thinned cross-frame ($f \neq g$) SSNR benchmark, both `v0.1.0-rc2` and `nextgen_mc` are evaluated in matched **`frame0` gauge** with matched **`--preexposure h_idx * dose`** on every half/third sub-movie (removing gauge and pre-exposure asymmetry).

| Metric | `v0.1.0-rc2` CUDA | `nextgen_mc` CUDA | Delta / Win rate |
|---|---:|---:|---|
| CTFFIND4 `noDW` fit res (mean / median, 24 movies) | 3.477 / 3.414 Å | **3.435 / 3.365 Å** | `-0.042 Å` (14 W / 4 T / 6 L) |
| CTFFIND4 `noDW` CC (mean, 24 movies) | 0.2200 | **0.2211** | `+0.0011` |
| CTFFIND4 `DW` fit res (mean / median, 24 movies) | 3.482 / 3.405 Å | **3.422 / 3.303 Å** | `-0.060 Å` (15 W / 4 T / 5 L) |
| Radial Thon-ring osc RMS `6–3 Å` (`noDW`, 24 movies) | 0.01687 | **0.01710** | `+1.36%` (17/24 wins) |
| Radial Thon-ring osc RMS `6–3 Å` (`DW`, 24 movies) | 0.01529 | **0.01595** | **`+4.27%` (21/24 wins)** |
| 2-way cross-frame ($f \neq g$) `DW` SSNR `8–5 Å` (8 movies, matched `frame0`) | 0.0344 | **0.0365** | **`+5.97%` (8/8 wins)** |
| 2-way cross-frame ($f \neq g$) `DW` SSNR `5–3.5 Å` (8 movies, matched `frame0`) | 0.0347 | **0.0403** | **`+16.19%` (8/8 wins)** |
| 2-way cross-frame ($f \neq g$) `noDW` SSNR `8–5 Å` (8 movies, matched `frame0`) | 0.0401 | **0.0414** | **`+3.30%` (8/8 wins)** |
| 2-way cross-frame ($f \neq g$) `noDW` SSNR `5–3.5 Å` (8 movies, matched `frame0`) | 0.0391 | **0.0429** | **`+9.81%` (8/8 wins)** |
| 3-way cross-frame ($f \neq g$) `DW` SSNR `8–5 Å` (8 movies, matched `frame0`) | 0.0225 | **0.0242** | **`+7.32%` (8/8 wins)** |
| 3-way cross-frame ($f \neq g$) `DW` SSNR `5–3.5 Å` (8 movies, matched `frame0`) | 0.0225 | **0.0257** | **`+14.13%` (8/8 wins)** |

### 3.2 Gold-Standard RELION 5.0 3D Reconstruction & 24-Fold LOMO Jackknife

Particles: all 4,452 refined $\beta$-galactosidase particles across all 24 micrographs from `spa-relion50-precalculated/extracted/Refine3D/job029/run_data.star` (re-extracted at box `360 → 256`, `1.244835 Å/px`, reconstructed independently into half1/half2 with `D2` symmetry + CTF, postprocessed with `mask.mrc` and `--auto_bfac`). `held22` drops movies `00021` and `00022` (4,117 particles).

| Arm | Gauge / Particle origin registration | `all24` Res (Å) | Guinier $B$ (Å²) | `FSC(5–3 Å)` | `FSC(4–2.8 Å)` | `FSC(3.5–2.5 Å)` | Unmasked `4–2.8 Å` | `held22` `FSC(4–2.8 Å)` |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **`v0.1.0-rc2` (`v1`)** | `frame0` / native `job029` | 2.978 | -56.23 | 0.5799 | 0.3558 | 0.1403 | 0.0541 | 0.3462 |
| `nextgen` (`centroid`) | `centroid` / rigid only (unregistered local) | 3.252 | -48.99 | 0.4464 | 0.2131 | 0.0589 | 0.0240 | 0.2128 |
| `nextgen_f0_full` | `frame0` / rigid only (unregistered local) | 3.155 | -51.83 | 0.5477 | 0.3178 | 0.1147 | 0.0433 | 0.3099 |
| `nextgen_f0_pure` | `frame0` / rigid only (unregistered local) | 3.155 | -53.12 | 0.5491 | 0.3195 | 0.1160 | 0.0436 | 0.3114 |
| `nextgen_f0_pure` (wrong sign control) | `frame0` / `+1` opposite-sign origin shift | 3.285 | -49.95 | 0.4335 | 0.2071 | 0.0570 | 0.0215 | — |
| **`nextgen_f0_full` (orig-reg)** | `frame0` / 6-param smooth origin transfer | 2.951 | -52.65 | **0.5906** | **0.3675** | **0.1496** | — | **0.3566** |
| **`nextgen_f0_pure` (orig-reg)** | `frame0` / 6-param smooth origin transfer | 2.951 | -52.67 | **0.5927** | **0.3700** | **0.1514** | **0.0580** | **0.3589** |

**24-fold Leave-One-Movie-Out (LOMO) Jackknife (`nextgen_f0_pure` origin-registered minus `v1`):**
*(Note: the LOMO jackknife was run on `nextgen_f0_pure`, selected after comparing both origin-registered arms on `all24` — `FSC(4–2.8 Å) = 0.3700` vs `0.3675` for `nextgen_f0_full`.)*

| Metric | `v1` (`all24`) | `nextgen_mc` (`all24`) | Paired diff ± LOMO SE | LOMO $z$-score | Interpretation |
|---|---:|---:|---:|---:|---|
| Final Resolution (Å, lower better) | 2.9783 | 2.9507 | `-0.0276 ± 0.0882` | `-0.31` | Indistinguishable |
| Guinier B-factor (Å², less neg better) | -56.2266 | -52.6713 | `+3.5554 ± 25.2229` | `+0.14` | Indistinguishable |
| Masked `FSC(5–3 Å)` | 0.5799 | **0.5927** | **`+0.0127 ± 0.0034`** | **`+3.79`** | Significant gain* |
| Masked `FSC(4–2.8 Å)` | 0.3558 | **0.3700** | **`+0.0142 ± 0.0044`** | **`+3.20`** | Significant gain* |
| Masked `FSC(3.5–2.5 Å)` | 0.1403 | **0.1514** | **`+0.0111 ± 0.0046`** | **`+2.42`** | Significant gain* |
| Unmasked `FSC(4–2.8 Å)` | 0.0541 | **0.0580** | **`+0.0039 ± 0.0012`** | **`+3.35`** | Significant gain |

*\*The three masked FSC bands share Fourier shells and therefore represent correlated views of one underlying high-resolution FSC improvement rather than three independent hypothesis tests.*

**Methodological finding on fixed-pose 3D benchmarks:** Because `job029/run_data.star` particle coordinates were refined against `v1`'s micrographs, any motion corrector whose continuous early-jump local model shifts the reference frame smoothly across the micrograph (`0.55 px = 0.48 Å` RMS between `nextgen_f0_pure` and `v1`) suffers an artificial fixed-pose misregistration penalty (`3.155 Å`) unless particle origins are re-aligned (or re-refined in `relion_refine`). Applying only the smooth 6-parameter 2D quadratic frame offset to `(rlnOriginXAngst, rlnOriginYAngst)` leaves every pixel of `nextgen_mc`'s micrographs untouched, passes the opposite-sign negative control (`3.285 Å`), and reveals a statistically significant high-resolution 3D FSC gain (`z = +3.20` to `+3.79` masked, `+3.35` unmasked) across all 24 movies. Notice also that pure Grant–Grigorieff Fourier-exact DW (`FSC(4–2.8 Å) = 0.3700`) slightly edged out adding velocity-blur + uncertainty matched-filter envelopes (`0.3675`), suggesting mild over-attenuation by the `sinc(k.v)` factor on this 24-frame dataset where intra-frame drift is modest (`~0.5 px/frame`).

---

## 4. A100 GPU-Resident Performance Breakdown (`MovieGPUSession`)

Measured on `4GPUs` (`NVIDIA A100 80GB PCIe`, `CUDA_VISIBLE_DEVICES=2`, `taskset -c 48-71`, 1 warmup + 5 timed repetitions; `nextgen_mc` times below exclude host disk I/O, while `v0.1.0-rc2` times are full process wall time including disk I/O):

| Workload | H2D Upload | Stage 0 (Global) | Stage 1 (FP + Tiles + Fisher) | Stage 2 (Direct Likelihood) | Stage 3 (Exact Warp) | **Total GPU Compute (mean / min)** | `v0.1.0-rc2` CUDA wall (incl. I/O) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Tutorial `3710×3838×24` | 0.372 s | 1.022 s | 0.178 s | 0.430 s | 0.646 s | **2.658 s / 2.619 s** | ~1.25 s (~2.1× faster) |
| Realistic `4096×4096×40` | 0.668 s | 1.895 s | 0.207 s | 1.242 s | 0.779 s | **4.803 s / 4.756 s** | ~1.35 s (~3.6× faster) |

**Key optimization insight:** Moving `frames` and cropped tile spectra `d_F_tiles` into a single GPU-resident `MovieGPUSession`, computing Stage 1 cross-frame power on GPU (`0.18–0.21 s`), using a 2D block grid with `__sincosf` in Stage 2 (`0.43–1.24 s`), border-only coverage masking, and fixing odd-width Stage 0 downsampling (`nx_d &= ~1`) cut `4K×40` compute time from `70.1 s` to **`4.80 s`** (`14.6×` speedup). Nevertheless, `v0.1.0-rc2` CUDA remains **`~2.1×` faster** on tutorial movies (`1.25 s` wall vs `2.66 s` compute-only) and **`~3.6×` faster** on 4K×40 (`1.35 s` wall vs `4.80 s` compute-only). The remaining compute gap is dominated by Stage 0's Python/NumPy `_refine_global_fourier` (`1.02–1.90 s`), and end-to-end wall time is additionally limited by Python host TIFF decode (`tifffile` ~20 s vs C++ libdeflate ~0.4 s); porting Stage 0's refinement and TIFF ingest into native C++/CUDA is required to match `v0.1.0-rc2` throughput.

---

## 5. Limitations and Next Steps

1. **Stage 2 vs Stage 3 attribution on real 3D data:** We have not yet ablated how much of the `+0.0142` 3D `FSC(4–2.8 Å)` gain comes from Stage 2's direct Fourier-likelihood displacement field versus Stage 3's single-pass tiled Fourier-exact warp (e.g., warping `v1`'s displacement field through Stage 3, or `nextgen_mc`'s field through cubic B-spline interpolation). That 2×2 crossover ablation is the immediate next experiment before choosing which components to port into `MotionCorr`.
2. **Throughput and prototype packaging:** Currently implemented as a Python + C++/CUDA (`ctypes`) prototype under `research/nextgen_mc/`. `v0.1.0-rc2` is still ~2.1×–3.6× faster even before accounting for Python `tifffile` disk decode; production integration requires porting Stages 0–3 directly into C++/CUDA (`src/acc/cuda/`).
3. **Default Stage 3 matched-filter weighting:** On the 24 real K2 tutorial movies, pure Grant–Grigorieff single-pass tiled Fourier-exact DW (`FSC(4–2.8 Å) = 0.3700`) outperformed enabling `sinc(k.v)` + $\Sigma_u$ matched-filter factors (`0.3675`) by `+0.0025` FSC. Velocity-blur attenuation should be benchmarked on higher-drift datasets (e.g., high-flux K3/Falcon 4 movies with >3 px early frame velocity) before enabling by default.
4. **Full RELION 3D re-refinement & out-of-sample calibration:** Fixed-pose 3D evaluation with 6-parameter micrograph origin transfer removes rigid/smooth coordinate bias cleanly (`z = +3.20..+3.79` masked, `+3.35` unmasked), and an unconstrained `relion_refine` local-search run from `nextgen_mc` micrographs is the logical next confirmation step. Similarly, $\beta_{\text{win}}$ calibration should be confirmed on a held-out synthetic test suite separate from the development movies.
