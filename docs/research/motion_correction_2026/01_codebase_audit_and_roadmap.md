[← Back to Research Hub](README.md)

# MotionCorr (`main` / `v0.1.0-rc2`, `031ccc93`) — Deep Codebase, Issue & PR Audit

All findings below were verified directly against `main` (`031ccc93`, integrating `v0.1.0-rc1` + `#303`/`#304`/`#306`) and live GitHub issues/PRs. No repository files were modified.

---

## 1. Exact Mathematical & Engineering Pipeline on `main` (`v0.1.0-rc2`)

### 1.1 Entry Point, Multi-GPU Dispatch & Dataset Orchestration
- **CLI & multi-GPU dispatch** — `src/apps/run_motioncorr.cpp:97-146`, `src/motioncorr_runner.cpp:136-265`, `src/motioncorr_runner.cpp:349-409`:
  - Single-GPU `--use_own --gpu <id>` runs in-process on one CUDA device.
  - On Linux CUDA builds, `--use_own --gpu 0:1:...` with a `.star` input invokes `launchDataset()` (`src/apps/run_motioncorr.cpp:97-129`), which `execvp`s `motioncorr-tools/run_dataset.py` (`tools/multi_gpu/run_dataset.py`) passing device UUIDs via `mc_cli::datasetCommand()`.
  - `run_dataset.py` spawns `run_multi_gpu.py` (one isolated worker process per GPU UUID, optics-group balanced sharding via `--balance-optics` / PR `#301`, optional cost-based scheduling via PR `#302`) and then `merge_workers.py` + `motioncorr --aggregate_only` (`src/motioncorr_runner.cpp:893-1025`) to atomically stage and publish `corrected_micrographs.star` (or `corrected_tilt_series.star`) and `logfile.pdf` with rollback on failure.
  - Per-movie errors in `MotioncorrRunner::run()` (`src/motioncorr_runner.cpp:1055-1158`) are caught per movie: healthy per-movie outputs remain, failed movies are recorded, joint STAR/PDF outputs are withheld, and the process exits non-zero.

### 1.2 Movie Reading, Format Routing & EER Rendering
- **Header & frame count validation** — `src/motioncorr_runner.cpp:2202-2246`:
  - Formats: EER (`src/renderEER.h`, `src/renderEER.cpp`), Compressed MRC `.bz2/.xz/.zst` (`CompressedMRCReader` in `src/image.h`, sequential decompressor with `finish()` exit check at `:2669-2670`), raw MRC (`src/rwMRC.h`), TIFF (`src/rwTIFF.h` + bounds-checked fast 8-bit LZW strip decoder `src/tiff_lzw_fast.h` from PR `#298`, falling back to LibTIFF).
  - Decoded frame count `nn` is checked against `--expected_frames` or per-movie STAR `rlnNrOfFrames`/`rlnTomoTiltMovieFrameCount` (`:1084-1089, 2222-2227`).
  - Selected frames `frames[]` (0-indexed) filter `[first_frame_sum, last_frame_sum]` (`:2232-2240`).
- **Frame grouping (`--group_frames`)** — `src/motioncorr_runner.cpp:2249-2280`:
  - `n_groups = n_frames / group`; skips movie if `n_groups < 3`.
  - Any remainder `n_frames % group` is distributed one frame at a time from the **last** group backwards (`igroup = n_groups - 1` down to `1`), never expanding group `0`.
- **EER rendering & grouping** — `src/renderEER.cpp:167-800`:
  - Supports 4096×4096 and 2048×2048 TIFF-wrapped EER (codecs 65000 8+4, 65001 7+4, 65002 7+2; upsampling `-1, 1, 2, 3` for 4K, `1, 2` for 2K). Legacy non-TIFF EER is rejected (`:206`).
  - Grouped frame count is `nn = renderer.getNFrames() / eer_grouping` (integer division; trailing fractions are dropped, `src/motioncorr_runner.cpp:2207`).
  - **Fast path (PRs `#295`, `#304`)**: for little-endian 4K 7+4 at `eer_upsampling == 1` (`renderNativeCounts()`, `src/renderEER.cpp:462-533`), fractions in a group are interleaved across 128 KiB cache-sized bands, clearing each band immediately before accumulating counts, unpacking up to 5 codes per 64-bit load. Any malformed/ambiguous ending falls back cleanly to the general per-fraction decoder (`:579-798`), which bounds every bitstream read and skips corrupt fractions with a warning (D6/D10 policy).
- **CUDA ingest routing (`--ingest auto|nvcomp|compact|float`)** — `src/motioncorr_runner.cpp:2370-2672`, `src/acc/cuda/cuda_movie_session.cu:1400-2075`:
  1. `CudaMovieSession` initializes persistent device buffers (`d_Iframes`, `d_Fframes`, `d_Isum`, shared batch=1 `plan_r2c`/`plan_c2r` + `d_fft_work` + `d_inverse_tile`, with worker-level geometry/gain retention pool) **only when `use_gpu && !early_binning`** (`:2370`).
  2. **nvCOMP device ingest** (`ingestCompressedTiffStrips`, `cuda_movie_session.cu:1400-2075`): eligible for native-endian, 16-bit unsigned, single-row-strip, no-predictor Deflate TIFFs; checks file `stat`/`fstat` identity (`sameTiffIdentity`, `#215`), pipelines H2D + nvCOMP decode + GPU Adler-32 checksum across two streams using `d_Fframes` as scratch, and applies Y-flip + gain + sum in `fusedU16FlipGainAndSumKernel` (`:175-204`).
  3. **Compact host staging** (`NativeMovieStaging`, `:2450-2515`): stages uint8/uint16 TIFF, raw MRC modes 0/1/6 (`s8/s16/u16`), or EER (`u16` when `eer_grouping * (upsampling==-1 ? 4 : 1) <= 65535`) in one `mmap`ped host block, expanding to float + applying gain + accumulating `d_Isum` on device via `convertGainAndAccumulateNativeKernel` (`cuda_movie_session.cu:139-157`, using `__fmul_rn`/`__fadd_rn` to prevent FMA contraction).
  4. **Float host path** (`:2631-2670`): OpenMP parallel frame decode into `Iframes` (`float`), then either `fusedGainAndSumKernel` (`cuda_movie_session.cu:90-113`) or CPU 4096-pixel tiled gain-and-sum (`motioncorr_runner.cpp:2870-2901`).
  5. **Early streaming OOM admission (`#226 D3`)**: when `use_gpu && !early_binning && !movie_session`, `motioncorr_runner.cpp:2526-2588` checks `cudaMemGetInfo` against the streaming Fourier stack + CCF buffers + probed cuFFT C2R work size before reading frames.

