# MotionCorr Research & Architecture Roadmap (December 2026)

> **Status:** Research synthesis & strategic roadmap following the `v0.1.0-rc2` release (`main` @ `031ccc93`).  
> **Method:** Five parallel read-only analyses across **Neon** (codebase/issue/PR audit + 59-paper literature & 13-tool implementation survey) and **Opus** (first-principles mathematical teardown + clean-sheet blueprint + 10 beyond-SOTA research-lab proposals).  
> **Notion note:** This hub and its four companion pages are formatted to copy cleanly into a Notion research database/page as-is.

---

## Companion Documents

| Document | Author Track | Scope |
|---|---|---|
| [01 — Codebase, Issue & PR Audit](01_codebase_audit_and_roadmap.md) | Neon | Exact `v0.1.0-rc2` pipeline map, reconciliation of `#232–#280` & PRs `#283–#294`, **10 newly discovered untracked defects on `main`**, and realistic engineering roadmap. |
| [02 — First-Principles Teardown & Clean-Sheet Blueprint](02_first_principles_and_clean_sheet.md) | Opus | Stage-by-stage mathematical critique of RELION/MotionCor2-style motion correction, numerical bugs vs. modeling errors, clean-sheet formulation & GPU architecture, and Three-Track strategy. |
| [03 — Literature Survey (59 Verified Papers) & 13-Tool Matrix](03_literature_survey_and_implementations.md) | Neon | 59 DOI/arXiv-verified papers (1995–2026) spanning foundational SPA, local/Bayesian/cryo-ET, ice-buckling physics, EER/event-stream, deep learning, and cross-domain transfers (event cameras, STEM, quanta burst, astronomical MFBD, NUFFT, MRI) + 13-tool open-source/production matrix. |
| [04 — Research Lab: 10 Beyond-SOTA Approaches](04_research_lab_novel_approaches.md) | Opus | 10 novel research proposals stress-tested against cryo-EM shot-noise physics, 3 explicit rejections, Cramér–Rao/SSNR calculations, portfolio ranking, day-one kill tests, and a 2-week lab plan. |

---

## 1. Executive Summary: Where the Project Stands Today

With `v0.1.0-rc2` (`031ccc93`) merged to `main`, the **default execution pathway is fast and well-engineered** (fast band-interleaved EER rendering, bounds-checked LZW TIFF decoding, resident CUDA sessions, native multi-GPU CLI, optics-balanced & optional cost-based scheduling, ~3.65× 4-GPU scaling, and 228/228 real-movie CPU/CUDA motion-field agreement within `0.020 Å` RMS).

However, our joint Neon + Opus audit surfaced **three decisive realizations**:

1. **Backend parity is no longer the real bottleneck—the inherited RELION/MotionCor2 estimator itself is.**  
   On the project's own 40-frame realistic known-motion census, the current estimator fails the `0.20 / 0.40 / 0.80 Å` truth contract on **78/100 movies** (22/80 in-model passes). Why? Because it is a *fixed-point heuristic, not the optimum of any stated statistical objective*:
   - **Gauge bug (top measured lever):** Each patch is recentered on its own noisy frame-0 estimate while the polynomial has no $t^0$ term—leaking a constant error $c_p$ into velocity terms. Fixing this alone (`B2`, PR `#287`) jumped census passes from **22/80 → 68/80** (improving 80/80 movies, median `-47.5%` RMS).
   - **Half-frame time-convention mismatch (untracked bug found independently by both Neon and Opus):** Patch observations are placed at $z = \text{group\_start} + \text{size}/2$ ($k + 0.5$ when `group_frames = 1`), whereas unwarping evaluates at integer $z = k$, introducing a systematic error $\approx -\tfrac{1}{2}(v(k) - v(0))$ on decelerating beam-induced motion.
   - **Anisotropic CCF B-factor (`#279`) & Y-axis Gibbs cutoff:** X divides by `nfx = pnx/2 + 1` while Y divides by `nfy = pny`, giving **$B_x \approx 4 B_y$** and truncating Y at `exp(-4.6) ≈ 1%` instead of `1e-8`. Local full-width weight (`FW`, PR `#290`) improved **79/80** census movies (`22 → 41/80` PASS).
   - **Unweighted OLS + independent patches + un-apodized tiles:** One noisy patch peak flip moves the whole fitted field by **7–9 px**; un-apodized fixed tiles correlate detector edges at zero shift.
   - **Motion-blind dose weighting:** Grant–Grigorieff (2015) assumes sharp frames and assigns the *largest* weights to early frames, which have the highest intra-frame velocity blur (even negative `sinc(k·v)` lobes at 3 Å!).

