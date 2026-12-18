[← Back to Research Hub](README.md)

# MotionCorr (v0.1.0-rc2): first-principles critique and clean-sheet blueprint

**Scope and basis.** This was a read-only review of `main` @ `031ccc93`: I read the code and issues #238/#253/#257/#259/#262–#266/#268/#279/#280 and PRs #284–#294. I ran no binaries and no native jobs. Each claim is marked **[measured]** (cites repo evidence), **[code]** (read directly from source) or **[inferred]** (my derivation, unmeasured). Line numbers refer to `src/motioncorr_runner.cpp` unless another file is named.

**Headline.** The RELION/MotionCor2 estimator here is a fixed-point heuristic, not the optimum of any stated objective. Most of the S1 saga follows from that. Its pieces are a leave-one-out CCF, a Gaussian weight in pixel units, an integer argmax with a separable 3-point parabola, an undamped Jacobi update with frame-0 gauge, independent patches, and an unweighted monomial fit.

The S1 saga is the CPU/CUDA divergence work: near-ties, the float pedestal, non-Hermitian inputs. With no stated objective there is no reference to be "close to", so arithmetic noise picks among near-equivalent answers.

The project's own evidence ranks the levers clearly:
- **Fixing the gauge** (B2, per-patch nuisance constant) took the census from 22/80 to **68/80** in-model passes.
- **Fixing the weight geometry** (full-width weight, FW) reached **41/80**, and noisy K267 went from 1.65 to 1.10 Å.
- **Arithmetic conditioning** (CCF DC removal) fixed CPU/CUDA agreement (17/60 → 0/60) but left truth accuracy unchanged (still 2 PASS / 10 FAIL / 4 UNIDENTIFIABLE).
- **Peak and iteration alternatives** showed no production-scale gain (DCb+H2a census: 52/100, p = 0.76).

---

## 1. Stage-by-stage teardown

### 1.1 Gain, defects, hot pixels

| Item | Finding | Class |
|---|---|---|
| Gain applied multiplicatively before alignment | After this the counts are no longer Poisson (variance ∝ g·λ). Residual gain error is a **detector-fixed pattern**: identical in every frame and not moving with the specimen. It correlates at zero shift between a frame and the sum of the others, so it biases shifts toward 0. Nothing models or suppresses it. | Modelling **[code/inferred]** |
| Hot pixels: global `mean + 6σ` on the unaligned sum (`:2198`, `:3006`) | One threshold for the whole image ignores ice-thickness and illumination gradients, and is not a count-based Poisson test. It over-detects at real scale (8 detected vs 6 injected, `known_motion_validation.md`). | Heuristic **[measured]** |
| Defect fill: random neighbour or `rnd_gaus(frame_mean, frame_std)` (`:3193`, `:3244`) | This invents data. It makes outputs depend on the RNG stream, which blocks the applied-image witness on defect cases. A likelihood treats defects as missing (zero weight); masked correlation handles that exactly. | Modelling **[code]** |

### 1.2 EER ingestion

- `nn = NFrames / eer_grouping`: the remaining sub-frames are **discarded** (`:2207`), up to 39 by default. That is dose thrown away. **[code]**
- Sub-frame timestamps are collapsed into fixed fractions. Estimating motion at sub-frame rate is SNR-limited, so that part is fine. The real loss is in **application**: the trajectory is applied piecewise-constant per fraction. Intra-fraction motion during the fast early phase becomes unrecoverable blur, even though event times are available. **[inferred]**
- Upsampling 2× or 4× renders an 8K/16K grid and then Fourier-crops. Sub-pixel event positions are used only as a denser histogram. **[code]**

### 1.3 Global alignment (`alignPatch`, `:4870–5090`)

**(a) Objective.** For frame *i*, the code forms C_i(s) = IFFT[ w(k) · (R − F_i) · conj(F_i) ], where R = Σ_j F_j. The leave-one-out reference is a sound way to avoid shot-noise self-correlation.