### 1.3 Gain Reference, Defect Masking & Hot-Pixel Replacement
- **Gain transformation & caching** — `src/motioncorr_runner.cpp:635-736`, `:2083-2120`, `src/renderEER.h:116-192`:
  - `prepareGainReference()` (`:676-736`) rotates (`0/90/180/270` CW) and flips (`0`, `1=flipY`, `2=flipX`) the gain once. For EER movies with multiplicative `.gain` TIFFs, it now calls `EERRenderer::restoreDetectorRows()` before transforming and persists a real float32 TIFF to `eer_gain.gain` via `writeEerGain()` (`:635-674`), preserving multiplicative semantics (`#258` fix landed in RC1; regular/mixed movies still write `gain.mrc`).
  - `EERRenderer::loadEERGain()` (`renderEER.h:127-192`) treats `.gain` as multiplicative (un-flipping TIFF Y) and all other extensions as count-style (`gain = mean / value`, zero preserved as defect), resizing 4K↔8K as needed.
  - `gainReferenceFor()` caches gain by `(path, is_eer, nx, ny, eer_upsampling)` and increments a global `gain_cache_generation` for device gain retention.
- **Static defect premask & hot-pixel detection** — `src/motioncorr_runner.cpp:1988-2081`, `:2906-3291`, `src/acc/cuda/cuda_movie_session.cu:243-336`:
  - Defect `.txt` (MotionCor2 `x y w h`, strictly parsed in `fillTextDefectMask()` `:5347-5467`; SerialEM `.txt` rejected) + zero gain pixels build a cached `defect_premask` and sorted index list.
  - Mean and std of unaligned sum `Isum` determine `threshold = mean + 6 * std`. On resident CUDA, `sumUnalignedKernel`, `sumSqDevUnalignedKernel` (`__dadd_rn`/`__dsub_rn`/`__dmul_rn` deterministic two-stage reduction), and `collectAboveThresholdKernel` run on GPU with a rigorous floating-point forward-error guard band (`:2951-2964`); any pixel inside the guard band or any reachable Gaussian-fallback defect (`n_ok <= 6`) falls back to the exact host reduction.
  - Replacement (`:3138-3288`): seeds `init_random_generator(random_seed)` per movie (`--seed`, default 1); visits bad pixels in row-major order and frames `0..n_frames-1`. Within `±D_MAX` (`D_MAX = isEER ? 4 : 2`), if `n_ok > 6` valid neighbors exist, draws `pbuf[rand() % n_ok]`; else draws `rnd_gaus(mean/n_frames, std/n_frames)`. Note: `rand()` is platform libc (`#222`).

### 1.4 Forward FFT, Optional Power Spectrum & Global Alignment
- **Forward FFT** — `src/motioncorr_runner.cpp:3323-3412`, `src/acc/cuda/cuda_movie_session.cu:2078-2129`, `src/acc/cuda/cuda_fft_prep.cu:108-176`, `src/jaz/single_particle/new_ft.cpp:360-387`:
  - Early binning (`--bin_factor != 1` without `--no_early_binning`) divides `nx, ny` by `bin_factor` (must be even), sets `prescaling = bin_factor`, bypasses resident CUDA session, and crops full CPU R2C spectra via `cropInFourierSpace()`.
  - Standard path computes 2D R2C FFT normalized by `1/(nx*ny)` (CPU: `dest[i] /= float(nx*ny)`; CUDA: `scaleComplexKernel` multiplies by `1.0f / ((float)nx * ny)`).
  - If `--grouping_for_ps > 0` (`:3417-3519`), downloads `Fframes` if on GPU, sums frame-group Fourier amplitudes, squares/crops/downsamples to `ps_size` (default 512) at `<= 1.4 Å/px`, and writes `_PS.mrc`.
