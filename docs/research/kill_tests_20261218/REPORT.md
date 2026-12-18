# Track B: binomial thinning, day-one kill tests (#4, #6, #9) and CRB audit (#3)

Source: `v0.1.0-rc2` (`031ccc93`), Release CUDA build (sm_80, nvcc 12.8, binary sha256
`b41bedbe…5c66a`), run on 4GPUs GPU1 (A100 80GB, `GPU-cd5b9f86…`) under `taskset -c 24-47`.
Data: the 24 RELION 3.0 tutorial movies (K2, 3838×3710×24, 0.885 Å/px, 200 kV, Cs 1.4 mm,
1.277 e⁻/Å²/frame, `gain.mrc`), with tutorial MotionCorr options (5×5 patches, B 150, dose
weighting) plus `--save_noDW`. Full provenance, input hashes and per-run exit codes are in
`results.json` (`provenance`), which collects every number quoted here; the per-test result
files are in `data/`. Tools are in `tools/research/` (unit tests:
`python3 tools/research/test_research_tools.py`); `run_trackB.sh` lists the commands.

## Summary

| test | verdict | deciding number |
|---|---|---|
| #5 Poisson thinning validity | thinning is exact; K2 noise is **not** white | raw NPS/mean 0.88 at 12 Å, 1.018 at 2 Å; same-frame thinned parts share noise with FRC −0.06 (12 Å) to +0.009 (2 Å) |
| #4 low-rank relaxation | **KILL** | best relaxation (rank 1, quadratic maps) vs cubic: +0.004 ± 0.006 px² held-out MSE (no gain); rank ≤ 2 holds 95% of signal energy |
| #6 defocus drift Δz(t) | **KILL** | Δz(frames 21–24) − Δz(1–5) = −17 ± 9 Å (n = 24); 2σ bound on \|Δz\| is 36 Å < 100 Å |
| #9 bilinear vs exact local warp | **UNRESOLVED** at 3–2.5 Å; not killed | measured gain +1.7 ± 0.5% at 4 Å (predicted 0.5%); predicted 2.2% at 3 Å, 5.6% at 2.5 Å, 20% at 2 Å, but micrograph-level SSNR there is ≈ 0 |
| #3 CRB efficiency | η = 0.06–0.17 | rc2 field MSE is 6–16× the model-matched CRB; refitting the same polynomial with a per-patch offset nuisance removes about half of the MSE |
| #2 blur-aware weighting (calc.) | not worth it on this data | first-frame speed median 0.57 px/frame; predicted SSNR gain 0.09% at 3 Å, 0.43% at 2 Å |

Two findings outside the requested verdicts matter for the next steps:

1. **rc2's local fit carries a per-patch constant error.** Each patch trajectory is anchored
   to the patch's own first frame (`alignPatch` pins it to 0 and the stored shifts subtract the
   frame-0 extrapolation), so that frame's alignment error is added to every frame of the patch. In the half-split data 72% of the patch-shift noise is this constant (lag
   correlation 0.70 at lags 1–20). The polynomial has no z⁰ term and absorbs it as motion.
   Fitting a free per-patch constant and dropping it (no other change) lowers field MSE 3.0× on
   `km_local_realscale`, 2.0–2.2× on the 40-frame census, 1.5× on `km_local_noisy`, has no
   effect on the noise-free `km_local_hisnr` (0.00655 → 0.00653 px²), and lowers held-out
   prediction error on real movies by 0.237 ± 0.046 px² (21 of 24 movies). The anchoring is
   RELION-inherited (patch-shift bookkeeping before the polynomial fit in
   `motioncorr_runner.cpp`), so this is reported for a decision, not fixed here.
2. **Thinned halves of K2 data cannot be scored same-frame at high resolution.** The detector
   NPS is not flat, so B and C thinned from the same frame share a noise term
   (Cov = p_B p_C (Var c − E c)). Pooled same-frame FRC(B, C) at 2 Å is +0.0041, all of it noise;
   cross-frame pairing gives −0.0002. Every SSNR number below uses cross-frame pairs
   (B odd 4-frame groups × C even groups, and the reverse).

## 1. Thinning tool and Poisson validity audit (#5)

`thin_movie.py split` splits raw counts before gain correction by sequential conditional
binomials (2-way `Bin(c, ½)`; 3-way multinomial ⅓, ⅓, ⅓). Parts sum exactly to the input
(asserted per movie), streams are reproducible per (seed, movie, frame), and the output is a
Deflate TIFF with the input's row order, so MotionCorr reads it exactly like the original.
Seeds: 3-way 20261218, 2-way 20261219.

