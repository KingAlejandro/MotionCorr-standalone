[← Back to Research Hub](README.md)

# Beyond-SOTA motion correction for MotionCorr: research memo

**Summary.** I developed 10 approaches and stress-tested each against our code and against movie physics. Three of the starting directions did not survive analysis; they are recorded under Rejected (§R). I recommend prototyping three bets first:

1. **Electron-level data thinning** (#5). This gives reference-free validation and per-movie frame-transfer curves.
2. **Blur-aware, anisotropic, spatially varying frame weighting** (#2). It is cheap, I have not seen it done, and a calculated example gives about 1.5× higher SSNR at 3 Å when early frames move fast.
3. **A likelihood estimator with data-derived Fisher weights and a Cramér–Rao efficiency audit**, using the low-rank relaxation field (#4) as its parameterisation (#3+#4).

Continuous-time EER estimation (#1) is the most novel idea, but it needs #3 to exist first. Three day-one kill tests are worth running before any of this: #4's SVD on STAR files we already have, #6's whole-micrograph defocus time series, and #9's interpolation SSNR measurement.

Caveats on the claims below:
- Novelty claims mean "not known to me as of mid-2026". Do a one-day literature check before committing to any of the top bets.
- All numerical gains below are **calculated** from stated assumptions. None were measured.

---

## 0. What the current code does

| Stage | Current behaviour | Location |
|---|---|---|
| Global/patch shift | Iterative CCF against a leave-one-out reference (`Fref − Fframe`). Fixed B-factor weight, default 150 px². CCF is cropped to ~¼ resolution for B=150. Integer argmax in a ±50 px window, then a **separable 3-point parabola**. Stops at 0.5 px update RMSD, max 5 iterations. Frame 0 is pinned to zero. | `src/motioncorr_runner.cpp:4884-5075`, `:175` |
| Local model | Per-patch shifts on grouped frames, then an **unweighted OLS** fit of 18 coefficients per axis: cubic in frame index × quadratic in space, zero at z=0. No per-patch confidence weights and no outlier rejection. | `:4055-4105`, `src/micrograph_model.cpp:35-51` |
| Sensitivity | Our CPU/CUDA divergence study found that one patch peak near-tie flip moves the fitted field by **7–9 px**. | prior investigation |
| Local warp | One **bilinear** pass per frame. | `:4776-4860` |
| Dose weighting | Fixed Grant–Grigorieff constants A=0.245, B=−1.665, C=2.81. Isotropic. Assumes frames are sharp snapshots. | `:5130-5175` |
| EER | Events are rendered into groups of `--eer_grouping 40` internal frames. Remainder frames are truncated. | `:168`, `:2207`, `:2636` |
| Truth harness | Recovery accuracy is limited by noise and scales with patch area × frames. v2 has analytic forward/inverse maps. Synthetic content must be periodic, and 5-frame fixtures overstate estimator defects. | `docs/known_motion_validation.md`, `docs/motion_diagnostics_v2.md` |

**Information budget (calculated, order of magnitude).** For a shift estimated from N electrons with effective contrast c and alignment band k_eff, the Fisher information is about I ≈ N·c²·(2πk_eff)².

Assume c≈0.05, k_eff≈1/20 Å⁻¹ and 1 e⁻/Å² per frame. Then:
- Whole micrograph (~10⁷ Å²): σ ≈ 0.02 Å per frame.
- One patch of a 5×5 grid: σ ≈ 0.1 Å per frame.
- One EER internal frame (~0.04 e⁻/Å²): σ ≈ 0.1 Å globally and ≈0.5 Å per patch.

Real contrast is probably lower and the reference is noisy, so treat these as optimistic bounds. #3 replaces these assumptions with values measured from each movie's own spectrum. In this regime the global trajectory is resolvable at fine time resolution, while local fields only become identifiable when information is pooled across patches and time.

---

## 1. Continuous-time event likelihood for EER

**Core insight.** Each EER electron is a sample from a Poisson process whose intensity is the specimen image warped by a continuous trajectory. If we estimate the trajectory directly from the events, the 40-frame grouping is no longer imposed and the fast motion right after beam-on becomes measurable.

**Formulation.**
- Events are eᵢ = (rᵢ, tᵢ). The intensity is λ(r,t) = ρ(t)·g(r)·[μ + x(W_θ⁻¹(r,t))].
- Expanding log λ for weak contrast and profiling out the latent image x with a Wiener-type kernel K (whose transform is w(k) ∝ SSNR(k)) gives Φ(θ) = ∫ w(k) [ |Σ_b F_b(k;θ)|² − Σ_b |F_b(k;θ)|² ] dk.
- Here F_b(k;θ) = Σ_{i∈b} exp(−2πi k·W_θ⁻¹(eᵢ)) is a type-1 NUFFT over the events in time block b.
- Subtracting Σ_b|F_b|² removes same-block pairs. This is the event-level version of our `Fref − Fframe`, and it also removes dead-time anti-correlation and fixed-pattern pairs within a block.
- The gradient pushes each event along the gradient of the smoothed density of all *other* warped events: one type-1 plus one type-2 NUFFT per evaluation.
- θ is the global trajectory u_g(t) as a cubic B-spline with dose-adaptive knots (dense below ~3 e⁻/Å², sparse later), plus the low-rank local modes from #4.
- Gauge: fix the dose-weighted centroid at zero instead of frame 0, because the first slice is the noisiest.
- Solver: L-BFGS, coarse-to-fine in k_max from 1/50 to 1/8 Å⁻¹, warm-started from the current frame-based estimate so capture range is inherited.
- **Practical reduction.** Bin events into ~0.1 e⁻/Å² slices in Fourier space, cropped to k ≤ 0.1 cycles/px. That is about 300 slices × 820×411 complex values ≈ 0.8 GB on an A100. At that slice width, time quantization is negligible compared with motion blur. The novelty is the spline-coupled pooled likelihood, not touching every event.

**Why existing methods miss it.** MotionCor2/3, RELION, cryoSPARC and Warp all render EER into fixed fractions first and then estimate one position per fraction. Polishing and Warp/M work on those fractions as well. Event-camera vision uses "contrast maximization" for exactly this problem; I have not seen it applied to cryo-EM electron events.

**Failure modes.**
- Information: local fields at fine time resolution are probably not identifiable, so most of the gain is in the global trajectory and in knowing intra-group blur (which feeds #2).
- ρ(t) is not constant during the blanker transient. It is directly measurable from event counts, which is a useful by-product.
- Hot or dead pixels create detector-frame attractors. They need a temporal exclusion window and a fixed-pattern term (§3).
- Gold-support grids have <1 Å of motion, so there is nothing to gain there.
- Compute for the pure-NUFFT path is roughly 30–90 s per movie, which is acceptable for research only.

**Minimal experiment (≈2 weeks, after #3 exists).**
- Extend the periodic synthetic generator to emit EER-like events: 1000 internal frames × 0.04 e⁻/Å², trajectory u = A(1−e^{−D/τ}) + v_d·t, with A=8 Å and τ ∈ {0.5, 1, 2} e⁻/Å².
- Compare grouping 40, grouping 10, and the continuous estimator.
- **Pass:** ≥2× lower trajectory RMSE for D<4 e⁻/Å² than the best fixed grouping, and ≥15% higher early-dose (D<5) SSNR against truth at 1/3.5 Å⁻¹.
- **Real data:** a public Falcon 4 EER apoferritin set. Make a RELION reconstruction from the **first 5 e⁻/Å² only**, with identical particles and fixed seeds. Pass: ≥0.1 Å better or ≥10 Å² lower B-factor, and the full-dose map no worse.
- **Negative control:** a gold-foil dataset must show no gain. A gain there would indicate bias.

---

## 2. Blur-aware, anisotropic, spatially varying frame combination

**Core insight.** Every frame is the time integral of a moving image, so its transfer function includes the Fourier transform of the intra-frame trajectory. Dose weighting assumes sharp frames and gives the *largest* weights to the early frames, which are the most blurred.

**Formulation.**
- Per frame f and local region, the blur transfer is H_f(k) = (1/Δt)∫ exp(−2πi k·(u(t) − ū_f)) dt. For linear motion this is sinc(k·v_f), which is directional and can go negative.
- Model: y_f = H_f·a_f(k)·CTF·S + n_f, where a_f = exp(−D_f/2N_e(k)) and the Poisson noise power is known from the dose.
- Optimal (BLUE/Wiener) weights: w_f(k) = conj(H_f a_f)/σ_f² ÷ Σ_g |H_g a_g|²/σ_g². Add a factor exp(−2π² kᵀΣ_u k) for residual alignment uncertainty (from #7).
- Weights are computed per overlapping tile (~512², 50% overlap, smooth blending) using v_f(r) from the local field.
- Frames moving in different directions fill in each other's sinc zeros, so the combination works as a multi-frame deconvolution.

**Calculated example.** Assume 40 frames at 1 e⁻/Å², k = 1/3 Å⁻¹ (N_e ≈ 4.34 e⁻/Å²), and first-three-frame velocities of 4, 2 and 1 Å/frame.
- The first three frames supply half of the 3 Å SSNR under current weights.
- Frame 1 has H = −0.21, so it actively subtracts signal under the current weights.
- Combined SSNR: current weights 1.54, optimal weights 2.42 (**+56%**), dropping frames 1–3 gives 1.93.
- This scenario assumes early velocities. Our STAR files already contain the first-frame velocity distribution for the 24 tutorial movies, so check that before trusting the number.

**Why existing methods miss it.** MotionCor2/3, RELION and cryoSPARC Patch Motion use fixed isotropic dose weights. Bayesian polishing and cryoSPARC RBMC learn empirical per-frame weights, but those weights are isotropic, global, need a 3D reference, and cannot represent a negative lobe. I am not aware of anyone deriving anisotropic, per-region weights from the trajectory itself.

**Failure modes.**
- v_f within a frame is inferred from neighbouring-frame centroids. For TIFF this is a model assumption, which EER removes.
- Wrong velocities give over-confident weights; mitigate with #7 uncertainty.
- Tiling creates seams in the weight field.
- On gold supports and thick, slow-moving ice the gain is ≈0.
- Downstream benefit is mostly for pipelines without polishing. It still improves CTF fitting and picking micrographs everywhere.

**Minimal experiment (≈1 week).**
- Synthetic: render each frame as the mean of 20 sub-frame warps of the periodic base image with a known trajectory.
- Real: the 24 tutorial movies. Metric: SSNR of thinned-half sums (#5), which needs no reference.
- **Pass:** median +10% SSNR at 3–4 Å, and no movie worse beyond the thinned-half noise.
- Then run a RELION A/B on the existing tutorial substrate with fixed seeds, MPI gold-standard halves and one movie per process. Pass: lower Rosenthal–Henderson B, or ≥0.1 Å better at a fixed particle count.

---

## 3. Likelihood alignment with data-derived Fisher weights and a CRB audit

**Core insight.** The current estimator uses a fixed B-weight, a discrete argmax, a parabola, then an unweighted fit to patch shifts. It may sit far above the Cramér–Rao bound, but nobody has measured how far. Measure that headroom first, then close it with a direct likelihood fit.

**Formulation.**
- Objective: −log p ≈ Σ_f Σ_k |y_f − a_f·T_f(θ)·x|²/σ_f²(k) + log-likelihood of a fixed-pattern term g_det in detector coordinates.
- Profiling out x gives Σ_{f≠g} Σ_k w_fg(k) Re[y_f conj(y_g) · phase_θ]. This is a weighted generalisation of our leave-one-out CCF.
- Weights w(k) ∝ k²·|CTF|²·SSNR(k)·a_f a_g. The signal power comes from the aligned **cross-frame** power spectrum (no noise bias), so CTF zeros are excluded automatically. The noise σ_f² is set by Poisson statistics.
- Fit θ (low-rank field, #4) directly to pixels with Gauss–Newton/LM and analytic gradients. This removes the patch→polynomial two-stage fit, so single-patch flips can no longer move the field. Each patch is weighted by its actual information, which handles empty ice and carbon edges.
- The Hessian gives a covariance (feeds #7). The joint g_det term removes zero-shift attraction by construction.
- **CRB audit:** on each fixture, efficiency η = CRB/MSE, with the CRB computed from the fixture's known image and noise.

**Why existing methods miss it.** Warp already optimises a spline grid by gradient methods. The new parts here are:
- weights derived from the data's own spectrum and Poisson noise model;
- exported covariance;
- the joint detector-frame term;
- reporting efficiency against the bound.

Bayesian polishing is likelihood-based too, but it needs particles and a 3D map.

**Failure modes.**
- The likelihood is non-convex with local minima at large shifts; keep the current CCF stage for capture.
- SSNR estimated from the same data is circular unless taken from thinned halves (#5).
- The headroom may be small. A measured η>0.7 for the current code would be a useful negative result and would deprioritise this branch.

**Minimal experiment (≈1 week).**
- JAX/PyTorch prototype. Compute η for the current estimator on `km_local_noisy`, `km_local_realscale` and the v2 diagnostics. Do not use 5-frame fixtures, which overstate defects.
- **Pass:** current η<0.3 in the low-SNR cases, the prototype reaches η>0.7, and MSE drops ≥2× with no `km_local_hisnr` regression.
- Also test the measured CPU/CUDA near-tie movies: the field must no longer jump by pixels.

---

## 4. Low-rank relaxation-mode motion fields

**Core insight.** Beam-induced motion in a hole is probably a few spatial patterns (dome, drift, edge relaxation), each with its own monotone time course. The cubic polynomial is already a separable model of this kind, but with a fixed and badly shaped temporal basis {z, z², z³} and a spatial basis limited to quadratics.

**Formulation.**
- u(r,t) = u_g(t) + Σ_{k=1}^{K} φ_k(r)·ψ_k(t), with K ≤ 3.
- ψ_k(D) = Σ_j c_kj (1 − e^{−D/τ_j}) + d_k·t, with τ_j log-spaced in {0.3, 1, 3, 10, 30} e⁻/Å². Sign constraints make the relaxations monotone.
- φ_k are thin-plate splines or low Fourier modes, optionally in hole coordinates. This basis can represent the r³ radial term from #6, which the current model cannot.
- About 50 parameters, compared with 36 for the polynomial and ~1200 per-patch-per-frame values.
- Solver: variable projection / ALS inside #3. Choose K by thinned cross-validation (#5).

**Why existing methods miss it.** MotionCor2/RELION use fixed polynomial time. Warp and cryoSPARC use dense spline grids, which are flexible and therefore noise-hungry. Polishing uses a per-particle GP. No one learns the temporal factors from the data.

**Failure modes.**
- Non-separable events (cracking, ice popping mid-exposure) need higher rank. Use residual maps to flag them.
- Stage oscillation needs a damped-oscillation atom, admitted only if CV supports it.
- Monotonicity may simply be false for some supports.

**Minimal experiment (1–2 days, data already exists).**
- Stack the `local_shift` tables (`micrograph_model.cpp:278-293`) from our 24 tutorial outputs into a matrix of size P × 2F and take its SVD.
- Estimate the noise floor from two thinned-half runs.
- **Pass:** rank-2 captures ≥90% of above-noise variance, temporal factors are monotone in ≥80% of movies, and rank-2 predicts held-out-half patch shifts better than the cubic.
- Run all 24 movies; 00021 is unrepresentative.

---

## 5. Electron-level data thinning for validation and reference-free frame transfer

**Core insight.** Binomial thinning of Poisson counts (c_A ~ Bin(c, ½), c_B = c − c_A) gives two independent movies with **identical motion, damage and CTF**. Odd/even *frame* splits cannot validate motion because the two halves moved differently. Electron-level splits can.

**Formulation.**
- **(a) Model selection.** Use a 3-way split. Fit θ on A, then score FRC(S_B(θ_A), S_C(θ_A)). The noise in B and C is independent of θ_A, so the score is maximised at the true motion with no "Einstein-from-noise" inflation. A 2-way split is biased because A's noise, aligned to a template, correlates with the true signal. Choose patch count, rank K, knots, λ and B with this score, rescaling λ for the ⅓-dose fit.
- **(b) Per-frame transfer.** The cross-FRC of frame group g in half B against the full sum of half C, normalised by FRC(B_all, C_all), estimates |a_g(k)·H_g(k)| reference-free. The shared CTF cancels. This is exactly the weight input #2 needs. Separate damage from blur using anisotropy: blur is directional, damage is isotropic.
- For EER, thinning is exact: assign each event at random.

**Why existing methods miss it.** Polishing and RBMC estimate per-frame weights after 3D refinement. Topaz and cryoCARE use frame splits for denoising, not for motion validation. Statistical data thinning (data fission) is recent and I have not seen it applied to cryo-EM motion.

**Failure modes.**
- K2/K3 counts are not exactly Poisson (coincidence loss, charge sharing). Validate first: the noise power spectrum of A−B should be flat at the expected level, and the Fano factor ≈1.
- Thinning must run on raw integer counts before gain correction. The tutorial TIFFs are integer counts.
- Per-movie FRC at 3 Å is too noisy (σ ≈ 0.012 per 1-px shell), so pool shells and movies across a session. Per-movie estimates are realistic only at 4–8 Å.

**Minimal experiment (≈3 days).**
- Write a thinning tool (TIFF and EER) and run its Poisson validity checks.
- Show that the 3-way score picks the true patch grid and B on known-motion fixtures, with ≥90% correct selections over replicates.
- Estimate a session-level N_e(k) for the 24 tutorial movies and compare it with the Grant–Grigorieff curve and the RELION polishing B-factors from the substrate. Pass: agreement within the polishing estimate's scatter.

---

## 6. Time-resolved defocus from the movie (doming or charging)

**Core insight.** Out-of-plane motion changes local defocus during the exposure. Lateral motion alone cannot identify it, but together with pooled Thon-ring fits it can.

**Formulation.**
- Defocus model: Δz(r,t) = Σ_m α_m(t)·φ_m(r) with piston, two tilts and a dome. Time course from #4's relaxation basis. About 12 parameters.
- Fit by joint CTF likelihood over tile power spectra of frame groups, after motion correction.
- Coupling to lateral motion (calculated): an inextensible dome w₀(1−r²/R²) produces a radial in-plane field u_r ≈ −(2w₀²/R⁴)(r³/3).
  - With w₀ = 500 Å and R = 6000 Å, that is ≈28 Å at the rim.
  - With w₀ = 100 Å, it is ≈1 Å.
- That field is cubic in space and ∝ w₀², so it constrains |w₀|. The CTF fit supplies the sign.
- Impact (calculated, 300 kV): a linear defocus sweep of Δz during exposure attenuates the CTF by |sinc(πλΔzk²/2π)|.
  - Δz = 100 Å: 2% at 3 Å, 10% at 2 Å.
  - Δz = 500 Å: 42% at 3 Å.

**Why existing methods miss it.** All per-particle defocus refinement (RELION, cryoSPARC, M) is static. Motion correction ignores z.

**Failure modes.**
- If the real Δz is below about 100 Å on standard holey carbon, the CTF arm is irrelevant.
- An electrostatic charging lens produces both radial displacement and defocus change, which confounds the interpretation. Doming gives spatially varying Δz; a charging lens gives near-uniform focus.
- When shots are off-centre in the hole, the hole centre is needed (see #8).
- Per-tile, per-group defocus precision (~150–700 Å) is too poor without the low-dimensional model.

**Minimal experiment (1–2 days, kill test).** Fit the whole-micrograph defocus for 5-frame groups across the 24 tutorial movies, then pool for a population trend (expected precision ~50–150 Å per group per movie, reduced by √24). **Kill** the CTF arm if |Δz(end) − Δz(start)| < 100 Å at 2σ. Continue only if a trend appears, then test the dome or radial coupling.

---

## 7. Per-particle motion-uncertainty B-factor map

**Core insight.** Uncertainty in the alignment acts as a Debye–Waller attenuation. Exporting it per position lets refinement and curation weight particles by how well their motion is known.

**Formulation.**
- Displacement covariance: Σ_u(r,f) = J(r,f)·Σ_θ·Jᵀ, where Σ_θ comes from the #3 Hessian **or** empirically from the disagreement between thinned halves (scaled for dose). The empirical route includes estimator failures such as peak flips.
- B_mot(r) = 8π²·Σ_f w_f Σ_u(r,f), which is anisotropic. σ_u = 0.3 Å gives 7 Å²; 0.5 Å gives 20 Å².
- Export as a per-particle B prior or weight, and feed the same quantity into #2.

**Why existing methods miss it.** Every tool outputs a point estimate. cryoSPARC reports motion magnitude and curvature, which are not uncertainty.

**Failure modes.**
- The CRB ignores model misspecification; a wrong model can look confidently precise.
- Must be calibrated by coverage, not by correlation with "a difference from null".

**Minimal experiment (≈4 days, after #3/#5).**
- Synthetic coverage of the 68% and 95% ellipses within ±5 points.
- Real data: Spearman ρ > 0.3 between B_mot at particle positions and polishing's per-particle motion residual.
- Fixed-seed refinement A/B with B_mot weights.

---

## 8. Grid-geometry-conditioned hierarchical priors

**Core insight.** Movies from the same hole and grid square share stage drift, hole-relative geometry and pre-irradiation history. Today every movie is solved alone.

**Formulation.**
- θ_movie ~ N(μ(geom), Σ_pop).
- μ depends on the offset from the hole centre (in hole radii), shot index within the hole, an ice-thickness proxy, and time since the last stage move. All come from EPU XML.
- Used as the prior in #3 for low-contrast movies.

**Why existing methods miss it.** All tools process movies independently. Polishing pools only scalar hyperparameters, with no geometry.

**Failure modes.**
- Needs EPU metadata; the tutorial set probably lacks it.
- Stage drift and beam-induced motion are collinear within a movie, so they separate only across movies.
- On gold supports there is no signal.

**Minimal experiment (2–3 days).** On a multi-shot-per-hole public dataset, test three things:
- circular correlation between early-motion direction and the direction to the hole centre;
- whether shot order affects early motion amplitude (pre-irradiation);
- whether drift is correlated between consecutive shots.

**Kill** if |ρ| < 0.1 for all three.

---

## 9. Exact warping instead of bilinear

**Core insight.** The local warp is a single bilinear pass. Its mean signal transfer is sinc²(k), which looks like ≈10 Å² of B-factor at 0.885 Å/px. That figure overstates the harm because noise is filtered too. The quantity that matters is the SSNR factor sinc⁴/E|T|², with E|T|² = ⅔ + ⅓cos 2πk (calculated). It costs **~3% at 3 Å, ~29% at 2 Å and ~51% at Nyquist**, and about four times less for super-resolution data.

**Formulation.** Replace the bilinear pass with either per-tile Fourier phase ramps (exact within a tile) or a type-1 NUFFT histogram of warped coordinates. For EER, histogram the warped event positions directly, with no interpolation at all.

**Novelty.** Low; this is engineering. Polishing re-extraction already avoids it downstream.

**Failure modes.** Seams at tile edges. NUFFT memory at 8K/16K.

**Minimal experiment (1 day).** Thinned-half SSNR of bilinear versus tiled Fourier-exact warping on the tutorial movies. Pass at ≤2.5 Å: the measured loss matches the calculated one. Adopt it if the high-resolution gain is ≥10%.

---

## 10. Amortized learned posterior as an initializer, never as the final estimator

**Core insight.** A network trained on physics simulations (plate and relaxation modes, drift, realistic contrast) maps coarse correlation volumes to a posterior over #4's modes. It speeds up capture and supplies a prior for hard movies.

**Formulation.** RAFT-style correlation volume → posterior over modes, trained with simulation-based calibration. The output initialises #3's likelihood, which remains the estimator.

**Why it ranks low.** A learned or denoised **template** cannot help much: with N frames, template noise inflates the shift variance by only a factor of (1 + 1/(N−1)), ≈4% at N=24. The useful information is in each frame's own counts. That leaves the motion prior as the only lever, and #4/#8 provide it with fewer parameters and no domain shift.

**Failure modes.** The simulator differs from real data. A prior that dominates can produce motion that is not there; #5's held-out score is the guard.

**Experiment.** Do only after #3/#4. Pass: same final η, ≥3× faster convergence, zero degradations on held-out real movies.

---

## R. Rejected or reframed starting directions

- **"Use CTF sign flips as signal in alignment."** Frame-to-frame cross-spectra carry |CTF|² ≥ 0, so there are no sign flips to exploit. The valid part, removing weight from near-zero bands, is part of #3's weights. Sign flips appear only if defocus changes between frames (#6).
- **"Predict defocus from lateral motion via Kirchhoff–Love."** Lateral motion depends on w², and isotropic in-plane expansion confounds it. It works only jointly with Thon rings (#6).
- **Coded exposure / flutter-shutter beam blanking.** EER timestamps already provide a digital shutter.

---

## Portfolio ranking (1–5 scales; Feasibility means within 2 weeks)

| # | Approach | Impact | Feasibility | Novelty | I×F×N |
|---|---|---|---|---|---|
| 2 | Blur-aware anisotropic weighting | 4 | 5 | 4 | **80** |
| 5 | Electron-level thinning (validation, transfer) | 4 | 5 | 4 | **80** |
| 4 | Low-rank relaxation fields | 3 | 5 | 4 | 60 |
| 3 | Likelihood + Fisher weights + CRB audit | 4 | 4 | 3 | 48 |
| 7 | Motion-uncertainty B map | 3 | 4 | 4 | 48 |
| 6 | Time-resolved defocus | 3 | 3 | 5 | 45 (kill test first) |
| 1 | Continuous-time EER likelihood | 4 | 2 | 5 | 40 (phase 2) |
| 8 | Grid-geometry priors | 2 | 3 | 4 | 24 |
| 10 | Amortized learned prior | 2 | 2 | 3 | 12 |
| 9 | Exact warping | 2 (3 at ≤2 Å) | 5 | 1 | 10 (1-day check) |

### Top 3 bets

1. **#5 thinning.** Build it first because it gives every other idea a reference-free real-data metric and provides #2's empirical transfer.
2. **#2 blur-aware weighting.** Highest expected gain per unit of effort, and it needs no new estimator.
3. **#3 + #4: likelihood with low-rank fields and the CRB audit.** The audit measures the remaining headroom before we build more. If η is already high, this branch stops; if it is low, it becomes the base for #1.

### Two-week plan

- **Days 1–2:** day-one kill tests (#4 SVD, #6 defocus series, #9 SSNR) and the thinning tool with its Poisson validity checks.
- **Days 3–5:** CRB audit of the current estimator.
- **Week 2:** #2 prototype on the 24 movies with thinned-half SSNR, then the RELION A/B with fixed seeds and MPI halves.

Every real-data claim needs:
- all 24 movies;
- a gold-support or zero-motion negative control;
- the source revision and commands recorded per the evidence rules in CLAUDE.md.

---

[← Back to Research Hub](README.md)