- **Global & patch CCF alignment** — `src/motioncorr_runner.cpp:4870-5090`, `src/acc/cuda/cuda_alignpatch.cu:64-309, 446-752`:
  - **CCF geometry** (`motioncorr_runner.cpp:4898-4914`, `cuda_alignpatch.cu:70-88`):
    - If `ccf_downsample <= 0`, `ccf_requested_scale = sqrt(-log(1e-8) / (2 * scaled_B))` where `scaled_B = bfactor / prescaling^2`.
    - `ccf_nx = findGoodSize(int(pnx * ccf_requested_scale))` (same for `ccf_ny`), clamped to `<= pnx, pny`, forced even. `ccf_scale_x = pnx / ccf_nx`, `ccf_scale_y = pny / ccf_ny`.
    - `search_range = int(50 / max(ccf_scale_x, ccf_scale_y))`, clamped to `<= min(ccf_nx, ccf_ny)/2 - 1`.
  - **B-factor weight** (`motioncorr_runner.cpp:4939-4943`, `cuda_alignpatch.cu:125-128`):
    $$w(x, y) = \exp\!\left(-2 B_{\text{scaled}} \left(\frac{l_y^2}{n_{fy}^2} + \frac{x^2}{n_{fx}^2}\right)\right), \quad n_{fx} = \frac{p_{nx}}{2} + 1,\; n_{fy} = p_{ny}$$
    *(Inherits `#279`: normalizing $x$ by $n_{fx} \approx p_{nx}/2$ instead of $p_{nx}$ gives ~4× stronger damping in X than Y.)*
  - **Iterative sum-of-others loop** (`iter = 1 .. max_iter`, default `max_iter = 5`, `tolerance = 0.5` px):
    1. Reference: $F_{\text{ref}}(y,x) = \sum_{j=0}^{N-1} F_j(l_y, x)$.
    2. Per-frame weighted CCF spectrum: $F_{\text{cc},i}(y,x) = (F_{\text{ref}} - F_i)\, F_i^* \, w(y,x)$, with **DC bin zeroed**: $F_{\text{cc},i}(0,0) = 0$ (`motioncorr_runner.cpp:4977`, `cuda_alignpatch.cu:170-173`, landed in RC1 for `#262`).
    3. C2R inverse FFT: CUDA calls `mc_cuda::projectHermitianColumns()` (`src/acc/cuda/cuda_hermitian.cuh:13-35`, landed in RC1 for `#253`) before `cufftExecC2R`; CPU calls `NewFFT::inverseFourierTransform()` directly (`#266`).
    4. **Integer peak search + shared reflected-peak rule**: searches `[-search_range, search_range]^2` for strict maximum with earliest signed `(y, x)` raster tie-breaking (`motioncorr_runner.cpp:4987-4999`, `cuda_alignpatch.cu:207-238`), then scans earlier indices with `mc_ccf::reflectedPeak()` (`src/ccf_peak.h:25-44`, tolerance `4 * FLT_EPSILON * |peak|`) requiring strict 8-neighbor maxima and point-reflected neighbor agreement.
    5. **Subpixel peak fit** (`motioncorr_runner.cpp:5024-5041`, `cuda_alignpatch.cu:258-279`): separable 3-point parabola evaluated in `double`:
       $$\delta_x = -\frac{1}{2}\frac{v_+ - v_-}{v_+ + v_- - 2 m} \quad \text{if } |v_+ + v_- - 2m| > 10^{-15},\;\text{else } 0$$
       scaled by `ccf_scale_x`, `ccf_scale_y` (note CUDA passes `ccf_scale_x/y` as `float` and writes `float` shifts).
    6. **Origin recentering & phase shift**: subtracts frame 0's shift (`cur[i] -= cur[0]`), accumulates `xshifts[i] += cur_x[i]`, applies Fourier phase ramp `exp(i 2π (x * (-cur_x/pnx) + ly * (-cur_y/pny)))` to frames `1..N-1` (CPU: `shiftNonSquareImageInFourierTransform` `:5244-5300` double `SINCOS` tables; CUDA: `fourierShiftKernel` `cuda_alignpatch.cu:283-309` float `__sincosf`).
    7. **Convergence**: `rmsd = sqrt((sum cur_x^2 + sum cur_y^2) / N) < 0.5` px. Global non-convergence logs a `WARNING:` to `.log` and `stderr` (`:3541-3548`) and continues publishing with the last estimate.
  - **Global IFFT**: CUDA calls `movie_session->computeGlobalInverseFFT()` (`cuda_movie_session.cu:2131-2175`, projecting Hermitian columns before `cufftExecC2R`); CPU skips IFFT if `!need_real_space_before_dw` (`:3613`).

### 1.5 Local Patch Alignment & 3rd-Order Polynomial Fitting
- **Patch geometry** — `src/motioncorr_runner.cpp:3575, 3628-3663`:
  - Active iff `patch_x > 2 && patch_y > 2`. Base sizes `patch_nx = nx / patch_x`, `patch_ny = ny / patch_y`, forced even via `x_start++` (at right/bottom edge) or `x_end--`.
- **CUDA batched local alignment & resident retry** — `src/motioncorr_runner.cpp:3671-4017`, `src/acc/cuda/cuda_movie_session.cu:2225-2586`, `src/acc/cuda/cuda_alignpatch.cu:901-1054`:
  - Pre-admitted via `admitLocalAlignment()` (`#226 D2`).
  - `alignPatchesBatched()` aligns uniform-size patches in chunks (default cap 4 via `MOTIONCORR_PATCH_BATCH`), extracting only CCF frequency windows via `cudaExtractPatchWindow()`.
  - Non-converged patches reset `local_xshifts`/`local_yshifts` to zero (`:3855-3856`, `#69` fix), check `admitPatchRetry()` (`cuda_patch_retry_admission.h`), and retry on device with full patch spectra (`prepareRetrySpectra` + `cudaAlignPatchDevice`, PR `#297`) without PCIe round-trip; recoverable prep failures fall back cleanly while fatal CUDA errors poison and abort the movie.
- **Temporal anchoring** — `src/motioncorr_runner.cpp:4019-4041, 4439-4488`:
  - Calls `interpolateShifts()` with group centers `centers[g] = group_start[g] + group_size[g] / 2.0`.
  - If `--interpolate_shifts` (experimental): recenters interpolated per-frame shifts via `recenterShiftsToFirstFrame()` and records observations at integer `iframe = 0..n_frames-1`.
  - **Default (`!interpolate_shifts`)**: records `local_xshifts[g] - interpolated_xshifts[0]` at `z = middle_frame = group_start[g] + group_size[g] / 2.0`.