2. **Ten untracked code defects exist right now on `main` (`031ccc93`)** alongside several still-open `v0.1.0` qualification gates (S1.4 downstream CTF/FSC/B-factor validation `#61/#73/#238`, `#259` residual float-coordinate warp bug, `#264` wrong corner domain in distortion guard, `#263` convex/unbounded edge peak blow-up, `#266` CPU Hermitian C2R contract, and wasted CUDA Global IFFT in global-only DW mode).

3. **Strategic reality check before building a v2 / clean-sheet engine:**  
   In standard single-particle workflows that run **RELION Bayesian Polishing** or **cryoSPARC RBMC**, per-particle trajectories and empirical per-frame weights are re-estimated from raw movies downstream. Therefore, better micrograph-level motion correction pays off *most* where polishing does **not** run:
   - On-the-fly / real-time preprocessing, CTF estimation, particle picking, and early 2D/3D classification;
   - Cryo-ET per-tilt movies (ultra-low dose: 1–3 e⁻/Å² per tilt);
   - Non-RELION consumers and automated failure detection (`#268`);
   - Or, long-term, closing the gap between preprocessing and polishing using raw **EER / event-stream** data.

---

## 2. "Realistically, What Else Can We Work On?" — The Three-Track Roadmap

### Track 1: Ship `v0.1.0` Stable (Surgical Fixes, Hygiene & Qualification)
Keep RELION compatibility explicit; close the remaining release blockers without destabilizing `main`:
- **Surgical bug fixes (small, high-ROI):**
  1. Fix `#259` residual (`cuda_realspace_dw.cu`: double-precision source-cell evaluation from `drivers/cell.patch`, eliminating `5.5–6.6 px` identical-motion errors).
  2. Fix `#264` (PR `#277`: distortion guard corner domain `[0,1]^2 → [-0.5, 0.5]^2`).
  3. Fix `#263` + untracked convex/zero-denom peak guard (`denom >= 0` or `|delta| > 0.5` fallback to integer peak, preventing multi-million-pixel edge blow-ups).
  4. Fix `#266` (explicit Hermitian projection before CPU `fftwf_execute_dft_c2r`, neutral ~`1e-7`).
  5. Quick untracked fixes: skip wasted CUDA global IFFT when `!need_real_space_before_dw`, validate `--bfactor > 0`, fix tomography `mic.pre_exposure` logging, parallelize CPU even/odd sum, guard non-finite shifts before `(int)floor`, fix latent `y1 >= ny - 1` typo.
  6. Surface `#268` non-convergence via machine-readable STAR flag or `.quality.json` (building on PR `#285`, CUDA-tested).
- **Release qualification & housekeeping:**
  1. Run **S1.4 downstream scientific non-inferiority (`#61`, `#73`, `#238`)** (CTF / half-map FSC / B-factor vs. RELION 5.1) to clear the "experimental" label on CUDA local alignment.
  2. Validate `#258` transformed `.gain` orientation against a real EPU dataset.
  3. Reconcile & close GitHub issues already fixed in RC1/RC2 (`#213–#215`, `#226`, `#253`, `#257`, `#262`, `#265`) and close superseded draft PRs.
- **High-value platform/perf follow-ups (optional):**
  - Device Fourier-crop for `--bin_factor 2` (`--early_binning` currently silently bypasses `CudaMovieSession`!).
  - Re-profile post-RC2 EER CPU decode share before revisiting GPU EER (`#193`), and verify `#304` on an isolated GPU lane.