**(b) Weight geometry is wrong and anisotropic** (`:4936–4946`; CUDA `computeWeightsKernel`). The code computes `dist2 = (ly/ny)^2 + (x/nfx)^2` with `nfx = nx/2+1`.
- Since x/nfx ≈ 2k_x, the weight is w = exp(−2B(k_y² + 4k_x²)), so **B_x ≈ 4·B_y**. **[code]** (#279 reports a 3.88 coefficient ratio.)
- The crop formula `scale = sqrt(-ln 1e-8 / 2B)` (`:4900`) assumes the x convention. Along y, the cropped spectrum is truncated where the weight is still exp(−4.6) ≈ **1%**. That is a hard cutoff and puts ringing into the cropped CCF along y. **[inferred]**
- So the peak shape differs by axis by construction, and the separable parabola then misfits the resulting cross term (#280: 0.544 px max / 0.313 px RMS on 81 offsets, **[measured]** offline).
- Dose weighting uses the correct isotropic normalisation (`nfx2 = (nfx-1)^2*4`, `:5135`), which confirms the alignment weight is an inherited slip rather than a design choice.
- FW alone takes the census to 41/80 **[measured]**.

**(c) The weight is not matched to the data.** B = 150 px² gives 1/e at k_y ≈ 0.058 and k_x ≈ 0.029 cycles/px, i.e. roughly 17 Å and 35 Å at 1 Å/px.
- The Cramér–Rao bound for a shift is Var(ŝ) ≥ [Σ_k 8π² k² SSNR(k)]⁻¹. The efficient weight follows the per-frequency SSNR. That SSNR depends on the CTF (zeros carry nothing), the dose-dependent decay and the specimen, none of which a fixed Gaussian in pixel units represents. **[inferred]**
- The lowest rings, which hold ice gradients, illumination and fixed pattern, get full weight.

**(d) DC pedestal and float32.** In RC0 the (0,0) bin was ~36 000 against a peak contrast of ~1, so float32 rounding chose among near-ties (#262). RC1 zeroes the CCF (0,0) bin (`:4976`) on both backends, which removed CPU/CUDA divergence [measured, #261/#288].
- The broad low-frequency hump from un-tapered frames remains.
- The cleaner fix comes **before** the forward FFT: subtract each frame's mean, apodize, and down-weight k ≲ 1/(500 Å). **[inferred]**

**(e) Peak estimation.**
- An integer argmax inside a hard ±50 px window (`:4884`) is followed by **separable** 3-point parabolas per axis.
- The parabola is biased toward integer positions for any non-parabolic peak. The crop factor (often 4) multiplies that bias in movie pixels. **[measured magnitude in #280]**
- An edge maximum extrapolates outside the window (#263, still open): −14.08 CCF px against a ±13 window, then accepted. **[measured]**
- RC1's reflected-tie rule (`ccf_peak.h`) makes the result deterministic. It does not make it more accurate.

**(f) Iteration.** All frames are updated simultaneously against the sum of the others, with no damping, and the gauge is reset to frame 0 each pass (`:5050`).
- **[inferred]** Linearising for an unbiased estimator: e ← (J − I)e/(N−1), so the zero-sum modes contract by −1/(N−1). That is fast at N = 40 and slow and oscillatory at N = 5.
- A biased peak/weight combination pushes |λ| above 1: #280 measured −1.196 at N = 5.
- This explains why small-N fixtures overstate the problem and the 40-frame census does not move (#286 neutral at production scale).
- **Priority: low for production movies.**

**(g) Convergence and failure.** The stopping rule is `rmsd(update) < 0.5 px`, max 5 iterations (`:5077`).
- It measures how much the estimate changed, not its error.
- A hard window with no coarse-to-fine search fails on large drift (#268, e10216-01 at ~12 px/frame, which MotionCor3 also fails).
- RC1 warns but still publishes with exit 0. There is no identifiability concept: flat or repeated scenes return a confident answer.

**(h) Fourier shift.** The phase ramps are applied cumulatively, in place, once per iteration, as a product of ramps.
- CUDA uses `__sincosf` on phases up to ~π·shift rad (`cuda_alignpatch.cu:300`). Accuracy drops outside [−π, π]. This is a minor CPU/CUDA difference source, not a science issue.
- The shift is **circular**, so the edges of the frame wrap (see 1.6).

### 1.4 Local alignment

| Item | Finding | Class |
|---|---|---|
| Hard, non-overlapping tiles, no apodization (`:3984–3999`) | Tile edges are fixed in detector coordinates while content moves. That edge spectrum is shared by every frame, so it correlates at zero shift and pulls local estimates toward the global one (underestimating local motion). The circular CCF of non-periodic tiles adds wrap-around. Edge tiles also contain content wrapped in by the global circular shift. | Modelling **[code/inferred]** |
| Patches estimated independently, then fitted | Each tile runs the full heuristic on its own at very low SNR. Convergence is a pass/fail bit. Nothing from neighbours (smoothness) informs the estimate, and no uncertainty is passed to the fit. | Modelling |
| **Gauge: each patch recentred on its own noisy frame-0 estimate** (`:4034`); the model has no t⁰ term | Each patch gets a constant error c_p that the model cannot represent. It leaks into the velocity terms. B2 (a free per-patch nuisance constant) is the measured fix: **22 → 68/80** in-model passes. It still has the K267 noisy N = 5 harm (2.34 → 3.59 Å), which is the remaining blocker. | **Modelling, top measured lever** |
| **Time convention mismatch** (`:4036` vs `:4646`) | Observations sit at z = group_start + size/2 (k + 0.5 for group = 1), and the recentring uses a value extrapolated to frame index 0. The warp evaluates the model at z = k. Working through it, the applied correction for frame k is s(k − ½) − s(−½), whereas s(k) − s(0) is needed. The error is about −½·(v(k) − v(0)). It vanishes for constant velocity, but for decelerating beam-induced motion it gives a near-constant late-frame offset of about ½·v₀ (half the initial residual velocity). I found no issue covering this. | **Bug, [inferred], magnitude unmeasured; file as held** |
| Model: separable (quadratic in x, y) ⊗ (cubic in t, through the origin), 18 coefficients per axis (`:4060–4100`) | Not Runge: a cubic least-squares fit over 40 samples is not an interpolation problem. The real flaw is misspecification. A cubic through 0 cannot follow a fast early transient followed by a plateau, and an **unweighted** fit lets the many late frames dominate. So the error lands on the early frames, which dose weighting weights most. Nor can it represent non-quadratic spatial structure such as cracks, carbon edges or local bulges. | Modelling **[code/inferred]** |
| Raw monomials in unscaled frame index (z³ ≈ 2×10⁵) | The design matrix is badly conditioned (an inference: I estimated cond ≈ 10⁹). Double-precision SVD copes, but individual coefficients are poorly determined. That is why fixed-format STAR output lost up to ~0.4 px (#265, fixed in RC1 by printing more digits). The cause is the basis, not the printer. | Numerical |
| Unweighted LSQ, no robust loss | Empty-ice tiles count the same as carbon or particle-rich ones. Outliers can be removed only by convergence failure or whole-model rejection (RMSD ≥ 10 px). | Statistical |
| Distortion guard checks [0,1]² while the model uses [−½,½]² (#264, open) | The guard can pass bad models and reject good ones. | Bug **[measured example]** |

### 1.5 Dose weighting (`:5130–5240`)

- The Grant–Grigorieff 2015 curve (A, B, C) is hard-coded. It was fitted on one specimen. 200 kV and 100 kV use scalar factors (/0.8, /0.64). Nothing adapts to sample, ice or temperature. **[code]**
- It ignores **motion blur and alignment uncertainty**. The early frames are the least damaged but the most blurred and least certain, yet they get the largest weights. The correct per-frame transfer is A(k, D) · exp(−2π² kᵀΣ_t k) · (intra-frame blur). **[inferred]** RELION Bayesian polishing addresses this with empirical per-frame B/scale.
- It uses end-of-frame dose rather than the frame-integrated decay. This matters little for fine fractions.
- The normalisation Σw² gives white noise, which is correct under equal per-frame noise.

### 1.6 Unwarping and summation

- **Two resampling passes:** a global circular Fourier shift, then residual bilinear interpolation in real space (`:4604–4690`).
  - Bilinear interpolation with fractional offset f has |H|² = 1 − 2f(1−f)(1 − cos 2πk), so per-axis amplitude lies in [|cos πk|, 1]. Averaged over a uniform f it is exactly cos πk: 0.71 at k = ¼ and 0.5 at k = ⅓ cycles/px. **[inferred, unmeasured]**
  - The loss varies across the image (it follows the residual field), so the micrograph's transfer is non-stationary and CTF estimation cannot model it.
  - It applies whenever the local model is enabled, at the grid used for output; early binning happens before the warp.
  - Polishing re-extracts from the raw movie, so this hurts mainly the direct products: CTF estimation, picking, non-RELION consumers, tomography.
- **Borders:** the global circular shift wraps a strip as wide as the drift from the opposite edge. The local warp clamps to the edge pixel (`:4656`). Edges are physically wrong and nothing flags them: no coverage map, no mask.
- **CUDA float coordinate:** `ix − x_fitted` is computed in float32, which can switch interpolation branches near borders (#259). The fix is to split integer and fractional parts.
- **Even/odd split by frame parity** shares one trajectory fitted on all frames. The halves are slightly correlated through noise-fitted motion. Minor.

### 1.7 Numerical issues vs modelling errors

**Numerical issues** (fix and move on):
- float32 DC pedestal (fixed in RC1)
- CUDA float peak denominator (#257, fixed)
- non-Hermitian C2R (CUDA fixed; CPU relies on FFTW behaviour, #266)
- STAR precision (fixed in RC1)
- unbracketed parabola (#263)
- guard domain (#264)
- CUDA warp coordinate (#259)
- unscaled monomial basis
- `__sincosf` argument range

**Modelling and statistical errors** (need a new estimator):
- weight geometry and its mismatch to the data
- frame-0 gauge and the missing per-patch constant
- time-convention mismatch
- independent patches with an unweighted, non-robust fit
- un-apodized tiles and zero-shift bias
- no fixed-pattern term
- the fixed dose curve, blind to motion uncertainty
- two-pass bilinear resampling with wrapped borders
- no coarse-to-fine search and no notion of identifiability or uncertainty

**Where the brief's framing should be corrected:**
- **"Runge instability":** misnamed (see 1.4). The problem is underfitting plus unweighted early-frame error.
- **Poisson heteroscedasticity:** second-order for alignment. In the weak-phase regime (contrast ε ≈ 0.1), the Poisson score Σ n ∇log λ ≈ correlation with a zero-mean reference, which is the CCF. It matters through gain-dependent variance, high-contrast outliers (gold, carbon edges) and very low-count EER sub-frames. Whitening and normalisation capture most of it; a full Poisson likelihood is not needed for estimation.
- **Ice doming / defocus:** a 2D displacement field is the complete first-order description of a projection. Defocus drift does matter physically: Δχ = πλΔz k² is about 1.4 rad for Δz = 20 nm at 3 Å and 300 kV. But per-fraction defocus is not estimable at frame SNR. Leave it to per-particle CTF refinement, and export the time-resolved field so downstream tools can use it.

---

## 2. Clean-sheet formulation

### 2.1 State

- **Displacement field:** u(q, t) = G(t) + L(q, t).
  - G is a cubic B-spline in **dose** (or time) with knots denser early (log-spaced).
  - L is a tensor-product B-spline in (x, y, t). Use coarse spatial control points (4×4 up to 8×8, chosen adaptively), scaled coordinates (x, y ∈ [−½, ½], τ ∈ [0, 1]) and an orthogonal basis, so coefficients are well conditioned and safe to serialise.
- **Gauge:** a soft constraint, Σ_t ω_t ∫ u(q, t) dq = 0 (dose-weighted), or an anchor at a well-determined reference time. Never a single noisy frame's estimate. Report the gauge uncertainty separately.
- **Nuisances:** a detector-fixed pattern b(p) (residual gain), and optionally a per-tile intensity scale.

### 2.2 Forward model

For fraction t covering dose interval [D_{t−1}, D_t]:

n_t(p) ~ Poisson( g(p) · [ Ī τ_t (1 + c_t(p)) + b(p) ] )

c_t(p) = (1/|t|) ∫_{s∈t} (h ∗ φ_s)( p − u(p, s) ) ds,  with  φ̂_s(k) = CTF(k) · V̂(k) · A(k, D(s))

- h is the detector MTF.
- A is the dose-damage decay. Use the GG curve as a prior, estimated per dataset.
- The integral over s models intra-fraction blur, so event times matter here.

### 2.3 Objective

Use a Gaussian approximation in the weak-contrast regime with whitened residuals. Eliminating the latent image under a Gaussian prior gives a pairwise or leave-one-out form per tile w:

J(θ) = Σ_w Σ_t Σ_k W_t(k) · Re[ f̂_{t,w}(k) · conj(R̂_{−t,w}(k; θ)) · e^{2πi k·u_t(q_w; θ)} ] − R(θ)

- **Tiles:** overlapping (≈50%) and apodized with a Tukey or Gaussian window. Frames are mean-subtracted before the FFT.
- **Weights:** W_t(k) ∝ A(k, D_t) · Ŝ(k) / σ_t²(k).
  - Ŝ(k) is the **signal power estimated from cross-frame spectra** Σ_{s≠t} f̂_s conj(f̂_t), which shot noise does not bias. It adapts to CTF, specimen and dose automatically.
  - Add an explicit high-pass below about 1/(500 Å).
- **Fixed pattern:** f̂_t is computed after subtracting the detector-frame component b̂. b̂ is estimated as the mean frame in detector coordinates minus the motion-compensated mean, which removes the zero-shift attractor.
- **Regularisation:** R(θ) = λ_t ‖∂²_t u‖² + λ_q ‖∇²_q L‖². Choose λ by **frame-split cross-validation**: fit on even fractions, score the prediction of odd ones, and vice versa.
- **Robustness:** apply a Huber or Student-t weight per tile-time residual (IRLS).

### 2.4 Solver

1. **Initialisation, robust to large drift:**
   - Build an image pyramid, with fractions grouped to around 2–4 e/Å².
   - Phase-correlate all pairs (or a banded set) with no fixed window.
   - Solve the relative shifts by robust weighted LSQ with a temporal-smoothness prior. This replaces `search_range = 50` and handles the e10216-01 class.
2. **Continuous refinement:** Gauss–Newton or L-BFGS over the spline coefficients.
   - Analytic Fourier-domain gradients are ∂/∂u Re[f̂ conj(R̂) e^{2πik·u}] = Re[2πik f̂ conj(R̂) e^{…}], evaluated on **cropped low-frequency bins in fp64**.
   - Use the leave-one-out trick so cost is O(N·K), not O(N²K).
   - No argmax, no parabola, no hard window after initialisation.
3. **Global and local in one parameter vector.** Coarse-to-fine in spatial knots.
4. **Uncertainty** by the Laplace approximation: Σ_θ = (∇²J + ∇²R)⁻¹.
   - Propagate it to per-time, per-location covariance of the field.
   - Feed it into the reconstruction weights.
   - Report it. Low Fisher information becomes an explicit UNIDENTIFIABLE flag, with the prior reverting toward G, rather than a convergence bit.

### 2.5 Reconstruction

Ŝ(k) = Σ_t ω_t(k) · F[ 𝒲_t⁻¹(n_t / g) ](k),  ω_t(k) ∝ A(k, D̄_t) · exp(−2π² kᵀΣ_{u,t} k) / σ_t²,  normalised.

- **One resampling pass** applies the total field to raw (gain-corrected) data.
  - Global-only: an exact phase ramp.
  - Local: a NUFFT-type spreading or interpolation (Kaiser–Bessel kernel with deconvolution, near band-limited), or tile-wise phase ramps with partition-of-unity blending.
  - Use integer/fraction coordinate splitting in fp64.
- **EER:** splat each event at p_e − u(p_e, t_e) into K dose bins. Weight each bin in Fourier space and sum. Timestamps are used for application even though estimation runs on fractions.
- **Plane geometry:** no circular wrap. Write a **coverage/validity map** and normalise by it, or mask.
- **Dose weights:** empirical per-fraction B/scale estimated from cross-fraction FRC, per micrograph or pooled per optics group, with GG as the prior. Include the motion-uncertainty envelope.

### 2.6 Software and GPU architecture

**Modules with explicit contracts:**

| Module | Responsibility |
|---|---|
| Ingest | Counts as u8/u16, or EER events with sub-pixel bits and sub-frame index; adaptive dose-based fractions; no truncation |
| Preprocess | Gain; defects as **masks**, never filled; fixed-pattern estimate |
| Estimate | Objective, solver, uncertainty |
| Reconstruct | Resampling and weighting |
| Report | Per-movie quality JSON (convergence, identifiability, coverage, field covariance summary, product hashes); builds on PR #285 |

**Memory layout:**
- The device-resident movie stays as integer counts.
- Estimation runs on Fourier-cropped complex64 stacks at 1/4–1/8 linear size (40 × 1024 × 513 × 8 B ≈ 170 MB). Tile spectra are batched as `[tile][frac][ky][kx]`.
- Reconstruction streams per fraction at full resolution (decode → gain → FFT/spread → weight → accumulate). No full-resolution complex stack needs to stay resident.

**Precision:**
- FFTs in fp32 only on mean-subtracted, apodized data.
- Objective, gradient, Hessian and spline evaluation in fp64; this is cheap because the bins are cropped.
- Reductions in fixed-order trees with pairwise or Kahan summation, and no floating-point atomics.
- One C2R wrapper that always enforces Hermitian symmetry, with a declared Nyquist convention.

**Determinism contract:**
- Bitwise run-to-run within a backend.
- **Across backends: explained closeness**, in field Å and in frequency-resolved transfer, against an **fp64 reference implementation** (slow; NumPy or JAX). Never against the legacy CPU output. This matches the maintainer's stated CUDA goal.

**Validation harness** (most of it already exists in the repo: known-motion v2, K267/K269 census, RELION downstream substrate):
- An independent-physics generator: continuous scene, CTF, dose decay, Poisson counts, EER event synthesis, gain/fixed pattern, defects, in-model and out-of-model fields, abrupt early jumps, large drift, flat/repeated controls.
- **Metrics:**
  - field error in Å (RMS/P95/max, by time and space)
  - frequency-resolved signal transfer against truth (the repo lists this as a follow-up; it is needed to see the bilinear loss)
  - **calibration of reported uncertainty** (z-scores should be ~N(0,1))
  - identifiability-flag accuracy
  - coverage
- **Real data:** half-set FSC/B-factor through RELION, CTF fit resolution, and before/after-polishing differences, with uncertainty clustered by movie.

---

## 3. Three-track recommendation

**Strategic caveat first.** RELION Bayesian polishing re-estimates per-particle motion and per-frame weights from the raw movies. For polished SPA, better micrograph-level correction mostly improves CTF estimation, picking and early classification; I expect the final-resolution gain to be small (unmeasured here). The larger payoff is where polishing does not run: on-the-fly preprocessing, non-RELION consumers, cryo-ET tilt movies, and making failures visible (#268). Size Track 2 and 3 investment against that.

### Track 1: surgical v1 fixes

Per the standing rule, fixes to RELION-inherited behaviour need the maintainer's decision; mark them held.

- **No output change:**
  - CPU Hermitian projection before C2R (#266; measured ~1e-7 against FFTW, so effectively neutral).
  - Make `search_range` and `tolerance` options with unchanged defaults.
  - A machine-readable non-convergence flag in STAR or a sidecar (#268 option 1, or PR #285).
  - An additive coverage/validity map output.
- **CUDA-only:** #259 coordinate split.
- **Parity-breaking but small:**
  - #263: integer fallback when the parabola is unbracketed.
  - #264: guard on the true centred domain.
  - File the **half-frame time-convention mismatch** as a new held issue. Before any fix, measure it with a decelerating known-motion fixture.
- Do not spend more on making CPU and CUDA match exactly. RC1's DC removal plus the tie rule already deliver agreement at 0.02 Å on the measured pairs.

### Track 2: opt-in v2 engine in this repo (`--motion_engine v2`, default off)

Order by measured benefit, smallest first:

1. **B2 gauge (per-patch constant) + isotropic full-width weight.** These are the two measured wins. Gate them on fixing the K267 noisy N = 5 harm; an uncertainty-weighted fit is the likely fix.
2. Mean subtraction, apodized overlapping tiles and a low-frequency high-pass, with weights derived from the data's cross-frame spectra.
3. A weighted, robust fit of a coupled spline field in scaled orthogonal coordinates, using per-observation covariance from CCF curvature.
4. Continuous peak refinement, either upsampled DFT or Newton on the Fourier objective, with curvature giving uncertainty. Note that H2 (the coupled peak) alone showed no gain, so expect this to help mainly in combination with 1–3.
5. Coarse-to-fine global initialisation (closes the #268 class) and a robust pairwise solve.
6. Single-pass high-order or NUFFT resampling with a coverage map. Measure the bilinear loss first.
7. Empirical dose weighting that includes motion uncertainty.

**Compatibility:** project the v2 field onto the existing 36-coefficient STAR model, document that this is lossy, and write the full field and covariances to a sidecar. Qualify on K267/K269, the 100-movie census and the RELION FSC substrate, with predictions frozen in advance as the project already does.

### Track 3: clean-sheet prototype and rewrite boundary

- Build the full likelihood model (2.1–2.5) **first as an out-of-tree fp64 reference** in Python/JAX. Use the same inputs and outputs and the same harness.
- Its first job is to be **the oracle** for Track 2 and the CUDA backend. That fills the gap that forced S1 to compare against legacy behaviour instead of a specification.
- Event-level EER reconstruction and adaptive knots belong here until they show downstream benefit.
- **Rewrite boundary:** promote it to a production rewrite only when one of these holds:
  - (a) v2 needs state the `Micrograph`/STAR model cannot carry: continuous time, event-level application, uncertainty;
  - (b) the 5 500-line runner and hand-written CUDA session slow v2 work more than they save;
  - (c) the reference shows a downstream gain (FSC/B-factor or CTF resolution) large enough to justify a second production code path.
- Until then, keep the investment in this repo: the I/O, CUDA infrastructure, harness and evidence discipline are the expensive parts, and they carry over.

---

**Limits of this report.** Nothing here was executed. The magnitudes of the time-convention error, the bilinear transfer loss, the y-crop ringing and the fixed-pattern bias are derived from the code, not measured. Each needs one targeted known-motion or frequency-transfer experiment before it supports a decision.

---

[← Back to Research Hub](README.md)