- **Polynomial fit & guards** — `src/motioncorr_runner.cpp:4054-4191`, `src/micrograph_model.cpp:35-54`:
  - Model (`ThirdOrderPolynomialModel`): 18 coefficients per axis for basis $\{1, x, x^2, y, y^2, xy\} \otimes \{z, z^2, z^3\}$ with $x = x_{\text{center}}/n_x - 0.5$, $y = y_{\text{center}}/n_y - 0.5$.
  - Requires `n_obs > 18`; solved via Numerical Recipes SVD (`solve()` in `src/matrix2d.h:1291-1326`, singular-value cutoff `EPS = 1e-10`).
  - **Distortion guard (`:4122-4145`)**: evaluates adjacent-pixel finite differences at corners `{(0,0), (1,0), (0,1), (1,1)}` across `z = 0..n_frames-1` against `MAXIMUM_TOLERANCE = 3` px (**bug `#264`: wrong coordinate domain**).
  - **Fit RMSD guard (`:4177-4190`)**: disables local model if `rms_x >= 10` or `rms_y >= 10` px (in original-pixel units).

### 1.6 Dose Weighting, Unwarping, Summation & Outputs
- **Dose weighting (Grant & Grigorieff, 2015)** — `src/motioncorr_runner.cpp:4318-4336, 5130-5240`, `src/acc/cuda/cuda_realspace_dw.cu:62-136`:
  - Voltages restricted to 300, 200, or 100 kV (±2 kV). Frame doses (at end of frame): `doses[i] = mic.pre_exposure + dose_per_frame * (frames[i] + 1)`, divided by `0.8` (200 kV) or `0.64` (100 kV).
  - Critical exposure $N_e(k) = 2(0.245\, k^{-1.665} + 2.81)$ with $k = \sqrt{(l_y/n_{fy})^2 + (x/(2(n_{fx}-1)))^2} / \text{apix}$, weights $w_i = \exp(-D_i / N_e)$, normalized by $\sqrt{\sum_j w_j^2}$ (DC bin weight $= 1/\sqrt{N}$).
  - CPU uses row-symmetry tiled double math (`MOTIONCORR_CPU_DOSE_SYMMETRY`, 2-pass float multiply then divide); CUDA uses `computeDoseNormalizationKernel` + out-of-place `applyDoseWeightKernel` in float, then `projectHermitianColumns` + borrowed `plan_c2r`.
- **Real-space unwarping & summation** — `src/motioncorr_runner.cpp:4490-4860`, `src/acc/cuda/cuda_realspace_dw.cu:43-58, 139-213`:
  - Evaluates local shift `(Lx, Ly)` at `z = iframe`, `(x, y) = (ix/nx - 0.5, iy/ny - 0.5)`, sampling `(ix - Lx, iy - Ly)` via bilinear interpolation; if either axis falls outside `[0, n-1)`, clamps to nearest pixel `(x0, y0)` for **both** axes.
  - CUDA (`cuda_realspace_dw.cu:163-164`) computes `floor((double)ix - (double)x_fitted)` in double (`#259` partial fix), but still evaluates `x_fitted`/`y_fitted` and `fx`/`fy` in float from float-cast per-frame coefficients.
  - Unweighted sum (and optional `_EVN.mrc` / `_ODD.mrc`, 0-indexed even→EVN, odd→ODD) plus DW sum undergo optional late Fourier binning (`binNonSquareImage()`, `:5303-5320`).
- **STAR, MRC & PDF outputs** — `src/motioncorr_runner.cpp:1447-1960`, `src/micrograph_model.cpp:188-305`, `src/metadata_table.cpp:259-268`:
  - Background `OutputWriter` thread overlaps MRC/STAR/EPS writes with movie `N+1` (`--sync_output` disables).
  - `writeModel()` scales local polynomial coefficients by `bin_factor` when `early_binning` is on (`:1550-1558`), and `MetaDataTable::getValueToString()` formats `EMDL_MICROGRAPH_MOTION_COEFF` with `max_digits10` (`metadata_table.cpp:261-268`, `#265` fix).
  - `generateLogFilePDFAndWriteStarFiles()` writes `corrected_micrographs.star` / `corrected_tilt_series.star` and runs concurrent Ghostscript passes for `header.pdf`, `batch.pdf`, and `logfile.pdf` (plus concurrent macOS EPS rendering via PR `#303`).

---

## 2. Complete Catalog of Tracked Issues (`#232–#280`) & Open PRs (`#283–#294`)

> **Critical Audit Finding:** Many GitHub issues remain `[OPEN]` even though full or partial fixes already landed in `v0.1.0-rc1`/`rc2` (`81ef074d`). The table below separates **landed on `main`** from **still open/unmerged**.

### 2.1 Tracked Issues Status on `main` (`031ccc93`)