### Track 2: Opt-In `v2` Engine Inside This Repo (`--motion_engine v2`, default off)
Ordered strictly by measured/expected leverage, breaking RELION bit-compatibility only when opted in:
1. **`DC + B2 + FW` unified test & small-$N$ cure:** Combine RC1's DC zeroing with PR `#287` (`B2` nuisance intercept + integer times) and PR `#290` (`FW` isotropic local weight); cure the $N=5$ noisy regression via per-patch uncertainty weighting.
2. **Apodized overlapping tiles + cross-frame data-derived weights + high-pass:** Subtract frame mean before FFT, apply 50%-overlapping Tukey/Gaussian windows, derive $W(k)$ from cross-frame signal spectra (automatically zeroing CTF nodes and ignoring fixed patterns).
3. **Coupled spline or low-rank relaxation field + robust IRLS / Laplace covariance:** Replace 25 independent patch regressions + unweighted monomial OLS with a single weighted, robust coupled solve in orthogonal scaled coordinates, exporting field covariance $\Sigma_u(r,t)$.
4. **Coarse-to-fine global initializer:** Image pyramid + robust banded pairwise phase correlation (closes `#268` / `e10216-01` large-drift failure).
5. **Single-pass non-bilinear resampling + coverage map:** Eliminate the 2-pass circular-wrap + bilinear edge-clamp discontinuities (responsible for all 29/228 remaining border gate failures).

### Track 3: Clean-Sheet Redesign ("If Remaking Motion Correction From Scratch")
See [02 — First-Principles Teardown & Clean-Sheet Blueprint](02_first_principles_and_clean_sheet.md) for the complete mathematical specification:
- **Build first as an out-of-tree `fp64` Python/JAX reference oracle** sharing exact inputs/outputs and the repo's validation harness—giving CUDA and `v2` a true mathematical specification instead of chasing legacy CPU quirks.
- **Core architecture:**
  - *State:* $u(q, t) = G(t) + L(q, t)$ with dose-adaptive log-spaced cubic B-splines (or low-rank relaxation modes), dose-weighted centroid gauge (never frame 0), and an explicit detector-fixed pattern term $b(p)$.
  - *Objective:* Direct Fourier-space whitened Gaussian/Poisson log-likelihood over overlapping apodized tiles with cross-frame empirical Fisher weights $W_t(k)$, leave-one-out $O(NK)$ gradients, robust IRLS, and Laplace Hessian covariance $\Sigma_\theta = (\nabla^2 J + \nabla^2 R)^{-1}$.
  - *Reconstruction:* Single-pass streaming reconstruction (tiled Fourier phase ramps or Type-1 `cuFINUFFT` directly on warped EER event coordinates $(x_i - u_x(t_i), y_i - u_y(t_i))$), with blur-aware anisotropic weights and an explicit validity/coverage map.
- **Promote to a C++/CUDA rewrite only when** `v2` hits STAR/model state limits (continuous time, EER events, covariance) OR shows clear downstream FSC/CTF gains justifying a second production path.

---

## 3. Research Lab: Top Novel Approaches Beyond Current SOTA

Full derivations, failure modes, and rejections are in [04 — Research Lab: 10 Beyond-SOTA Approaches](04_research_lab_novel_approaches.md) (cross-referenced with the 59-paper survey in [03 — Literature Survey](03_literature_survey_and_implementations.md)).

### Portfolio Ranking (Impact × Feasibility × Novelty, 1–5 scale)

