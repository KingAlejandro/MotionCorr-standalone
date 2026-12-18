# Empirical cross-frame dose weighting and cubic local warping (Wave 2B, 2026-12-18)

## Result

- **`--local_interp cubic` helps.** On the 24 RELION tutorial movies it raised particle SSNR in the 8–3 Å band by **1.9 % ± 0.2 %** (rho = 1.0194, delete-one-movie jackknife SE 0.0022). The gain grows with resolution, from +0.4 % at 8 Å to +4–6 % at 3.2–4 Å. Corrected FSC is higher at every probe (+0.005 at 4.0 Å, +0.008 at 3.0 Å; 2.4–4.3 SE each). d143 is unchanged at the shell quantum. GPU wall time does not change measurably (+0.7 ms/movie mean over 72 paired movies). This settles issue #9 in favour of cubic.
- **`--empirical_dw` hurts.** It cut particle SSNR to **rho = 0.81 ± 0.05**. FSC at 3.5 Å fell by 0.20 and d143 moved from 3.124 Å to 3.389 Å. The pooled dataset fit behaves the same (rho = 0.82 ± 0.04). The loss is large in every band below 5 Å (SSNR ratio 0.41 at 3.7–3.4 Å).
- **Why it hurts:** on this K2 data, the cross-frame power that the estimator (and Track B's transfer measurement) relies on is dominated at high frequency by **detector fixed-pattern noise**. It is not specimen signal. Without alignment, the cross-frame power at 5–3 Å is 1.6–2.9× its aligned value (movies 00022 and 00035). Late frames move little relative to each other, so the pattern stays coherent among them, which looks like "slower decay than Grant–Grigorieff". The method behaves as designed on synthetic data that has no fixed pattern.
- **Defaults are unchanged.** With neither option, the micrograph payloads and motion STAR files are bit-identical to `v0.1.0-rc2` on 24/24 movies.

**Recommendation:** keep `--local_interp cubic` as an opt-in, and consider it as a future default. Do not use `--empirical_dw` on real data in its current form; its help text says so. A reference-free estimator needs a fixed-pattern correction first (see Next steps).

## What was built

| Option | CPU | CUDA |
|---|---|---|
| `--local_interp bilinear\|cubic` (default bilinear) | Keys a = −0.5 cubic in all four `realSpaceInterpolation*` warps (`src/local_interp.h`), double source coordinates | `interpolateAndAccumulatePolynomialCubicKernel`, double coefficients and coordinates, same border branch |
| `--empirical_dw` | `empdw::accumulateCrossPower`, `fitShellStats`, `applyWeights` (`src/empirical_dose.{h,cpp}`) | deterministic warp-per-row cross-power kernel; double-precision weight kernels in the resident DW path |
| `--empirical_dw_pool <glob>` | pools `*_empdw.star` statistics from a first pass and applies one fit to every movie | same |
| `--empirical_dw_lowres <Å>` (default 30) | low-resolution limit of the fit | same |

**Cubic warp.** Only interior pixels change. Border pixels keep the existing bilinear validity test and its nearest-pixel fallback, and the two outer taps are clamped per axis. With only global motion there is no real-space warp, so the option has no effect.

**Empirical DW model.** For aligned Fourier frames, the estimator uses

`C_f(shell) = Σ Re[F_f · conj(R − F_f)]`

This needs one extra pass over `Fframes` and contains no self-noise term. Its expectation is `P(shell) a_f (A − a_f)`. The per-frame transfer is modelled relative to Grant–Grigorieff:

`a_f(k) = GG_f(k) · exp(lns_f) · exp(−dB_f k²/4)`

so `(0, 0)` reproduces the existing weights exactly. Fitting details:
- `P(shell)` absorbs the CTF and the specimen power. It is profiled out by variable projection, so no reference is needed.
- The fit is Levenberg–Marquardt weighted least squares. The per-shell variance is estimated from the same pass (`Σ c²`).
- Empirical-Bayes Gaussian shrinkage toward GG uses prior widths `(τ_lns, τ_dB)` chosen by maximising the marginal likelihood `θ̂ ~ N(0, D(τ) + Σ)` with the full sampling covariance.
- Weights are `a_f` normalised by `sqrt(Σ a_f²)`, the existing noise-whitening contract.
- Each movie writes `<micrograph>_empdw.star` with per-frame `lns`, `dB`, SEs, weights at 8/4/3 Å next to the GG weights, and the per-shell statistics. The movie log prints the same table.
- If the fit fails (fewer than two frames or fewer than 8 usable shells), the movie gets exact GG weights and a logged reason.
- The CPU statistics are independent of `--j`. The CUDA statistics use no floating-point atomics and are run-to-run bit-identical.

## Verification

Source: branch `feat/empirical-dw-and-cubic-warp-20261218`. Hardware: `4GPUs`, GPU 1 (A100 80GB, UUID `GPU-cd5b9f86…`), CPUs 24–47, CUDA 12.8, g++ 13.3, Release, sm_80. Provenance and binary hashes are in `evidence/provenance.txt`.

| Check | Result |
|---|---|
| Full CTest, CPU + CUDA, 153 tests (at `9981bd4`, `fb1f5c0` and the report head `ff941e0`) | 152 passed, 1 skipped (`CompressedMrcStatus_bz2`, environment), 0 failed |
| `LocalInterpCubic` (new) | cubic reproduces a quadratic to 3e-6 where bilinear errs 6.5e-3, in both the DW and unweighted warps; default warp equals a double bilinear oracle bit for bit; half-pixel transfer at 0.25 cyc/px is 0.884 (cubic) vs 0.707 (bilinear) |
| `EmpiricalDose` (new) | exact-GG synthetic data loses 0.18 % SSNR; the unshrunk control loses 0.64 % and fails the 0.25 % bound. Blurred-early-frame data recovers dB(1)−dB(24) within 2 % and gains +51/+88/+164 % SSNR at 4/3.5/3 Å. Statistics are identical for 1 and 4 threads, the STAR file round-trips, pooling shrinks SE by 0.72×, and identity weights equal `doseWeighting` to 1.7e-7 relative |
| `CudaEmpiricalCubic` (new, A100) | cubic warp CUDA − CPU = **0** (bit-identical); empirical DW + cubic reconstruction CUDA vs CPU max 2.8e-7 relative (control with GG weights on device: 0.43); device statistics vs CPU 3e-15 and bit-identical across runs |
| v1 default vs rc2 (`trackB/build-rc2`, same flags) | 24/24 micrograph payloads and motion STARs identical with the experiment binary, the `fb1f5c0` binary and the `ff941e0` binary |
| End-to-end CPU vs CUDA, movies 00022 and 00035 | fitted dB identical to 0.01 Å²; product relRMS 1.0e-4 / 2.2e-4 with cubic + empirical, vs 1.0e-4 / 0.9e-4 for defaults (the existing local-alignment divergence) |
| Experiment binary (`29b16e6`) vs final fit code (parallel Jacobian, LM tolerance) | empirical products differ ≤ 2.8e-5 relative; fitted parameters ≤ 5e-4 SE |

For reference, with the strongly local polynomial model in `CudaEmpiricalCubic`, the existing *bilinear* CPU and CUDA warps differ by up to 0.75 % of the image maximum. That comes from the float-coordinate bilinear kernel, which this branch does not change. The cubic kernel removes that difference.

## Synthetic controls through `motioncorr` (GPU)

2048² Poisson counting movies, 24 frames, 1 e/px/frame, known drift, global alignment only (`synth_movies.py`, `synth_eval.py`). SSNR is measured against the known truth, and each value is the ratio of the empirical-DW micrograph to the GG micrograph:

| Condition (2 seeds) | 20–8 Å | 8–5 Å | 5–4 Å | 4–3 Å | 3–2.5 Å | 2.5–2 Å |
|---|---|---|---|---|---|---|
| exact GG damage (negative control) | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 0.9999 |
| frames 1–4 blurred, B = 80 Å² (positive control) | 1.004 | 1.049 | 1.23 | 1.62 | 2.46 | 3.27 |

## Real data: RELION 5.0 reconstruction with matched particles

Each arm is one `motioncorr` process for the 24 tutorial movies on GPU 1 with `--dose_per_frame 1.277 --patch_x 5 --patch_y 5 --bfactor 150` plus the arm flags. Downstream steps follow the Issue 61 design exactly:
- One RELION project per arm; only the micrograph symlinks differ.
- CTFFIND 4.1 (`i61_stageA.sh` settings).
- Re-extraction of the same 4452 particles with the tutorial CTF and poses.
- `relion_reconstruct --ctf --sym D2 --pad 2` for each half-set.
- `relion_postprocess --auto_bfac` with the tutorial mask and MTF.
- Endpoints and jackknife as in `i61_analyse_B.py`: held22 (excludes 00021 and 00046) is primary, with a delete-one-movie jackknife over those 22 movies.

Held22 point values (absolute FSC jackknife SE is about 0.02):

| Arm | d143 (Å) | B (Å²) | FSC 4.0 | FSC 3.5 | FSC 3.2 | FSC 3.0 |
|---|---|---|---|---|---|---|
| baseline (rc2 defaults) | 3.124 | −28.2 | 0.704 | 0.395 | 0.176 | 0.105 |
| cubic | 3.124 | −25.8 | 0.709 | 0.400 | 0.183 | 0.113 |
| emp | 3.389 | −46.4 | 0.585 | 0.197 | 0.078 | 0.011 |
| emp_pool | 3.389 | −46.5 | 0.591 | 0.201 | 0.081 | 0.014 |
| cubic + emp | 3.389 | −39.4 | 0.582 | 0.192 | 0.080 | 0.010 |
| cubic + emp_pool | 3.389 | −39.2 | 0.588 | 0.196 | 0.082 | 0.012 |

Paired differences against baseline (held22 value ± jackknife SE):

| Arm | rho (8–3 Å) | Δd143 (Å) | ΔB (Å²) | ΔFSC 4.0 | ΔFSC 3.5 | ΔFSC 3.2 | ΔFSC 3.0 |
|---|---|---|---|---|---|---|---|
| cubic | **1.0194 ± 0.0022** | 0.000 ± 0.069 | +2.4 ± 8.4 | +0.0047 ± 0.0011 | +0.0050 ± 0.0021 | +0.0073 ± 0.0028 | +0.0081 ± 0.0030 |
| emp | 0.812 ± 0.046 | +0.266 ± 0.105 | −18.2 ± 17.8 | −0.119 ± 0.012 | −0.198 ± 0.026 | −0.098 ± 0.031 | −0.095 ± 0.027 |
| emp_pool | 0.822 ± 0.039 | +0.266 ± 0.082 | −18.3 ± 21.4 | −0.113 ± 0.010 | −0.193 ± 0.025 | −0.095 ± 0.031 | −0.092 ± 0.029 |
| cubic + emp | 0.804 ± 0.047 | +0.266 ± 0.127 | −11.2 ± 29.0 | −0.122 ± 0.012 | −0.203 ± 0.027 | −0.096 ± 0.032 | −0.095 ± 0.027 |
| cubic + emp_pool | 0.815 ± 0.041 | +0.266 ± 0.111 | −11.0 ± 17.1 | −0.116 ± 0.011 | −0.198 ± 0.025 | −0.094 ± 0.031 | −0.093 ± 0.029 |

Median per-shell SSNR ratio against baseline, held22:

| Band (Å) | 30–15 | 15–10 | 10–8 | 8–6 | 6–5 | 5–4.5 | 4.5–4 | 4–3.7 | 3.7–3.4 | 3.4–3.2 |
|---|---|---|---|---|---|---|---|---|---|---|
| cubic | 0.996 | 1.005 | 1.002 | 1.004 | 1.011 | 1.015 | 1.022 | 1.037 | 1.023 | 1.063 |
| emp | 0.992 | 0.975 | 0.945 | 0.932 | 0.907 | 0.861 | 0.721 | 0.519 | 0.406 | 0.421 |

All24 d143 is 3.218 Å for baseline and cubic and 3.389 Å for every empirical arm. The FSC = 0.143 resolution is quantised to 0.03–0.27 Å steps near these values, so rho and FSC at fixed resolutions are the primary endpoints.

**CTFFIND 4.1, 24 movies, paired against baseline.**
- Baseline: mean fit resolution 3.517 Å, mean figure of merit 0.1819.
- Cubic: no material change (Δresolution −0.015 ± 0.010 Å, ΔFoM −0.0002 ± 0.0001).
- Empirical arms: FoM rises by +0.021 to +0.025 (better on 23–24/24 movies, SE 0.0015) and resolution moves by −0.05 to −0.07 ± 0.04 Å.
- So CTFFIND rewards the empirical weights while particle SSNR falls. Thon-ring fitting is not evidence of particle signal, and fixed-pattern power is coherent in the power spectrum too.

**Fitted weights, per-movie fits, 24 movies.**
- The GG model is strongly rejected: median χ²/dof is 2.64 for GG and 1.08 for the fit. Median `τ_dB` is 61 Å².
- The fit moves frame 1 to dB ≈ +145 Å² and frames 20–24 to about −75 Å² (pooled fit).
- At 4 Å this changes frame 1's normalised weight from 0.51 (GG) to 0.10, and frame 24's from 0.016 to 0.10. This is the same pattern Track B reported (early frames weak, late frames decaying slowly). The 3D result shows that this pattern does not describe particle signal.

## Why the reference-free estimator fails here

`fixed_pattern_diag.py` computes `Σ_f C_f` per band for one movie in three geometries:
- **detector:** gain-corrected frames without shifts;
- **aligned:** MotionCorr global shifts applied;
- **scrambled:** large random whole-pixel shifts, which gives the noise floor.

| Band (Å) | 00022 aligned | 00022 detector | 00035 aligned | 00035 detector | scrambled (both) |
|---|---|---|---|---|---|
| 8–5 | 4.9e12 | 11.0e12 | 6.7e12 | 11.4e12 | < 0.9e12 |
| 5–4 | 4.3e12 | 9.8e12 | 4.5e12 | 9.6e12 | < 0.3e12 |
| 4–3.5 | 4.8e12 | 9.6e12 | 5.2e12 | 8.4e12 | ≈ 0.5e12 |
| 3.5–3 | 2.7e12 | 8.8e12 | 3.1e12 | 8.9e12 | ≈ 0.2e12 |

- In detector coordinates the cross-frame power is larger than after alignment, and it is roughly flat across frames. That is the signature of a pattern fixed to the detector.
- After alignment, the high-frequency cross-power is concentrated in the late frames (00022, 4–3.5 Å: frames 1–4 hold 6e10, frames 21–24 hold 1.3e12). Late frames have small relative displacements, so the pattern stays coherent among them. Early frames move fast and decorrelate it.
- An estimator that treats `C_f` as specimen signal therefore up-weights late frames and down-weights early ones, which is the opposite of what the particles need.
- Caveats on the diagnostic: it does not apply MotionCorr's defect and hot-pixel correction. The gain orientation was chosen as the one that minimises the variance of the frame sum (`flip_y` for both movies).

## Timing (GPU 1, final binary, warm-up plus 3 rotations, 72 paired movies per arm)

| Arm | per-movie median (s) | paired Δ per movie (median / mean, s) | DW reconstruction stage (ms, mean) |
|---|---|---|---|
| baseline | 0.409 | – | 34.5 |
| cubic | 0.404 | −0.004 / +0.001 | 39.5 |
| emp | 0.523 | +0.111 / +0.118 | 42.9 |
| emp_pool | 0.485 | +0.089 / +0.062 | 43.6 |
| cubic + emp | 0.533 | +0.127 / +0.118 | 48.2 |

The cubic kernel adds about 5 ms per movie to the DW stage, which is below the run-to-run noise in movie wall time. The empirical overhead is mostly the per-movie fit and the sidecar write. The pooled mode pays only for the statistics pass and the write. Other agents were using other GPUs on the host during these runs, so the absolute times are indicative. The pairs were interleaved on the same GPU and CPUs.

## Limitations

- One dataset: the 24-movie RELION tutorial, K2 counting, 200 kV. The fixed-pattern contribution depends on the detector and its gain normalisation, so the empirical-DW result may differ on other cameras. The cubic result is a property of the interpolator and should carry over.
- Particle poses are fixed from the tutorial refinement and were not re-refined per arm. rho measures reconstruction SSNR at matched poses.
- The jackknife resamples movies only. d143 is shell-quantised.
- The real-data experiment products were made with the experiment binary (`29b16e6`). The final head differs only in fit speed (parallel Jacobian, LM stop at 1e-10) and the help text. Those products agree to ≤ 2.8e-5 relative.
- Track B's `transfer.json` values at 3.0 Å have SEs of 13–41, so the "8× over-weighted" figure at that resolution has no statistical support.

## Next steps

- Consider making `--local_interp cubic` the default in a later release. That is a numerical-output change, so it needs sign-off.
- If reference-free empirical weighting is pursued, estimate the fixed-pattern cross-power from detector-coordinate statistics, or restrict the fit to frame pairs with large relative displacement, and subtract it. Any such change must be validated on this reconstruction substrate again.

## Files

- `results.json`: all endpoints, jackknife SEs, CTFFIND, fitted weights and timing (`scripts/analyse.py`).
- `evidence/`: synthetic evaluations, fixed-pattern diagnostics, provenance.
- `scripts/`: every command run (`driver.sh`, `driver_downstream.sh`, `post.sh`, …).
- Raw runs, maps and logs: `4GPUs:/mnt/clathrin/alex-research-20261218/wave2B/exp`.
