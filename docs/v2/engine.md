# MotionCorr v2 Engine (`research/nextgen_mc/`)

Rebased onto `#320` (`perf/v2-nextgen-native-20261219`, head `dafdee15`), which itself stacks on `#317` (`research/nextgen-likelihood-mc-20261218`, head `34160a73`). All code lives under `research/nextgen_mc/` with `tools/refine_gain.py` copied from `#315`.

## Architecture

1. **Ingest & defect handling (`io.py`, `defects.py`, `cuda/resident_session.cuh`):**
   - Native C++ TIFF/MRC ingest (`libdeflate` + `libtiff` + LZW + direct-fd streaming MRC) from `#320`.
   - Detects `gain <= 0`, non-finite pixels, exact-zero dead pixels across all frames (even when `gain > 0`, as in the RELION 3.0 K2 tutorial's 2,442 dead pixels), and persistent hot/cold outliers using a masked 3×3 neighbor mean so dead clusters cannot hide their border pixels.
   - All-zero flagging checks negativity across all pixels/frames and uses each 8-connected `raw_az` component's **own valid non-zero boundary ring `∂C`** rather than a fixed window mean, so valid dim specimen regions next to bright ones are not masked from bright neighbors. A component `C` is kept iff `q25(sum_img[∂C]) >= 16.0` (`P(zero | 16) ≈ 1.1e-7`), or `C` contains a full interior `7×7` all-zero core with `q25 >= 4.0` (`P(49/49 zero | 4) ≈ 10^-85`). CPU (`defects.py`) and GPU (`nextgen_mc_cuda.cu`) share this exact sparse component logic.
   - Overflow caps (`max_fraction = 0.01`) are enforced **per class**: `gain_bad` is always repaired regardless of `all_zero`/`hot_cold` counts; `all_zero` or `hot_cold` overflow skips only that class and records `overflow_all_zero` / `overflow_hot_cold`.
   - Missing-data inpainting replaces defect pixels per frame via sparse peel rings from valid 8-neighbors plus 8-pass 4-neighbor Jacobi harmonic relaxation over only defect coordinates (zero-fill spikes and cluster-edge steps eliminated; isolated hot-pixel-only case keeps exact parity with `#320`'s `k_hotpx_replace`). If any defect pixel remains unfilled after `128` peel rings (e.g. a `300×300` NaN block), it is filled with the per-frame mean of remaining finite valid pixels (or returns error `-7` if an entire frame is invalid), so no non-finite values ever survive. The resident batch path (`cli.py:run_movie_batch_cuda`) transfers sparse `(n_bad, 2)` coordinates whenever `n_total > 0` and passes them to Stage 1/2 so tiles with `valid_frac < 0.5` are excluded and remaining tiles are weighted by `valid_frac`.
2. **Stage 0 (Global capture, `#320`):** GPU box-downsampled pyramid + banded/anchor pairwise phase correlation + IRLS Huber + fine leave-one-out Fourier refinement.
3. **Stage 1 (`stage1_weights.py`):** Regularized static fixed-pattern separation (`b_map[defect_mask] = 0`), cropped tile spectra, unbiased cross-frame power spectrum, empirical Fisher weights `W_eff(k)` with:
   - `zero_stripe_axes = True`: zeros `kx = 0` and `ky = 0` detector readout-stripe axes where fixed-pattern gain residuals concentrate (orthogonal to isotropic specimen signal).
   - `radial_gate = "auto"`: enabled for `n_frames <= 10`, requiring `median(S_raw[off-axis radial shell]) > 0` to block pure-noise high-`k` bins from leaking past the per-bin threshold on short movies.
4. **Stage 2 (`stage2_solver.py`):** Direct coupled leave-one-out Fourier-domain likelihood solver over a `5×5` cubic B-spline × relaxation-mode field (`tau ∈ {0.5, 2, 8, 25}` e⁻/Å² + linear drift), Cholesky/Schur-complement MacKay Empirical Bayes, Huber tile-frame IRLS weighted by `tile_valid_frac`, and a convergence-driven inner loop (`max_iters = 80`, `max_iters_per_outer = 32`, `tol_step_px = 1e-4`, `tol_rel_obj = 1e-7` with flat-basin `step_px < 0.02`, early outer stop when `alpha` and `rho_wt` settle; LM damping exhaustion reports `converged = False`, `stop_reason = "stalled"`).
5. **Stage 3 (`stage3_reconstruct.py`):** Single-pass tiled Fourier-exact warp (`384×384` FFT, `32`-px halo, Hann partition-of-unity core) with Grant–Grigorieff dose weighting (`f0_pure`) and unweighted sum, plus exact border-only temporal coverage mask. Each tile core receives one translation evaluated at its centre, so each movie reports `stage3_max_intratile_spread_px` (`max` over tiles and frames of `|u(core corner/edge) − u(tile centre)|`), warns above `0.55 px`, and supports opt-in `--stage3_adaptive_tiles` (default off) to shrink `(fft_size, pad)` down the ladder `(384,32) → (256,32) → (192,32) → (128,16) → (96,16) → (64,16)` until spread `≤ 0.55 px`.

### Stage 3 intra-tile strain bound & adaptive tiles (`512×512×5`, affine expansion, frame-0 gauge, no envelopes)

| Expansion | Default `384/32` spread (px) | `T(0.25 cyc/px)` | `T(0.35 cyc/px)` | Adaptive `(fft/pad)` | Adaptive spread (px) | Adaptive `T(0.35 cyc/px)` |
|---|---:|---:|---:|---|---:|---:|
| `0.00%` | 0.0000 | 1.0000 | 1.0000 | `384/32` | 0.0000 | 1.0000 |
| `0.25%` | 0.5661 | 0.9895 | 0.9796 | `256/32` | 0.340 | ~0.993 |
| `0.50%` | 1.1322 | 0.9591 | 0.9221 | `192/32` | 0.45 | 0.988 |
| `1.00%` | 2.2644 | 0.8511 | 0.7379 | `96/16` | 0.45 | 0.988 |
| `2.00%` | 4.5287 | 0.5712 | 0.4076 | `64/16` | 0.46 | 0.988 |
| `4.00%` | 9.0574 | 0.3012 | 0.2465 | `64/16` | 0.91 | 0.956 |

Warning threshold is set to `0.55 px` (`T(0.35 cyc/px) ≈ 0.980` at `0.25%` expansion, `spread = 0.566 px`).

- **Real 24 tutorial movies (`core = 320`, `frame0`):** `min = 0.0957`, `med = 0.2271`, `mean = 0.3441`, `p90 = 0.3766`, `max = 1.8875 px` (`2/24 > 0.55 px`: `00031` at `1.8875 px` and `00043` at `1.2225 px`; all others `≤ 0.3798 px`).
- **TEST census (`36` movies, `core = 320`, `frame0`):** `30/36 ≤ 0.55 px` (`0.0222–0.3756 px`, overall median `0.3255 px`). Only `exp_r3_doming` (`1.241–1.687 px`, `3/3`) and `outmodel` (`1.510–1.828 px`, `3/3`) exceed `0.55 px`.
- **Cost of `--stage3_adaptive_tiles` on 24 tutorial movies (`4GPUs` GPU 2, quiet load `0.55`):** `9.869 s` (`0.411 s/movie`) default vs `10.417 s` (`0.434 s/movie`, `+0.55 s` / `+5.6%`) with adaptive tiles forced on (`00031`: `384/32 → 96/16`, `spread 1.887 → 0.405 px`, `0.878 → 1.313 s`; `00043`: `384/32 → 192/32`, `spread 1.223 → 0.491 px`, `0.373 → 0.481 s`).
- **Default unchanged:** `DW` median relRMSE vs `v2_candidate3` is `1.02e-7` (`noDW 1.02e-7`; run 2 had `0/24` movies `> 2e-7`; run 1 had one intermittent float-atomic outlier at `1.31e-4`).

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

## Bayesian polishing integration (2026-12-20)

Polishing closes most of v2's pre-polish advantage on the 24 tutorial movies.
With the documented default polishing parameters, v2 finishes above v1 in all
three paired seeds, with a small residual SSNR ratio **1.020 ± 0.016**.

| Contrast | ρ, mean ± SD (3 paired seeds) |
|---|---:|
| v2 / v1, before polishing | 1.1126 ± 0.0122 |
| v2 / v1, after polishing | 1.0204 ± 0.0159 |
| v1 polished / v1 before | 1.2230 ± 0.0104 |
| v2 polished / v2 before | 1.1084 ± 0.0104 |

The polish gains are **+22.3% for v1** and **+10.8% for v2** over their own
pre-polish reconstructions. The residual v2 advantage is uncertain with three
seeds: the seed-mean 95% t interval is **0.981–1.060**, conditional on this dataset
and polishing reference split. These runs do not establish a robust general
advantage after polishing. Mean masked d0.143 improves from 3.154 to 3.113 Å for
v1 and from 3.124 to 3.064 Å for v2.

![Paired-seed SSNR ratios before and after polishing](polish_20261220/summary.svg)

No sign, origin, frame-0 gauge, unit or coefficient-order error was identified.
The spline-to-polynomial export is approximate: median fit RMS is 0.0617 px,
worst-movie RMS 0.597 px, and maximum point residual 3.16 px. These diagnostics
are emitted in each movie's JSON. The smaller relative polish gain for v2 is
consistent with its higher starting SSNR; both arms improve in every seed.

`--write_relion_star` now works in `run_movie_batch_cuda`. It uses the same
polynomial fitter as the per-movie path and defers fitting until the GPU batch
and its pending MRC writes have finished. Only the basis and a copy of the fitted
parameters are retained; resident output-ring arrays are not retained for STAR
emission. The flag changes file names to `<stem>.mrc` (DW) and
`<stem>_noDW.mrc`; it does not change reconstruction. The dataset STAR contains
absolute micrograph and metadata paths so it can be imported from another
RELION project directory. `--refine_gain` still uses the per-movie path.

For the tutorial, generate motion metadata with:

```bash
python3 -m research.nextgen_mc.cli --i movies.star --o MotionCorr_v2 \
  --gainref Movies/gain.mrc --angpix 0.885 --voltage 200 \
  --dose_per_frame 1.277 --dose_weighting --save_noDW --write_relion_star
```

The polishing reader takes the negative of the stored displacement and scales
movie pixels by `movie_angpix / particle_angpix`. The writer stores `D = -u`,
so the initial polishing tracks recover the forward field in particle pixels.
Frame numbers are one-based, the polynomial uses `z = frame - 1`, spatial
coordinates are `x / width - 0.5`, `y / height - 0.5`, and the local polynomial
vanishes at frame 1. Keep the default `frame0` gauge; the reported polynomial fit
residual quantifies the approximation of v2's spline/relaxation field.

For an existing per-arm refinement and its postprocessing STAR:

```bash
relion_motion_refine --i Refine_seed101/run_data.star \
  --f PostProcess_seed101/postprocess.star \
  --corr_mic MotionCorr_v2/corrected_micrographs.star --o Polish/ \
  --s_vel 0.5 --s_div 5000 --s_acc 2 --angpix_ref 1.24453125 \
  --combine_frames --j 12
```

These are the documented default motion parameters; parameter training is
**UNRUN**. Pass the particle pixel size explicitly with `--angpix_ref`: the
reference MRC header says 1.24484 Å/pixel, whereas the extraction used
0.885 × 360 / 256 = 1.24453125 Å/pixel. The default-header attempt was retained
and excluded from the final comparison; a one-movie native smoke run confirms
the explicit setting produces the intended sampling. The 24-movie evaluation uses each arm's own seed-101 reference halves,
particles and CTF estimates, a shared mask, and unchanged original micrographs.
The post-polish refinements retain the reference half-set assignments to avoid
mixing particles between the halves used for polishing. Poses, origins and
normalisation are removed before independent refinement. Matching pre-polish
refinements use the same retained assignments. Seeds 101, 202 and 303 all run on
physical GPU 2 (`GPU-063e5232-7fc5-f1e6-7a0d-260577c4e598`). CPU allocation was
48–71, with the MPI caveat below;
polishing runs concurrently with 12 threads per arm, and pre/post refinements
are paired concurrently, with four threads per MPI worker.
**MPI allocation caveat:** the first eight completed refinements used Open MPI's
socket-binding default, which overrides an outer `taskset`. They are **not clean
CPU-resource passes**; GPU pairing was retained, so their scientific scores are
retained. Two subsequent default-bound seed-202 attempts were stopped and archived
with observed rank masks `0–61` / `62–123`. Remaining runs and the benchmark
launcher now use `mpirun --bind-to none`; live masks are recorded per rank in
`cpu_masks_seed*.json`. Timings are operational records, not a performance
comparison under the assigned CPU allocation.

This measures refinement variation conditional on one polishing reference/split,
not three independent polishing reference splits. The container is the
**RELION 5.x accelerated build**; it receives explicit
`--env CUDA_VISIBLE_DEVICES=2 --env CUDA_DEVICE_ORDER=PCI_BUS_ID` despite
`--cleanenv`.

Native build and all **39/39 tests PASS**, with zero skips, including independent
per-movie/batch motion-model agreement, identical serialized STARs for the same
model, duplicate stems, manifest resolution and non-dose-weighted output. The
expanded batch regression fails on `79e233a6` because it lacks the new flag.
Existing refinement-scoring tests also PASS (12/12) after the MPI launcher fix.
Here relRMSE is `||candidate − reference||₂ / ||reference||₂`.
Across all 48 tutorial outputs, the final flag-on/default comparison has median
relRMSE `1.94e-8`, maximum `3.03153e-5`; a repeat with the flag off has median
`1.95e-8`, maximum `3.03153e-5`. An earlier synchronous-fit implementation had a
`5.28e-5` outlier; that evidence is retained. No numerical tolerance was changed.

Both polishing arms completed with exit code 0, all 4,452 particles and the
intended pixel size (v1: 637.6 s; v2: 619.7 s, concurrent, 12 threads each).
The container lacks Ghostscript, so its diagnostic PDF is empty; particle STAR
and MRCS outputs are present. All 12 refinements and postprocessing steps exited
0. Full curves, per-seed scores, command receipts and drivers are retained in
`docs/v2/polish_20261220/`; full outputs and logs are under the allocated
`/mnt/clathrin/alex-research-20261219/polish/` scratch tree. Completed parity-control
MRCs are archived losslessly as `.mrc.gz`; `compressed_artifacts.json` records
byte-identical restoration hashes. Scientific particle and map outputs remain
uncompressed.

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
- **Speed on `#320 dafdee15`:** factoring `base_tile_w²` (exact equality check `rho_wt != bw[:, None]`) into `build_fisher_hessian`'s Kronecker Gram matrix (`82.6 → 9.7 ms` × 3 outer rounds), counting `tile_valid_frac` from sparse defect coordinates (`23.5 → 0.08 ms`), using sparse boundary-ring component classification, and keeping `d_def_*` buffers persistent on `MovieGPUSession` brings 24 tutorial movies end-to-end to **`11.155 s` (`0.465 s/movie`, steady-state `0.295–0.389 s/movie`)** at `4GPUs` load `6.49` (`10.438 s` / `14.173 s` prior to the boundary-ring update at load `29.49`). 36 TEST movies ran in `54.8 s` prior to the speedup. For the paired, quiet-host comparison with `v1` see `docs/v2/README.md`.

### 4. Verification & convergence

- **Unit tests:** 36/36 pass on `4GPUs` GPU 2 (`test_nextgen_mc.py`: 14/14 from `#320`; `test_v2_engine.py`: 22/22 covering defect detection, Poisson guard, dim-patch in `λ=20` bright background + contrast dead-cluster test, large `300×300` NaN block fallback, per-class overflow independence, harmonic inpainting, K2 dead-cluster anchoring elimination, raw CPU vs resident GPU defect parity on 0.8-count + 400-px cluster, native batch `defect_mask` pass-through, unique LOO gain stems, tile validity weighting, exact Hessian tiny-perturbation test, Stage 2 convergence criterion, LM stall reporting, radial-gate `10`/`11` boundary + empty off-axis shell, RELION STAR/MRC round-trip, and attribution helpers).
- **Convergence:** 60/60 synthetic DEV+TEST movies converge (`conv = True`), including `exp_r3_doming-d05-s00` (`0.1412 Å`, `T_inband 0.9953`). On the 24 real tutorial movies, `v2_candidate2` (`3ff318e7`) achieved **24/24 converged**; `v2_candidate3` converged on 23/24 (`20170629_00031_frameImage` hit `max_iters = 80`, `alpha = 2.8`, benign `Δθ ≈ 0.0026`).
- **`v2_candidate3` vs `v2_candidate2` (24 tutorial movies):** switching to the boundary-ring `all_zero` test changed `n_all_zero` by `1–7` borderline pixels on `15/24` movies (`stat_exact = 9/24`), moving outputs well beyond the run-to-run floor (below) (`max_dw_relRMSE = 2.619e-03`, `max_nd_rr = 4.298e-03`), so `evalRefine/arms/v2_candidate3` is produced and validated separately.

## Limitations & Open Risks

- **Single real dataset:** 24 K2 200 kV tutorial movies (`4,452` particles). LOO gain refinement (`--refine_gain`) may help on larger sessions (`M ≳ 200–500`) where broadband gain SNR rises; leave off by default until tested there.
- **Floating-point atomic non-determinism:** float atomics in frame statistics, Stage 2 objective accumulation, and `#320`'s `k_stage3_overlap_add` make outputs differ between identical runs, so they are not bit-identical across repeats. Two identical runs of the 24 tutorial movies (`4GPUs` GPU 0) differ by median DW relRMSE `2.0e-8`, but by `2–3e-5` on 2/24 movies (`00046`, `00028`), where the noise flips a discrete decision (e.g. `stage0_fine_iters` 7↔8). Compare candidates against that floor, not against `1e-7`.
- **Velocity-blur envelope:** `use_velocity_blur = False` by default based on 24 moderate-drift K2 movies; benchmark on high-flux/high-drift K3 or Falcon 4 datasets before changing default.
- **`--refine_gain` CLI mode:** still uses the per-movie loop. `--write_relion_star` now supports the resident batch driver; see the polishing integration above.