The Python re-application of the rc2 field (`render_aligned.py`, global Fourier shift + ported
bilinear local warp) reproduces MotionCorr's own `_noDW` sum for movie 00021 with relRMSE
0.00216 (corr 0.9999977); the same render with rows flipped gives 1.416. That is the basis for
applying θ_A to parts B and C.

`thin_movie.py audit`, 24 movies, raw counts (hot/dead pixels excluded):

| quantity | mean (sd) over movies | Poisson |
|---|---|---|
| counts/pixel/frame | 1.104 (0.050) | – |
| temporal Fano, adjacent-frame differences | 0.9889 (0.0015) | 1 |
| nearest-neighbour correlation of differences, x / y | −0.0126 / −0.0126 | 0 |
| A − B: Var / E c (2-way split, single frame) | 1.00002 (0.00008) | 1 by construction |
| gain-normalised gA − gB: Var / E[g² c] | 1.00001 (0.00008) | 1 by construction |
| gain-normalised gA − gB: Var / E[g c] (Fano) | 1.0048 | gain spread, not detector |

`Var(A − B | c) = c` holds for any count distribution, so the A − B rows (and the flat A − B
NPS, 1.005 everywhere, the 0.5% offset being the hot-pixel mask in the normalisation) check the
implementation, not Poisson statistics. The discriminating quantities are the raw NPS and the
A/B noise cross-spectrum:

| resolution | 20 Å | 12 Å | 6 Å | 4 Å | 3 Å | 2.5 Å | 2 Å |
|---|---|---|---|---|---|---|---|
| raw NPS / mean | 0.891 | 0.881 | 0.908 | 0.966 | 0.993 | 1.009 | 1.018 |
| A/B cross / mean, measured | −0.029 | −0.031 | −0.024 | −0.010 | −0.003 | +0.001 | +0.003 |
| A/B cross / mean, predicted (NPS/μ − 1)/4 | −0.027 | −0.030 | −0.023 | −0.008 | −0.002 | +0.002 | +0.005 |
| implied noise-only FRC of 2-way halves | −0.058 | −0.063 | −0.049 | −0.017 | −0.003 | +0.005 | +0.009 |

Measured and predicted cross-spectra agree to 0.0013 rms (correlation 0.99995). The per-pixel
count histogram matches a Poisson pmf of the same mean to < 0.6% for 0–4 counts (99.4% of
pixels) and is 1–4% low for 5–7 counts. The deficit at 6–20 Å
(sub-Poisson, consistent with coincidence loss at low spatial frequency) and the excess
near Nyquist are what correlate thinned parts. The K2 data satisfy the thinning assumption well
enough for alignment (A vs B), but not for FRC between same-frame parts once signal FRC falls
below about 0.01, which on these micrographs is everything finer than 6 Å.

### Per-frame-group transfer from thinned parts

`score_thinned_frc.py transfer`: B in six 4-frame groups and C, both rendered with θ_A (bilinear),
cross-spectrum of B_g with C minus its own group g, pooled over 24 movies, leave-one-movie-out
jackknife. The Grant–Grigorieff curve is MotionCorr's (exposure after frame, ÷0.8 at 200 kV),
with the same leave-one-group-out normalisation applied to the prediction.

Relative to group 2 (frames 5–8):

| band | frames 1–4 | 9–12 | 13–16 | 17–20 | 21–24 | fitted Nc (GG) e⁻/Å² |
|---|---|---|---|---|---|---|
| 20 Å measured | 0.94 ± 0.02 | 1.03 ± 0.02 | 0.98 ± 0.02 | 0.92 ± 0.02 | 0.81 ± 0.03 | 79 (39) |
| 20 Å GG | 1.06 | 0.94 | 0.88 | 0.82 | 0.77 | |
| 8 Å measured | 0.65 ± 0.07 | 1.03 ± 0.07 | 1.08 ± 0.07 | 0.80 ± 0.08 | 0.61 ± 0.08 | 38 (10.6) |
| 8 Å GG | 1.21 | 0.80 | 0.62 | 0.48 | 0.36 | |
| 5 Å measured | 0.65 ± 0.07 | 0.93 ± 0.07 | 0.86 ± 0.07 | 0.71 ± 0.08 | 0.43 ± 0.06 | 17 (6.4) |
| 5 Å GG | 1.29 | 0.69 | 0.45 | 0.28 | 0.17 | |
| 3.5 Å measured | 0.41 ± 0.09 | 0.79 ± 0.08 | 0.70 ± 0.13 | 0.68 ± 0.09 | 0.38 ± 0.08 | 13 (4.8) |