| Issue | Category | Summary of Defect / Topic | Status on `main` (`v0.1.0-rc2`) |
|---|---|---|---|
| **#253** | CUDA / FFT contract | Sub-pixel shifts & CCF cropping leave `kx=0, nx/2` non-Hermitian; cuFFT 12.8 at 4096² leaks anti-Hermitian part into per-row constant `h(y)` (`7e-4–1e-2` rel). | **FIXED on `main`** (`src/acc/cuda/cuda_hermitian.cuh` called before all 5 cuFFT C2R sites: `cuda_alignpatch.cu:644,1008`, `cuda_realspace_dw.cu:392`, `cuda_fft_prep.cu:255`, `cuda_movie_session.cu:2155`). Issue still open. |
| **#257** | CUDA precision | `findPeakAndInterpolateKernel` evaluated 3-point parabola denominator `vp + vn - 2m` in float, losing curvature on large DC pedestals (up to `0.135 px`). | **FIXED on `main`** (`cuda_alignpatch.cu:268-277` promotes 5 samples & curvature arithmetic to `double`; DC zeroing also eliminates pedestal). Minor residual: `ccf_scale_x/y` & output shifts remain `float`. Issue still open. |
| **#262** | Shared CPU/CUDA numerical | Large CCF DC pedestal (~36,000 vs contrast ~1) quantized float32 CCF peaks to ~0.004, driving S1 local-alignment near-tie flips on both CPU and CUDA. | **FIXED on `main`** (`motioncorr_runner.cpp:4977`, `cuda_alignpatch.cu:170-173` zero CCF `(0,0)` bin before IFFT + shared reflected-peak rule `src/ccf_peak.h`). Reduced 114-movie S1 large-disagreement pairs from 32→0 and backend gate passes from 86→199/228. Issue still open. |
| **#265** | STAR precision | Generic `MetaDataTable` formatter wrote negative coeffs as `%12.5f` (3 sig figs), causing up to `~0.38–0.56 px` error on STAR reload. | **FIXED on `main`** (`src/metadata_table.cpp:261-268` formats `EMDL_MICROGRAPH_MOTION_COEFF` with `max_digits10`). Note: `global_shift` still uses `%12.5f/%12.6f`. Issue still open. |
| **#258** | Shared EER gain | `--gain_rot`/`--gain_flip` on multiplicative `.gain` wrote `gain.mrc`, which `loadEERGain` inverted as count-style (`mean/val`) and lost Y-flip restoration. | **FIXED on `main`, UNVALIDATED vs EPU** (`writeEerGain()` in `motioncorr_runner.cpp:635-736` writes `eer_gain.gain` in detector row order). Manufacturer/real-EPU orientation validation remains outstanding (`docs/release/RC2.md:16`). Issue still open. |
| **#259** | CUDA warp precision | Float source coordinate `ix - x_fitted` rounded tiny inward shifts onto `nx-1`, triggering nearest-pixel border fallback where CPU interpolated. | **PARTIALLY FIXED on `main`** (`cuda_realspace_dw.cu:163-164` uses `floor((double)ix - (double)x_fitted)`). **Residual bug verified** (`docs/post_rc0/v1_stability/release.md:131-169, 603-677`): `polynomialForFrame` & `x_fitted/y_fitted` remain `float`, still causing `5.5–6.6 px` errors on `e10216-08` under identical motion! `drivers/cell.patch` fixes it but is unmerged. |
| **#268** | Solver quality / UX | Global alignment can exhaust `max_iter` without converging (e.g. `e10216-01`, ~600 px drift) and still exit 0 / publish a micrograph. | **PARTIALLY ADDRESSED on `main`** (`motioncorr_runner.cpp:3541-3548` logs `WARNING:` to `.log` and `stderr`). Still exits 0 and publishes with no STAR flag or machine-readable quality report (PR `#285` unmerged). |
| **#238** | S1 campaign | CPU vs CUDA local alignment divergence campaign (S1.1–S1.4). | **PARTIALLY RESOLVED / OPEN**: 228/228 real-movie motion fields now meet `0.020 Å` RMS (worst `0.00255 Å`), and 199/228 pass backend gate; **29/228 still fail max pixel error > 5** (all within 29 px of border due to inherited all-or-nothing border clamp + tiny field/precision diffs). **S1.4 downstream CTF/FSC/B-factor validation (`#61`, `#73`) is still UNRUN.** CUDA local alignment remains experimental. |
| **#264** | Shared bug | Local distortion guard checks polynomial derivatives on `[0,1]^2` instead of centered `[-0.5, 0.5]^2` (`motioncorr_runner.cpp:4122`). | **UNFIXED on `main`!** (PR `#277` open/unmerged.) |
| **#263** | Shared bug | Peak fit extrapolates outside `[-search_range, search_range]` when integer max lies on window edge (no bracketing/concavity check). | **UNFIXED on `main`!** (See also §3.2 below for convex/singularity blow-up.) |
| **#266** | CPU FFT contract | CPU passes non-Hermitian shifted/cropped spectra to `fftwf_execute_dft_c2r` (`new_ft.cpp:397`), relying on undocumented FFTW discard behavior; fractional-Nyquist shift convention unspecified. | **UNFIXED on `main`!** |
| **#232** | Parity audit | Exploratory audit vs RELION `ad0b230`: peak curvature (`#257`), warp border (`#259`), EER gain (`#258`), plus lower-amplification arithmetic diffs (reciprocal FFT scale, float vs double dose-weighting `powf/expf` & single vs two-pass store). | **Partially addressed** (`#257`, `#258`, partial `#259` landed); FFT scale & float dose-weighting arithmetic differences remain by design/unaddressed. |
| **#279** | Algorithmic flaw (HELD) | Alignment B-factor normalizes X by `nfx = pnx/2+1` vs Y by `nfy = pny` (~4× stronger damping in X). Isotropic global weight fixes 5-frame controls but blows up a 20-frame fractional probe (`11.83 px`). | **UNFIXED / HELD on `main`.** Local-only full-width weight (`PR #290`) improves 79/80 census movies without global regression. |
| **#280** | Algorithmic flaw (HELD) | Correlated CCF peak bias under separable 3-point parabola + unstable sum-of-others iteration at small $N$ (`N=5` eigenvalue `-1.196`) + `max_iter=5 / tol=0.5` stopping. | **UNFIXED / HELD on `main`.** Production 9-frame control (`vel0-N9`) still fails 0.20 Å on both backends (`0.210 Å`, `v1_stability/release.md:330-331`). |

### 2.2 Open Experimental & Evidence PRs (`#283–#291, #294`)