| Rank | # | Approach | Core Idea | I×F×N | Why It Stands Out |
|---:|---:|---|---|---:|---|
| **1** | **#5** | **Electron-Level Binomial Data Thinning** | Split raw Poisson counts $c_A \sim \text{Bin}(c, \tfrac{1}{2})$ (or random EER events) into 3 independent movies with *identical motion, damage & CTF*. | **80** | Unlocks **reference-free** model selection (3-way FRC avoids Einstein-from-noise) and reference-free empirical per-frame transfer $|a_g(k) H_g(k)|$ before 3D refinement. |
| **1** | **#2** | **Blur-Aware Anisotropic Spatially Varying Frame Weighting** | Include directional intra-frame motion transfer $H_f(\mathbf{k}) = \text{sinc}(\mathbf{k}\cdot\mathbf{v}_f)$ (including **negative lobes**) in local BLUE/Wiener frame summation. | **80** | Cheap, needs no new estimator; calculated **+56% SSNR at 3 Å** when early frames move fast (where current Grant–Grigorieff weights make frame 1 actively *subtract* signal). |
| **3** | **#4** | **Low-Rank Relaxation-Mode Fields** | $u(r,t) = u_g(t) + \sum_{k=1}^K \phi_k(r)\psi_k(t)$ ($K \le 3$) with monotone exponential-relaxation atoms $(1 - e^{-D/\tau_j}) + d_k t$. | **60** | Captures fast early creep + plateau + $r^3$ radial doming in ~50 parameters without dense spline overfitting. |
| **4** | **#3** | **Fisher-Weighted Likelihood + Cramér–Rao Efficiency Audit** | Measure $\eta = \text{CRB}/\text{MSE}$ of current code first; close headroom via direct cross-frame Fisher-weighted Gauss–Newton + joint detector fixed-pattern term. | **48** | Quantifies true remaining statistical headroom before heavy engineering; eliminates single-patch peak-flip catastrophes. |
| **4** | **#7** | **Per-Particle Motion-Uncertainty $B_{\text{mot}}(r)$ Map** | Export displacement covariance $\Sigma_u(r,f)$ (from Hessian or thinned halves) as an anisotropic Debye–Waller attenuation map for curation & weighting. | **48** | Directly addresses the high-blur particle population highlighted by CryoSieve (Zhu 2023). |
| **6** | **#6** | **Time-Resolved Defocus $\Delta z(r,t)$** | Jointly fit low-DOF piston/tilt/dome $\Delta z(r,t)$ across frame-group power spectra coupled with radial $r^3$ doming constraint. | **45** | First run a 1–2 day kill test (`|\Delta z| < 100 Å` kills the CTF arm). |
| **7** | **#1** | **Continuous-Time Event Likelihood for EER** | Optimize continuous dose-adaptive B-spline directly over EER events $(r_i, t_i)$ via Type-1/Type-2 NUFFT (or ~0.1 e⁻/Å² cropped Fourier slices). | **40** | Highest long-term novelty (transfers event-camera contrast maximization + `cuFINUFFT` to EER); build as Phase 2 on top of #3. |

**Explicitly Rejected Directions (saved wasted effort):**
- *Using CTF sign flips as alignment signal:* Frame-to-frame cross-spectra carry $|\text{CTF}|^2 \ge 0$ (no sign flips unless defocus drifts between frames).
- *Predicting defocus from lateral motion alone via Kirchhoff–Love:* In-plane displacement scales as $w_0^2$ and is confounded by isotropic expansion/charging; requires joint Thon-ring evidence.
- *Learned/denoised templates for alignment:* With $N=24$ frames, template noise inflates shift variance by only $(1 + 1/(N-1)) \approx 4\%$; the bottleneck is each frame's own electron counts, not the template.

### Concrete Two-Week Research Lab Kickoff Plan
1. **Days 1–2 (Day-One Kill Tests + Thinning Tool):**
   - Run **SVD on existing `local_shift` tables** from our 24 tutorial STAR files (`#4` kill test: does rank-2 capture ≥90% above-noise variance?).
   - Fit **whole-micrograph defocus in 5-frame groups** pooled across the 24 tutorial movies (`#6` kill test: kill if $|\Delta z| < 100\text{ Å}$ at $2\sigma$).
   - Measure **thinned-half SSNR of bilinear vs. tiled Fourier-exact warp** (`#9` 1-day check).
   - Build the **binomial count / EER thinning utility** (`#5`) and validate Poisson Fano factor $\approx 1$ on raw integer TIFFs.
2. **Days 3–5 (Cramér–Rao Efficiency Audit):**
   - Measure $\eta = \text{CRB}/\text{MSE}$ of `v0.1.0-rc2` on `km_local_noisy`, `km_local_realscale`, and v2 known-motion fixtures (`#3`) to quantify exact remaining estimation headroom.
3. **Week 2 (First High-Leverage Prototype):**
   - Prototype **#2 (blur-aware anisotropic frame weighting)** on the 24 tutorial movies, evaluating first via **#5 thinned-half SSNR** (reference-free) and then via a fixed-seed RELION gold-standard half-map A/B test (plus a gold-foil negative control).