The fitted critical exposure uses groups 2–6; including group 1 drives every fit to the grid
edge. At 3 Å the jackknife errors exceed the values (not measurable at micrograph level). Two
departures from the model the dose weighting assumes:

* frames 1–4 carry 27–59% less signal than frames 5–8 at 3.5–8 Å, and 6% less even at 20 Å,
  where GG predicts 6–30% more. Intra-frame blur from the measured motion accounts for < 1% at
  8 Å (§5), so the loss is not explained by frame-averaged motion. Candidate causes are
  sub-frame motion, early-frame misregistration by the field (the per-patch offset above is
  largest relative to the true motion at early frames), and early specimen change; this data
  set does not separate them.
* after frame 4, signal decays 2–4× more slowly than GG predicts. This is micrograph-level
  signal (protein, ice and support together), not the protein-only signal GG was fitted to, so
  it does not by itself show that MotionCorr's weights are wrong. It does show that the
  measured per-group transfer on real data is available for an empirical weighting test.

## 2. Kill test #4: low-rank relaxation of the local field

`killtest_lowrank_svd.py`: patch-shift tables (25 patches × 24 frames × 2) from rc2 runs on the
full movies and on both 2-way halves of all 24 movies; patch mean removed per frame.

Signal structure (noise-unbiased, from the half cross-covariance):

* rank 1 / 2 / 3 carry 58% / 95% / 98% of the signal energy (cross-validated, median over
  movies; 10th percentile 43% / 86% / 95%). The raw full-dose SVD gives 59% / 85% / 88%, with
  noise 63% of its energy. The local field is effectively rank 2.
* the field is noise-dominated per patch and frame: signal/noise per entry at half dose 0.46;
  half-difference rms 2.3 px per axis per patch-frame, roughly Gaussian (median-based 2.1 px).
* temporal shape: the pooled noise-unbiased deformation energy rises steadily over all 24
  frames (rms 0.70 / 1.52 / 2.47 px at frames 5 / 12 / 24, ∝ z^0.64). It neither saturates
  early, as a short-τ relaxation would, nor reverses. Per-movie eigenvector monotonicity
  (median index 0.48) and per-frame velocity energies are noise-limited and not used.

Held-out prediction (fit one half, score on the other, both directions; px² per entry; mean
over 24 movies; the half noise floor is about 2.78):

| model | params/axis | MSE | Δ vs cubic (± SE) | movies better than cubic |
|---|---|---|---|---|
| predict zero | 0 | 4.141 | +0.743 ± 0.116 | 3 |
| rc2 polynomial from the STAR | 15 | 3.400 | +0.001 ± 0.001 | 10 |
| cubic refit (same model) | 15 | 3.398 | 0 | – |
| relaxation rank 1, quadratic maps | 5 + τ | 3.403 | +0.004 ± 0.006 | 12 |
| relaxation rank 2, quadratic maps | 10 + 2τ | 3.409 | +0.010 ± 0.004 | 9 |
| relaxation rank 1, free per-patch maps | 25 + τ | 4.820 | +1.421 ± 0.160 | 0 |
| SVD rank 2 (nonparametric) | – | 4.875 | +1.476 ± 0.160 | 0 |
| cubic + per-patch offset nuisance | 15 (+25) | 3.161 | −0.237 ± 0.046 | 21 |
| relaxation rank 1 quadratic + offset nuisance | 5 + τ (+25) | 3.184 | −0.215 ± 0.045 | 21 |

Per-patch models fail because the per-patch noise is mostly a constant offset that they fit as
signal. The rank-2 and rank-3 offset variants are numerically unstable (near-collinear τ pairs)
and are listed only in `results.json`. Best-fit rank-1 τ: median 7 frames (10–90%: 3–11).

**Verdict: KILL.** A rank-1 relaxation with quadratic spatial maps matches the cubic polynomial
with a third of the parameters, but no relaxation model improves held-out accuracy (pre-declared
criterion: beat cubic by > 2 SE). The improvement that is available comes from the per-patch
offset nuisance, and it applies to the existing polynomial as well.

## 3. Kill test #6: time-resolved defocus

`killtest_defocus_drift.py`: full movies aligned with the rc2 field, unweighted sums of frames
1–5, 6–10, 11–15, 16–20 and 21–24, CTFFIND 4.1.14 (box 512, 30–5 Å, 5000–50000 Å, step 100 Å),
mean defocus (DF1 + DF2)/2. Full-sum defocus range 8100–13000 Å; group fits reached 3–6 Å
(no group excluded by the 8 Å filter).