| PR | Scope | Key Verified Takeaway | Disposition |
|---|---|---|---|
| **#283** | Docs/oracle for `#265` | Native STAR round-trip oracle on Linux (GCC 13, bit-exact incl. subnormals) & macOS (libc++ rejects subnormal readback). | Superseded in part by RC1's `max_digits10` writer, though macOS subnormal readback & `global_shift` precision remain unaddressed. |
| **#284** | Four-arm CCF DC factorial (`#262`) | 804 Tier B + 519 Tier C evaluations. DC removal improves CPU/CUDA agreement (14/14 movies) and rescues `pedestal32` (250 dropped patches → 0), neutral on other truth pass rates (22–23/100). | Evidence archived; DC removal (`both`) already shipped in RC1. |
| **#285** | Default-off solver quality reports (`#268`) | Atomic per-movie `.quality.json` + run `quality_summary.json` (global convergence/RMSD, local fallback reasons, product identities). CPU tested; **CUDA execution UNRUN**. | Unmerged experimental prototype; good foundation for machine-readable `#268` reporting. |
| **#286** | Global peak/update alternatives (`#279/#280`) | Coupled 2×2 Hessian peak + DC zeroing (`DCb+H2a`) fixes tiny 5-frame K267 failures, but at production scale (4096²×40, 100-movie census) equals baseline (`52/100`, `p=0.76`) outside `pedestal32`. Fixed 0.5 damping is NO-GO. | Falsified at production scale; **do not port to CUDA**. |
| **#287** | Default-off CPU `B2` local nuisance fit | Fits local polynomial at **integer frame times** with free per-patch nuisance intercepts (eliminating the `0.5`-frame bias + frame-0 noise extrapolation). Jumps 80 in-model census movies from **22→68/80 PASS** (80/80 RMS improved, median `-47.5%`). Blocked by 5-frame `noisy` regression (`2.34→3.59 Å`) & `dose4` max tail (`0.29→0.51 Å`). `B2+common-mean` screen is NO-GO. | **Strongest single production-scale accuracy win found**, but needs outlier/endpoint robustness and CUDA/real-data validation. |
| **#288** | CPU/CUDA inverse-CCF boundary diagnostic | Proved forward FFT diffs didn't flip peaks; identical valid spectra diverged on float C2R due to DC pedestal; zeroing DC cut CPU/CUDA subpixel peak diff `2113×` (`0.00966→4.57e-6 px`). | Diagnostic complete; informed RC1 DC zeroing. |
| **#289** | Default-off native CCF DC prototype on C1 | 95/160 Stage C rows run; 65 CUDA rows UNRUN due to B3 timing-line log stop. | Superseded by RC1 (`v1_stability/release.md` completed the full 160-job replay). |
| **#290** | Default-off local full-width CCF weight (`FW`) | Changes local-only x-norm from `nfx` to `pnx` (`#279` local-only). On 80-movie census: **22→41/80 PASS**, improves **79/80** movies, zero pass→fail losses; improves K267 `noisy` (`1.65→1.10 Å`), and combined `B2+FW` improves K267 `noisy` to `0.684 Å` (vs `3.00 Å` baseline), though `pedestal` regressed in `B2FW` without DC zeroing. | Promising v2 opt-in candidate (especially combined with DC zeroing + B2). |
| **#291** | CPU/CUDA difference explanation ledger | Summarizes `0.02 Å` applied-field agreement across K269 (100/100) and Stage C (3/3) with DC `both`. | Evidence only; extended by `docs/post_rc0/v1_stability/release.md` (228/228 real movies). |
| **#294** | November compatibility & accuracy experiments | SCARF inverse crossover recovered 80/80 CPU peaks; real-movie gap localized to local estimation + float DC pedestal; B2 passed low-contrast seed. | Evidence only; predates RC1 merge. |

---

## 3. Additional Untracked Code & Algorithm Defects Found Directly in `src/` on `main`

These issues were verified by direct source inspection on `031ccc93` and are **not currently tracked** (or exceed what existing issues describe):

1. **Wasted full-movie CUDA Global IFFT in global-only dose-weighted mode** (`src/motioncorr_runner.cpp:3575-3592` vs `:3613`, `:4352`):
   - CPU checks `if (need_real_space_before_dw)` (`do_local || !do_dose_weighting || save_noDW || even_odd_split`) and skips the global inverse FFT when false.
   - CUDA (`movie_session->computeGlobalInverseFFT()` and `cudaInverseFFT2D()`) **does not check `need_real_space_before_dw`**. For `--patch_x 1 --patch_y 1 --dose_weighting` (without `--save_noDW`/`--even_odd_split`), CUDA executes `n_frames` full-frame D2D copies + Hermitian projections + C2R FFTs (and full D2H copies on the streaming path!) and then immediately overwrites `d_Iframes` as DW scratch (`consume_real_frames = !pre_dw_sum_needed` at `:4352`).
2. **Unbounded convex/near-zero denominator blow-up in edge peak fitting** (`src/motioncorr_runner.cpp:5024-5039`, `src/acc/cuda/cuda_alignpatch.cu:267-279`):
   - Worse than `#263`'s slight extrapolation: when the integer winner sits on `±search_range` and the outside neighbor exceeds `maxval`, `denom = vp + vn - 2*maxval` can become **positive** (fitting a **minimum**, moving away from the peak) or approach zero (`|denom| = 1e-14 > 1e-15`), producing shift estimates of **millions of pixels**. Neither backend checks `denom < 0` or clamps the subpixel offset to `[-0.5, 0.5]`.
3. **Abrupt Y-axis frequency truncation / Gibbs ringing from factor-of-2 mismatch in `ccf_requested_scale`** (`src/motioncorr_runner.cpp:4900, 4939-4943`, `src/acc/cuda/cuda_alignpatch.cu:74, 125-128`):
   - `ccf_requested_scale = sqrt(-log(1e-8) / (2 * scaled_B))` sets `max_kx = max_ky ≈ 0.5 * ccf_requested_scale * N`. Because X divides by `nfx ≈ N/2` (`#279`) while Y divides by `nfy = N`, at `B=150` the weight hits `1e-8` at the X crop edge, but is **`0.01` (`exp(-4.6)`) at the Y crop edge** — a 1,000,000× discontinuity causing sharp rectangular truncation along Y.
