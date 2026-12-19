# MotionCorr v2 Engine (`research/nextgen_mc/`)

Rebased onto `#320` (`perf/v2-nextgen-native-20261219`, head `dafdee15`), which itself stacks on `#317` (`research/nextgen-likelihood-mc-20261218`, head `34160a73`). All code lives under `research/nextgen_mc/` with `tools/refine_gain.py` copied from `#315`.

## Architecture

1. **Ingest & defect handling (`io.py`, `defects.py`, `cuda/resident_session.cuh`):**
   - Native C++ TIFF/MRC ingest (`libdeflate` + `libtiff` + LZW + direct-fd streaming MRC) from `#320`.
   - Detects `gain <= 0`, non-finite pixels, exact-zero dead pixels across all frames (even when `gain > 0`, as in the RELION 3.0 K2 tutorial's 2,442 dead pixels), and persistent hot/cold outliers using a masked 3×3 neighbor mean so dead clusters cannot hide their border pixels.
   - All-zero flagging checks negativity across all pixels/frames and uses local evidence rather than the whole-image mean, reducing false positives in dim specimen regions: Seed A requires a local `15×15` (`r = 7`) mean total count (over non-`gain_bad` pixels, including zeros) `>= 16.0`; Seed B requires a full interior `7×7` (`49` px) window of `100%` exact-zero pixels followed by 8-connected growth into adjacent exact-zero pixels (catches dense dead clusters even on lower-dose movies). At total count `16.0` the per-pixel Poisson zero probability is `exp(-16) ≈ 1.1e-7`, and for a full `7×7` window at `0.05 e⁻/px × 10` frames it is `exp(-24.5) ≈ 2.3e-11`, so occasional false positives in rare extreme-low-count regions remain theoretically possible though suppressed.
   - Overflow caps (`max_fraction = 0.01`) are enforced **per class**: `gain_bad` is always repaired regardless of `all_zero`/`hot_cold` counts; `all_zero` or `hot_cold` overflow skips only that class and records `overflow_all_zero` / `overflow_hot_cold`.
   - Missing-data inpainting replaces defect pixels per frame via sparse peel rings from valid 8-neighbors plus 8-pass 4-neighbor Jacobi harmonic relaxation over only defect coordinates (zero-fill spikes and cluster-edge steps eliminated; isolated hot-pixel-only case keeps exact parity with `#320`'s `k_hotpx_replace`). The resident batch path (`cli.py:run_movie_batch_cuda`) downloads `defect_mask` whenever `n_total > 0` and passes it to Stage 1/2 so tiles with `valid_frac < 0.5` are excluded and remaining tiles are weighted by `valid_frac`.
2. **Stage 0 (Global capture, `#320`):** GPU box-downsampled pyramid + banded/anchor pairwise phase correlation + IRLS Huber + fine leave-one-out Fourier refinement.
3. **Stage 1 (`stage1_weights.py`):** Regularized static fixed-pattern separation (`b_map[defect_mask] = 0`), cropped tile spectra, unbiased cross-frame power spectrum, empirical Fisher weights `W_eff(k)` with:
   - `zero_stripe_axes = True`: zeros `kx = 0` and `ky = 0` detector readout-stripe axes where fixed-pattern gain residuals concentrate (orthogonal to isotropic specimen signal).
   - `radial_gate = "auto"`: enabled for `n_frames <= 10`, requiring `median(S_raw[off-axis radial shell]) > 0` to block pure-noise high-`k` bins from leaking past the per-bin threshold on short movies.
4. **Stage 2 (`stage2_solver.py`):** Direct coupled leave-one-out Fourier-domain likelihood solver over a `5×5` cubic B-spline × relaxation-mode field (`tau ∈ {0.5, 2, 8, 25}` e⁻/Å² + linear drift), Cholesky/Schur-complement MacKay Empirical Bayes, Huber tile-frame IRLS weighted by `tile_valid_frac`, and a convergence-driven inner loop (`max_iters = 80`, `max_iters_per_outer = 32`, `tol_step_px = 1e-4`, `tol_rel_obj = 1e-7` with flat-basin `step_px < 0.02`, early outer stop when `alpha` and `rho_wt` settle; LM damping exhaustion reports `converged = False`, `stop_reason = "stalled"`).
5. **Stage 3 (`stage3_reconstruct.py`):** Single-pass tiled Fourier-exact warp (`384×384` FFT, `32`-px halo, Hann partition-of-unity core) with Grant–Grigorieff dose weighting (`f0_pure`) and unweighted sum, plus exact border-only temporal coverage mask.

## Evidence-Backed Defaults

| Option | Default | Basis |
|---|---|---|
| `defect_mode` | `"mask_inpaint"` | `+2.7%` 3D SSNR over `#317` `nextgen` on 5 paired RELION refinement seeds (`eng_ng_defects` vs `nextgen`: `1.027 ± 0.006`, 5/5 wins; `1.126 ± 0.010` vs `v1`). Eliminates K2 dead-cluster zero-shift anchoring. |
| `--refine_gain` (LOO) | `False` | Opt-in only. Hurts 3D SSNR vs raw `gain.mrc` (`eng_ng_defects_gain` vs `eng_ng_defects`: `0.989 ± 0.004`, raw gain wins 5/5 seeds) on 24 K2 movies, though it cuts out-of-sample 2-fold CV fixed-pattern power to `60.5%` (`87.7%` clean, `35.2%` col, `27.7%` row). |
| `use_velocity_blur` / `use_uncertainty_envelope` | `False` (`f0_pure`) | Pure GG DW beat full matched filter on `#317` real-data LOMO (`FSC(4–2.8 Å) 0.3700` vs `0.3675`). |
| `output_gauge` | `"frame0"` | Exact natural gauge for RELION `ThirdOrderPolynomialModel` (local model vanishes at `z = 0`, so `frame0` has zero unrepresentable spatial offset at frame 1). |
| `zero_stripe_axes` | `True` | Held-out TEST `defect_gain` `0.88× → 0.59×` v1 RMS and `defect_k2_combo` `0.94× → 0.62×` v1 RMS; zero regression on clean movies. |
| `radial_gate` | `"auto"` (`n_frames <= 10`) | Held-out TEST `frames5` `1.10× → 0.97×` v1 RMS (fixes the `#317` regression); leaves `≥ 24`-frame movies unchanged. |
| `use_dose_envelope_in_align` | `True` | Matches `#317` real-data config. |
| `remove_fixed_pattern` | `True` | Isolates static residual pattern; vanishes identically at zero motion. |

## Outputs (`relion_io.py`, `cli.py`)

- **Micrographs:** 2D float32 MRC2014 (`<stem>.mrc` DW and `<stem>_noDW.mrc` unweighted in `--write_relion_star` mode; `<stem>_DW.mrc` and `<stem>.mrc` in default `#320` batch mode), correct pixel size in header.
- **Per-movie motion STAR (`# version 50001`):** `data_general`, `data_global_shift` (in chosen gauge), `data_local_motion_model` (best-fit 18 X + 18 Y `ThirdOrderPolynomialModel` coeffs matching `src/micrograph_model.cpp`, `z = frame - 1`, `u = ix/nx - 0.5`, `v = iy/ny - 0.5`, zero at `z = 0`, fit RMS/max residual reported in JSON).
- **Dataset STAR:** `corrected_micrographs.star` (`data_optics` + `data_micrographs` with `rlnAccumMotionTotal/Early/Late` in Å).
- **RELION 5 validation (`eng_ng_defects`):** `relion_star_handler` (`corrected_micrographs.star` and motion STAR), `ctffind` (4.1.14 on MRC2014 header), and `relion_motion_refine --corr_mic` all exit `0`.

## Key Results

### 1. Real-data 2×2+ attribution (PR #322 full RELION 5 refinement, 24 tutorial K2 movies, 5 seeds)

From `docs/v2/eval_refinement.md` (`refinement-benchmark`, `c0c2ced8`; arms generated from commit `16ad3c97`):

| Arm | ρ vs `v1` (LOMO ± SE) | ρ vs `v1` (p5 ± SD) | ρ vs `nextgen` (p5 ± SD) | % `nextgen` gain (LOMO / p5) |
|---|---:|---:|---:|---:|
| `v1` | 1.0000 | 1.0000 | 0.9137 ± 0.0049 | 0% / 0% |
| `v1_cubic` | 1.0292 ± 0.0142 | 1.0286 ± 0.0053 | 0.9404 ± 0.0085 | 29% / 31% |
| `eng_v1field_ngwarp` | 1.0444 ± 0.0286 | 1.0318 ± 0.0065 | 0.9446 ± 0.0062 | 44% / 34% |
| `eng_ngfield_bilinear` | 1.0803 ± 0.0238 | 1.0776 ± 0.0059 | 0.9838 ± 0.0046 | 80% / 83% |
| `eng_ngfield_cubic` | 1.1027 ± 0.0274 | 1.1002 ± 0.0102 | 1.0040 ± 0.0042 | 102% / 107% |
| `nextgen` (`#317`) | 1.1004 ± 0.0227 | 1.0936 ± 0.0060 | 1.0000 | 100% / 100% |
| `eng_ng_defects` | **1.1279 ± 0.0293** | **1.1263 ± 0.0104** | **1.0270 ± 0.0055** | **127% / 135%** |
| `eng_ng_defects_gain` | 1.1132 ± 0.0302 | 1.1139 ± 0.0067 | 1.0156 ± 0.0058 | 113% / 122% |

Summary: Stage 2's displacement field supplies ~80% of `nextgen`'s gain over `v1`. Cubic B-spline matches Stage 3's tiled Fourier warp (`0.996–1.004`), so Stage 3 stays for its `#320` native GPU throughput. Defect masking/inpainting with raw `gain.mrc` adds a further `+2.7%` SSNR (5/5 seeds).

### 2. Fixed-pose `0.485 px` offset diagnosis

Cross-correlating `_noDW.mrc` sums on a 5×5 patch grid (movies `00021`–`00024`) rules out a pixel-center or Stage 3 gauge bug:

- `eng_v1field_ngwarp` vs `v1`: `dx_mean = -0.0008 px`, `dy_mean = +0.0009 px`, `rms = 0.0028 px`.
- `nextgen`, `eng_ngfield_bilinear`, and `eng_ngfield_cubic` vs `v1`: spatial mean near zero (`dx_mean = +0.030 px`, `dy_mean = -0.009 px`), spatial spread `dx_std = 0.61 px`, `dy_std = 0.50 px` (`rms = 0.79 px`), forming a radial expansion/doming pattern from the micrograph center.

The offset is therefore the genuine difference between `nextgen`'s continuous early-jump local field and `v1`'s polynomial model on `frame0`, not a Stage 3 resampling defect. Forcing `nextgen` pixels to match `v1`'s local frame would discard the field improvement; independent per-arm refinement removes this bias directly.

### 3. Held-out known-motion truth census (PR #319, commit `3ff318e7` / `95a166c2`)

Scored **twice** on TEST (`36` movies, `14` classes; 1st evaluation at `95a166c2`, 2nd evaluation at `3ff318e7` driven solely by review fixes #1–#6, not tuning; both produce identical scores across all 14 classes):

- **TEST overall:** `v2_candidate2` RMS(r) **`0.1031 Å` (`0.59×` v1)**, `B_mot` **`0.491 Å²` (`0.31×` v1)** vs `#317` `nextgen` `0.1105 Å` (`0.63×` v1), `0/36` failures. Beats `v1` in **14/14 classes**.
- Target classes vs `#317`:
  - `defect_gain`: `0.1624 → 0.1089 Å` (`0.88× → 0.59×` v1).
  - `defect_k2_combo`: `0.1791 → 0.1185 Å` (`0.94× → 0.62×` v1).
  - `frames5`: `0.2299 → 0.2026 Å` (`1.10× → 0.97×` v1).
- **DEV overall (24 movies):** `0.0740 Å` (`0.43×` v1) vs `#317` `0.0738 Å` (`0.43×` v1), `T_inband 1.0007`, `T_hi 0.9973`, `0/24` failures.
- **Speed on `#320 dafdee15`:** after factoring `base_tile_w²` into `build_fisher_hessian`'s Kronecker Gram matrix (`82.6 → 9.7 ms` × 3 outer rounds), counting `tile_valid_frac` from sparse defect coordinates (`23.5 → 0.08 ms`), switching `k_defect_grow_az_step` to sparse `raw_az` coordinates (`k_defect_grow_az_sparse`), making `d_def_*` scratch buffers persistent on `MovieGPUSession`, and transferring sparse `(n_bad, 2)` coordinates (`5.51 → 0.02 ms`), 24 tutorial movies run end-to-end in **`10.438 s` (`0.435 s/movie`)** cold / **`14.173 s` (`0.591 s/movie`)** rep 2 / **`15.031 s` (`0.626 s/movie`)** initial (`4GPUs` load `22.6–29.5`, down from `27.28 s` / `16.48 s` unoptimized; steady-state `0.309–0.342 s/movie`). Two consecutive identical runs of the same binary differ by `max DW relRMSE = 1.048e-07` (`0/24` SHA-256 identical) due to float32 `atomicAdd` order in `#320`'s `k_stage3_overlap_add`; against `v2_candidate2`, `max DW relRMSE = 1.054e-07` (same ~1 ULP noise floor, identical `defect_stats`/`iters`/`alpha`/`B_mot` on all 24 movies). 36 TEST movies ran in `54.8 s` prior to the speedup.

### 4. Verification & convergence

- **Unit tests:** 32/32 pass on `4GPUs` GPU 2 (`test_nextgen_mc.py`: 14/14 from `#320`; `test_v2_engine.py`: 18/18 covering defect detection, Poisson guard, dim-patch negative control, per-class overflow independence, harmonic inpainting, K2 dead-cluster anchoring elimination, raw CPU vs resident GPU defect parity on 0.8-count + 400-px cluster, native batch `defect_mask` pass-through, unique LOO gain stems, tile validity weighting, Stage 2 convergence criterion, LM stall reporting, radial-gate `10`/`11` boundary + empty off-axis shell, RELION STAR/MRC round-trip, and attribution helpers).
- **Convergence:** 60/60 synthetic DEV+TEST movies converge (`conv = True`), including `exp_r3_doming-d05-s00` (`0.1412 Å`, `T_inband 0.9953`). On the 24 real tutorial movies, `v2_candidate2` (`3ff318e7`) achieves **24/24 converged** (including `20170629_00031_frameImage` at `iters = 78`, `alpha = 2.8`).
- **`v2_candidate2` vs `v2_candidate` (24 tutorial movies):** `0/24` payload-hash identical, `max_dw_relRMSE = 2.838e-03`, `max_nodw_relRMSE = 5.080e-03` (median DW relRMSE `~3.4e-4`), reflecting the `defect_mask` tile-validity weighting fix (#5).

## Limitations & Open Risks

- **`v2_candidate2` refinement score pending:** the 5 attribution arms were generated from `16ad3c97` (pre-`#320` rebase, without `zero_stripe_axes`/`radial_gate`). Both `evalRefine/arms/v2_candidate` (`95a166c2`) and `evalRefine/arms/v2_candidate2` (`3ff318e7`, with review fixes #1–#6) are validated; score `v2_candidate2` because outputs differ from `v2_candidate`.
- **Single real dataset:** 24 K2 200 kV tutorial movies (`4,452` particles). LOO gain refinement (`--refine_gain`) may help on larger sessions (`M ≳ 200–500`) where broadband gain SNR rises; leave off by default until tested there.
- **Float32 `atomicAdd` non-determinism:** `#320`'s `k_stage3_overlap_add` accumulates overlapping tiles with float32 `atomicAdd`, so identical repeated runs differ by `~1.05e-7` relRMSE (not bit-identical SHA-256).
- **Velocity-blur envelope:** `use_velocity_blur = False` by default based on 24 moderate-drift K2 movies; benchmark on high-flux/high-drift K3 or Falcon 4 datasets before changing default.
- **`--write_relion_star` and `--refine_gain` CLI modes:** currently route through the single-movie/non-overlapped loop (still using CUDA if enabled) rather than `run_movie_batch_cuda`.