| group (exposure centre) | 1–5 (3.2) | 6–10 (9.6) | 11–15 (16.0) | 16–20 (22.3) | 21–24 (28.1 e⁻/Å²) |
|---|---|---|---|---|---|
| mean Δz − Δz(1–5), Å | 0 | −11.7 ± 5.6 | −15.8 ± 6.1 | −14.4 ± 6.4 | −17.4 ± 9.1 |
| per-movie sd, Å | – | 28 | 30 | 31 | 45 |

Linear slope −0.60 ± 0.30 Å per e⁻/Å². There is a marginal 10–20 Å decrease after the first
group (t ≈ −2 to −2.6), an order of magnitude below the threshold.

**Verdict: KILL** (pre-declared: kill if |mean| + 2 SE < 100 Å; here 36 Å).

## 4. Kill test #9: bilinear vs exact local warp

`killtest_warp_ssnr.py`: θ_A (rc2 on part A) applied to B and C with three local-warp
interpolators; global shift exact (Fourier) in all arms. `fourier_tiled` uses 128 px sin²
tiles at 64 px hop (partition of unity), each shifted exactly by the field at its centre
(constant-shift accuracy 0.3% rms of signal vs 18.7% for bilinear on band-limited content, unit
test); `spline3` is an interpolating cubic B-spline. Scores use cross-frame pairs, pooled over
24 movies, leave-one-movie-out jackknife.

| band | SSNR, bilinear arm | Fourier-tiled / bilinear | spline / bilinear | predicted (applied field) | predicted (uniform offsets) |
|---|---|---|---|---|---|
| 8 Å | 0.0143 ± 0.0013 | 0.999 ± 0.002 | 0.999 ± 0.002 | 1.0003 | 1.0003 |
| 6 Å | 0.0085 ± 0.0006 | 1.004 ± 0.004 | 1.004 ± 0.004 | 1.0009 | 1.0009 |
| 4 Å | 0.0065 ± 0.0004 | **1.017 ± 0.005** | **1.016 ± 0.005** | 1.0054 | 1.0056 |
| 3 Å | 0.0005 ± 0.0002 | 1.06 ± 0.10 | 1.06 ± 0.09 | 1.022 | 1.023 |
| 2.5 Å | 0.0003 ± 0.0002 | 0.62 ± 0.26 | 0.66 ± 0.22 | 1.056 | 1.063 |
| 2 Å | −0.0001 ± 0.0001 | – | – | 1.199 | 1.249 |

The prediction is SSNR_exact / SSNR_bilinear from the fractional source offsets of the field
actually applied (per pixel on a 64 px grid, per frame), ring-averaged; with uniform offsets it
reduces to sinc⁴(k) / (⅔ + ⅓ cos 2πk) per axis. The two give nearly the same numbers because
the local residual sweeps through whole pixels over 24 frames.

* At 4 Å, the only band with a resolved ratio and a real gain, both exact-type interpolators
  agree with each other and beat bilinear by 1.7 ± 0.5%. That is the predicted sign but
  1.2 ± 0.5 points above the predicted 0.5%; the extra loss in the bilinear arm is not
  explained by this model.
* At 3 Å and finer, the cross-frame SSNR of a ⅓-dose 12-frame sum is at most 2.5σ from zero, so
  the ratio is unmeasurable (SE 0.09–0.26).
* Same-frame FRC(B, C), shown for contrast, would have reported −0.012 at 6 Å and +0.0046 at
  2 Å against cross-frame +0.008 and −0.0001: same-frame scoring would have been dominated by
  detector noise.

**Verdict: UNRESOLVED** at 3 / 2.5 Å by the amended rule (ratio SE > 0.05 at both; the original
rule would have read KILL only because nothing can pass at an unmeasurable band). It is not a
kill: the measured 4 Å gain is real, and the prediction from rc2's own field is 2.2% at 3 Å and
20% at 2 Å. Deciding it needs a particle-level SSNR or FSC test (for example the RELION tutorial
refinement for these movies) with bilinear and exact local warps on the same θ.

## 5. Cramér–Rao efficiency audit (#3) and first-frame velocities (#2)

`crb_audit.py` computes the CRB for the estimator class rc2 uses: free global shift per frame
(frame 1 pinned) plus the 15 non-constant terms of the cubic polynomial
({u, u², v, v², uv} × {z, z², z³}) per axis, with the specimen template as an unknown nuisance
profiled out (I = Σ_f B_fᵀ M B_f − (1/N)(Σ B_f)ᵀ M (Σ B_f), M the exact pixel moments of the
Fisher density). The assembly is checked against a brute-force Jacobian (unit test). The CRB is
averaged over the same positions and frames as the measured MSE (frame-1 gauge). MSE is over
noise replicates (known-motion: noise-seed offsets; census: noise seeds 0–2); CPU and CUDA rc2
give the same MSE to 6 digits.