4. **Unvalidated `--bfactor <= 0` triggers Undefined Behavior** (`src/motioncorr_runner.cpp:175, 4900-4902`, `src/acc/cuda/cuda_alignpatch.cu:74-76`):
   - No validation in `read()`/`initialise()`. `--bfactor 0` divides by zero (`+inf` → `int(+inf)` UB); `--bfactor < 0` takes `sqrt(<0)` (`NaN` → `int(NaN)` UB) before `findGoodSize()`.
5. **Latent Y-bounds typo in general-model real-space interpolation** (`src/motioncorr_runner.cpp:4566, 4744`):
   - Both `realSpaceInterpolation_withoutsum()` and `realSpaceInterpolation()` general-model branches write `if (y1 >= ny || y1 >= ny - 1)` instead of `if (y1 >= ny || y0 >= ny - 1)`, erroneously clamping valid interior row `y0 = ny - 2` (`y1 = ny - 1`) to `ny - 1`. (Latent today because `ThirdOrderPolynomialModel` uses the specialized branch, but a trap for any future `MotionModel`.)
6. **Wrong `pre_exposure` logged for tomography tilt series** (`src/motioncorr_runner.cpp:4325` vs `:1090, 4330`):
   - Line 4325 writes `logfile << "Pre-exposure: = " << pre_exposure` (CLI global value, usually `0`) instead of `mic.pre_exposure` (which includes per-tilt `rlnMicrographPreExposure` and is correctly used in dose math at `:4330`).
7. **Missing OpenMP parallelization on CPU even/odd sum accumulation** (`src/motioncorr_runner.cpp:4506-4511`):
   - In `sumUnweightedFrames()`, the total sum loop (`:4502-4505`) has `#pragma omp parallel for num_threads(n_threads)`, while the immediately following `even`/`odd` loop (`:4508-4510`) runs single-threaded.
8. **Half-frame temporal centroid bias (`group_start + group_size / 2.0`) even at `--group_frames 1`** (`src/motioncorr_runner.cpp:4034-4037, 4466`):
   - The true centroid of indices `{s .. s+g-1}` is `s + (g - 1) / 2.0`, not `s + g / 2.0`. At `g = 1`, frame `f` is assigned time `z = f + 0.5` and shifted by `+0.5 * local_shift[1]` via backward extrapolation from `z = 0.5` to `0`, whereas unwarping evaluates at integer `z = f`. (Directly explains the massive 22→68/80 census jump from PR `#287`'s `B2` fix.)
9. **Non-integer `--bin_factor` header pixel-size drift & minor diagnostic bugs**:
   - `nx /= bin_factor` (`:3324, 5305`) truncates to integer while `output_angpix = angpix * bin_factor` (`:2195, 1768`) does not reflect the actual ratio `nx / new_nx`.
   - Minor bugs: distortion guard prints `delta > largest_delta` instead of `largest_delta > MAXIMUM_TOLERANCE` (`:4142`); error typos `--do_own` (`:218`) and `--skip_decet` (`:237`); startup log says `"for global alignment"` (`:405`) even though CUDA accelerates the whole movie.
10. **Unchecked `int` overflow / `NaN` in warp `(int)floor(...)`** (`src/acc/cuda/cuda_realspace_dw.cu:163-164`, `src/motioncorr_runner.cpp:4648-4649, 4819-4820`):
    - If a pathological polynomial produces huge or `NaN` displacements, casting `floor(...)` to `int` is UB and can produce out-of-bounds memory accesses on platforms where `(int)NaN` is `0` or positive.

---

## 4. Realistically, What Else Can We Work On Right Now?

### (A) Release-Blocking Correctness, CPU/CUDA Parity & Qualification (`v0.1.0` Stable)
1. **Merge & qualify the remaining `v0.1.0` correctness fixes (high ROI, small diffs):**
   - **#264 (`src/motioncorr_runner.cpp:4122`, PR `#277`)**: fix the distortion guard domain from `[0, 1]^2` to centered `[-0.5, 0.5]^2` (and fix the error message at `:4142`).
   - **#259 residual (`src/acc/cuda/cuda_realspace_dw.cu:48-58, 151-189`)**: upstream the verified `drivers/cell.patch` double-precision source-cell evaluation (eliminates the `e10216-08` `5.5–6.6 px` identical-motion errors while preserving exact dose oracles). Also check consumer-GPU FP64 cost.
   - **#266 (`src/motioncorr_runner.cpp:3614, 4390, 4981, 5319` / `src/jaz/single_particle/new_ft.cpp`)**: explicitly project Hermitian boundary columns before CPU `fftwf_execute_dft_c2r` so CPU no longer relies on undocumented FFTW behavior.
   - **#263 + convex-edge guard (`motioncorr_runner.cpp:5024-5039`, `cuda_alignpatch.cu:267-279`)**: decide & implement a clean boundary policy (at minimum reject/fallback when `denom >= 0` or `|delta| > 0.5`, preventing multi-million-pixel blow-ups at search-window edges).
   - **Quick hygiene/safety fixes**: validate `--bfactor > 0`, fix `mic.pre_exposure` log (`:4325`), fix latent `y1 >= ny - 1` typo (`:4566, 4744`), guard non-finite shifts before `(int)floor`.
2. **Close the `v0.1.0` qualification & sign-off gaps (`docs/post_rc0/v1_stability/release.md`):**
   - **S1.4 downstream scientific non-inferiority (`#61`, `#73`, `#238`)**: run the preregistered CTF / half-map FSC / relative B-factor comparison between `v0.1.0-rc2` CPU, CUDA, and RELION 5.1 on held-out real datasets (currently **UNRUN** — this is the single biggest blocker to removing "experimental" from CUDA local alignment).
   - **EPU `.gain` orientation validation (`#258`, `RC2.md:16`)**: verify transformed `.gain` orientation against a real manufacturer/EPU acquisition dataset with known asymmetry.
   - **Cross-platform RNG (`#222`)**: replace libc `rand()` in hot-pixel replacement with a deterministic portable PRNG (e.g., splitmix64/PCG) if macOS/Linux byte-parity for `--seed` is desired (fixes `SyntheticRegression` on macOS; requires `#216` compatibility sign-off).
   - **Decide & document `#268` non-convergence policy**: either merge a cleaned-up, CUDA-tested version of PR `#285`'s `.quality.json` / STAR convergence column or formally document warning-only behavior for v0.1.0.
   - **GitHub issue/PR housekeeping**: reconcile & close already-landed issues (`#70`, `#213`, `#214`, `#215`, `#226`, `#253`, `#257`, `#262`, `#265`) with links to RC1/RC2 commits, and close superseded draft PRs (`#241–#284`, `#288–#289`, etc.) out of the 44 open PRs.

### (B) Remaining Performance & Platform Opportunities
1. **Immediate low-hanging fruit (tiny code, measurable gain):**
   - **Skip CUDA global IFFT when `!need_real_space_before_dw`** (`src/motioncorr_runner.cpp:3583-3591`): saves an entire movie's worth of GPU D2D copies + C2R FFTs (and D2H copies on streaming) in global-only DW runs.
   - **Parallelize CPU even/odd sum** (`src/motioncorr_runner.cpp:4508-4510`): add `#pragma omp parallel for num_threads(n_threads)`.
   - **Re-benchmark RC2 native EER clear-per-band (`#304`)** on an isolated GPU lane (RC2 notes host overlap prevented confirming speedup).
2. **CUDA pipeline gaps:**
   - **GPU EER decoding (`#193`, parked PR `#211`)**: EER still decodes on the CPU (61–78% of GPU movie wall time before RC1's CPU optimizations; re-profile post-RC2 `#295/#304` to see if GPU EER decoding is still worth the complexity).
   - **GPU early binning**: currently `--bin_factor != 1` defaults to `--early_binning` and **silently disables `CudaMovieSession` and compact staging**, running global FFT on CPU (`SUPPORT.md:63, 118`). Adding device Fourier-crop during forward FFT would unlock GPU acceleration for the common RELION `--bin_factor 2` super-res workflow.
   - **nvCOMP widening & malformed-stream contract (`#134`, `#138`) / nvTIFF LZW (`#141`)**: `#134` defines malformed-Deflate safety; `#141` (nvTIFF) was NO-GO for RC0 and PR `#298` already accelerated 8-bit LZW on CPU — re-evaluate GPU LZW only if LZW decode remains a bottleneck on real multi-GPU runs.
   - **CUDA architecture portability**: `CMakeLists.txt` defaults to `SM80` (A100); testing/packaging multi-arch (`75;80;86;89;90`) and validating smaller consumer GPUs (8–24 GB VRAM) under the `#226` D1–D3 admission path.
3. **Apple Silicon / Metal backend (`#34`, `#35`, PRs `#46`, `#52`):**
   - No Metal source files exist on `main` (`src/acc/` has `cpu`, `cuda`, `hip`, `sycl` stubs). Work on `#34/#35` remains an exploratory macOS port option if Apple Silicon acceleration is desired alongside the RC2 macOS report improvements.

### (C) Algorithmic Accuracy Improvements (Opt-In `v2` Mode — Post-`v0.1.0`)
The October–December research campaign proved that **backend parity is no longer the main accuracy bottleneck** — the inherited RELION estimator itself fails the `0.20/0.40/0.80 Å` truth contract on **78/100 realistic 40-frame census movies** and on the **9-frame control (`vel0-N9`)**. Real, high-leverage `v2` opt-in work (`--motion_model v2` or feature flags) includes:
1. **Fix the local temporal-centroid + intercept bias (`B2`, PR `#287`)**:
   - Replacing `group_start + group_size / 2.0` + frame-0 linear extrapolation with integer-time fitting + per-patch nuisance intercepts jumped in-model census passes from **22/80 → 68/80** (improving 80/80 movies, median `-47.5%` RMS).
   - **Open blocker to solve first**: understand and cure the small-$N$ (`N=5` noisy) endpoint amplification and `dose4` tail regression (e.g., light temporal regularization / robust IRLS or Huber loss on outlier patch frames, since single remote-peak patch frames currently drag the unweighted L2 cubic fit).
2. **Fix local X-frequency normalization (`FW`, PR `#290`, `#279`)**:
   - Using full-width `pnx` instead of `nfx = pnx/2+1` for local patches improved **79/80** census movies (`22→41/80` PASS) with zero pass→fail losses, and pairs synergistically with `B2` + DC zeroing (note: earlier `B2FW` pedestal regression in PR `#290` occurred *without* RC1's DC zeroing — testing `DC + B2 + FW` together on `main` is an immediate, high-value experiment!).
   - Also address the `ccf_requested_scale` Y-truncation factor-of-2 mismatch (§3.3).
3. **Border interpolation policy (`v1_stability/release.md:107-115, 541-559`)**:
   - All 29/228 remaining real-movie CPU/CUDA image-gate failures happen within 29 px of an image border because the inherited warp discards valid 1D interpolation along one axis whenever the other axis exits `[0, n-1)`. Clamping coordinates independently per axis (`clamp(x_target, 0, nx-1)`) would eliminate those discontinuous 5–534 count jumps cleanly in a `v2` mode.
4. **Robust / weighted local fitting & global drift recovery (`#268`, `#280`)**:
   - Current unweighted L2 SVD lets a single mis-tracked patch frame corrupt the whole micrograph model, and `search_range = 50` + sum-of-others fails on high-drift movies (`e10216-01`, ~12 px/frame). A coarse-to-fine or consecutive-frame pre-alignment pass + IRLS/Huber polynomial fit are well-motivated `v2` upgrades once qualified against the v2 known-motion suite (`docs/motion_diagnostics_v2.md`) and held-out S1.4 reconstructions.

---

[← Back to Research Hub](README.md)