| fixture | reps | CRB px² | rc2 MSE px² | rms (CRB rms) px | η = CRB/MSE | offset-nuisance refit MSE | η after refit |
|---|---|---|---|---|---|---|---|
| `km_local_hisnr` (512², 12 fr, SNR 10) | 1 | 6.3e-6 | 0.00655 | 0.081 (0.0025) | 0.001 | 0.00653 | 0.001 |
| `km_local_noisy` (512², 12 fr, SNR 0.1) | 8 | 0.246 | 1.570 | 1.25 (0.50) | 0.157 | 1.046 | 0.24 |
| `km_local_realscale` (2048², 24 fr, SNR 0.1) | 4 | 0.0107 | 0.0636 | 0.252 (0.103) | 0.168 | 0.0213 | 0.50 |
| census dose 0.5 (4096², 40 fr) | 3 | 0.00967 | 0.1544 | 0.393 (0.098) | 0.063 | 0.0733 | 0.13 |
| census dose 1 | 3 | 0.00483 | 0.0736 | 0.271 (0.070) | 0.066 | 0.0395 | 0.12 |
| census dose 4 | 3 | 0.00121 | 0.0174 | 0.132 (0.035) | 0.069 | 0.0078 | 0.16 |

* Efficiency does not depend on dose (census η 0.063–0.069 over an 8× dose range): rc2's error
  scales like the bound, so the loss is structural, not a low-SNR breakdown.
* The variance part dominates (census dose 1: variance 0.073 of 0.074 px²; `km_local_noisy`
  bias² 0.29 of 1.57). `km_local_hisnr` shows a separate deterministic floor of 0.08 px rms.
* The per-patch offset nuisance alone recovers a factor 1.5–3. The remaining gap (η ≤ 0.5 after
  refit) is consistent with the B-factor 150 band limit and with patch-wise estimation that
  ignores cross-patch template sharing; this audit does not apportion it further.
* Not knowing the template costs a factor of about 3 in the bound on these fixtures
  (`km_local_noisy`: 0.246 vs 0.079 px² with a known template).

### First-frame velocities and the predicted gain of #2 (calculated)

From the full-dose rc2 fields of the 24 movies (v₁ = d₂ − d₁, central differences after that):

| px/frame | frame 1 | frame 2 | frame 3 | frames 4–24 |
|---|---|---|---|---|
| global, median (p10–p90, max) | 0.57 (0.25–1.12, 1.68) | 0.57 (0.19–1.14, 1.77) | 0.91 (0.65–1.05, 1.58) | 0.59 |
| local, 5×5 grid, median (max) | 0.59 (2.30) | 0.57 (2.33) | 0.91 (2.04) | 0.60 |

These movies show no large initial burst. Ring-SSNR gain of blur-aware weights a_f·sinc(k·v_f)
over rc2's a_f (GG weights, white noise, uniform intra-frame velocity):

| | 8 Å | 4 Å | 3 Å | 2.5 Å | 2 Å |
|---|---|---|---|---|---|
| global velocities | 1.00002 | 1.0003 | 1.0009 | 1.0019 | 1.0043 |
| local velocities | 1.00003 | 1.0004 | 1.0012 | 1.0023 | 1.0053 |
| best single movie (global) | 1.0001 | 1.0020 | 1.0060 | 1.0123 | 1.0295 |

Calculated, not measured. On this data set #2 is not worth implementing: the gain is below
0.5% at 2 Å, and the early-frame signal loss measured in §1 is far larger than motion blur can
produce.

## Limitations

* All SSNR numbers are micrograph-level. At ≤ 3 Å the cross-frame SSNR of a 1/3-dose,
  12-frame sum is consistent with zero, so interpolation effects there need a particle-level
  test (the RELION tutorial project for these movies exists).
* The 2-way halves share a weak negative noise correlation in the alignment band (−0.03 to
  −0.06 FRC), which biases half-split noise estimates in #4 slightly high and the
  cross-covariance signal slightly low.
* The CRB is for unbiased estimators in rc2's model class with Gaussian (known-motion) or
  Poisson (census) noise; the census truth uses −displacement at the output position, which is
  in the model class only to first order.
* Rendering B and C fills hot pixels with the 8-neighbour mean, whereas MotionCorr draws a
  random neighbour; this applies equally to every arm.
* `tools/research` is research code: it is not wired into CTest.
