# Second-detector evaluation: K3 apoferritin (EMPIAR-10579)

## Current result

**Fixed v2 wins against diagnostic-selected grouped v1 on this K3 set:**
**ρ = 1.6654 ± 0.0271 SD** over three paired seeds, with a two-sided 95%
Student-t interval **[1.5980, 1.7328]** and gains in **3/3 seeds**. Mean gold-standard
d₀.₁₄₃ is **2.185 Å versus 2.443 Å**. The required null and 20%-noise controls pass
unchanged. The 64-fold LOMO ratio is **1.7087 ± 0.1643 SE** (z = +4.31); its 95% interval is **[1.3803, 2.0370]**.

The fair baseline is the pinned v1 binary with `--group_frames 4`, chosen only
from its own local-trajectory diagnostics: 5/5 valid probes versus 3/5 with
grouping 3, before any grouped CTF or 3D endpoint. Full production has **1/64
local-fit fallbacks versus 42/64** for ungrouped v1. The secondary comparison
against default v1 is **ρ = 1.7193 ± 0.0254 SD**, LOMO **1.8158 ± 0.1646 SE**.
Thus diagnostic-selected grouping reduces the reported advantage modestly and
does not account for the fixed-v2 gain. This is a quality result on one fixed
acquisition; observed correction wall time is higher for fixed v2.

**FAIL for the unfixed v2 defaults on this K3 set.** Across 64 movies,
CTFFIND's mean fit limit is **23.73 Å for v2 versus 3.52 Å for v1** (mean
cross-correlation 0.0325 versus 0.1414). No useful v2 refinement was launched.
The failure is in Stage 0 capture: weak individual-frame correlations choose
unrelated noise peaks, whose inconsistent graph produces thousand-pixel shifts.
It is not a TIFF, gain, binning or broad defect-mask error.

## Capture fix and validation

A Stage 0-only adaptive temporal-pooling fix has passed capture validation. It activates
when a frame's median incident-edge residual exceeds two reduced-grid pixels,
pools adjacent frames by factors 2, 4, 8, … until the graph is consistent, and
interpolates back before the existing individual-frame fine refinement. It adds
no displacement limit. A graph still inconsistent with fewer than four groups
fails explicitly. Defaults in the other stages are unchanged. The engine files
shared with the performance track are `stage0_global.py` (capture only) and
`pipeline.py` (two diagnostic JSON fields only).

The new independent #319 Poisson known-motion regression (76 frames,
69/76 e⁻/Å²/frame, 0.7988 Å/pixel, 512² unit grid, real exponential drift and local
deformation) changes Stage 0 RMS error from **74.34 px to 0.402 px**, using groups
of four; maximum error falls from 152.98 to 0.773 px. A weak zero-motion regression
also fails before the fix. The existing 78 px drift test passes. Benchmark runner tests (including real HTTP range/atomic-publication controls):
**30 PASS**; expanded native engine suite: **44 PASS, no
skips**. The full K3 geometry/dose synthetic probe (2046 × 2880 × 76,
texture RMS 0.01, the same independent generator) reduces Stage 0 RMS error
**420.87 → 0.851 px**, maximum 790.68 → 1.773 px, using groups of eight. The
remaining subpixel/early-frame error is retained, not presented as exact recovery.

| Set | Pooling trigger | Incoherent capture failures | Output comparison |
| --- | ---: | ---: | --- |
| Tutorial | 0/24 | 0/24 | 48 payloads: maximum relRMSE 1.9974e-8 against `v2_candidate3` |
| DEV census | 0/24 | 0/24 | Stage 0 exactly unchanged; maximum payload relRMSE 1.9190e-8 against `final_truth/dev` |
| TEST census | 0/36 | 0/36 | Stage 0 exactly unchanged; maximum payload relRMSE 2.1153e-8 against `final_truth/test` |
| K3 diagnostic movies | 3/3 | 0/3 | All use groups of four; CTF fits 3.31–3.52 Å |
| Full K3 subset | 64/64 | 0/64 | All 64 Stage 2 runs converged; all three paired refinements complete |

The tutorial's unfixed repeat floor is 1.9984e-8; the strict acceptance limit
remains **3e-5**. No trigger fired on either synthetic census, so **no fourth
TEST scoring was performed**. Census execution compared numerical outputs with
retained outputs; it did not score against hidden truth. Receipts:
[census](eval_dataset2_20261220/capture_census.json),
[tutorial parity](eval_dataset2_20261220/tutorial_capture_parity.json),
[matched truth](eval_dataset2_20261220/matched_truth_capture.json),
[native tests](eval_dataset2_20261220/failure_native_integration.log).

The experiment uses 64 movies and 3,365 deposited particles. Downloaded movie
payload is 20.143 GB (plus gain, coordinates and reference), with URL/byte/hash
receipts in [input_checksums.json](eval_dataset2_20261220/input_checksums.json). The fixed v2 arm
is versioned separately as `v2_capture_fix` (engine `288e6381`); unfixed outputs
and failures remain retained. Its 64 movies use group sizes 4, 8 or 16; the
complete per-movie receipt is
[fixed_arm_summary.json](eval_dataset2_20261220/fixed_arm_summary.json).


## Refinement results

The predeclared band is 8–2.5 Å. Seed spread below is sample SD; LOMO uncertainty
is jackknife SE on seed 101, conditional on that arm's full-data poses. The same
3,365 particle identities, extraction order, half assignments and mask are used.

| Comparison | Paired-seed ρ, mean ± SD | 64-fold LOMO ρ ± SE | LOMO z versus 1 |
| --- | ---: | ---: | ---: |
| **Fixed v2 / grouped v1 (primary)** | **1.6654 ± 0.0271** | **1.7087 ± 0.1643** | **+4.31** |
| Fixed v2 / default v1 (secondary) | 1.7193 ± 0.0254 | 1.8158 ± 0.1646 | +4.96 |
| v1 rerun / v1 | 1.0000 ± 0.0006 | 0.9991 ± 0.0025 | −0.36 |
| v1 + 5% noise / v1 | 0.9591 ± 0.0124 | 0.9430 ± 0.0239 | −2.38 |
| v1 + 20% noise / v1 | 0.8203 ± 0.0146 | 0.8200 ± 0.0365 | −4.93 |

Primary ρ by seeds 101/202/303: **1.6351 / 1.6735 / 1.6875**. The null gate is
absolute z ≤ 2; the 20%-noise gate is z ≤ −3. Both pass. The 5% control is
reported without an acceptance threshold. The two v1 correction runs are
bitwise identical on all 128 image payloads; the tiny 3D differences measure
refinement numerical variation. The positive controls have empirical added
variance 0.0499996 and 0.199993 times image variance.

| Arm | d₀.₁₄₃ (Å), mean ± SD | Auto-B (Å²), mean ± SD |
| --- | ---: | ---: |
| Fixed v2 | 2.1849 ± 0.0187 | −43.36 ± 0.20 |
| Grouped v1 | 2.4425 ± 0.0358 | −54.30 ± 2.05 |
| Default v1 | 2.4116 ± 0.0228 | −48.59 ± 0.19 |
| v1 rerun | 2.4116 ± 0.0228 | −48.60 ± 0.24 |
| v1 + 5% noise | 2.4199 ± 0.0536 | −49.04 ± 1.27 |
| v1 + 20% noise | 2.4598 ± 0.0865 | −49.20 ± 1.15 |

Grouping improves availability of local fits. Its observed band-SSNR ratio
against default v1 is 1.0295 ± 0.0187 SD; d₀.₁₄₃ and Auto-B are worse here.
Baseline choice remains frozen from the
pre-refinement diagnostic; no movie or particle is removed afterwards.

![Paired K3 quality comparisons](eval_dataset2_20261220/refinement_comparison.png)

The gain survives phase randomisation and appears in unmasked FSC. The following
are means over three seeds in the **3–2.5 Å** band, entirely beyond every
randomisation cutoff. Cutoffs are 5.557 Å for default v1, 5.557–6.390 Å for grouped
v1, and 3.873 Å for fixed v2. The broader 4–2.8 Å band overlaps the fixed-v2 cutoff
and must not be interpreted as wholly phase-randomised.

| Arm | Corrected FSC | Unmasked FSC | Masked FSC | Phase-randomised masked FSC |
| --- | ---: | ---: | ---: | ---: |
| Default v1 | 0.3801 | 0.1118 | 0.3773 | −0.00453 |
| Grouped v1 | 0.3583 | 0.1043 | 0.3588 | 0.00091 |
| Fixed v2 | 0.5659 | 0.2184 | 0.5667 | 0.00181 |

CTFFIND mean / median fit limits are default v1 **3.519 / 3.408 Å**, grouped v1
**3.718 / 3.368 Å**, and fixed v2 **3.311 / 3.298 Å**. One 25 Å grouped-v1 CTF
outlier remains in the census. CTFFIND is secondary; it neither selects grouping
nor filters particles or movies for the comparison.

| Correction engine | CLI wall s/movie, mean / median | Actual resources |
| --- | ---: | --- |
| Default v1 | 1.365 / 1.300 | GPU 1; CPUs 24–47; eight threads |
| Grouped v1 | 1.571 / 1.583 | GPU 3; CPUs 72–119; eight threads |
| Unfixed v2 (failed) | 1.646 / 1.609 | GPU 1; CPUs 24–47 |
| Fixed v2 | 4.857 / 4.756 | GPU 1; CPUs 24–47 |

These are shared-host descriptive times, excluding common gain/bin conversion.
Grouped v1 has a different GPU/CPU allocation; these are not controlled throughput
or speedup claims. All devices are NVIDIA A100 80GB PCIe. The engine files are
unchanged since `288e6381`; subsequent commits contain harness/reporting work.

Receipts: [primary fair contrast](eval_dataset2_20261220/fair_results.json),
[six-arm ledger](eval_dataset2_20261220/results_with_grouped.json),
[phase checks](eval_dataset2_20261220/phase_randomisation_checks.json),
[diagnostics/timing](eval_dataset2_20261220/diagnostics.json),
[particle census](eval_dataset2_20261220/grouped_particle_census.json), and
[observed GPU UUIDs/CPU affinity](eval_dataset2_20261220/grouped_refinement_resources.json).
The original completed five-arm ledger is retained as
[results.json](eval_dataset2_20261220/results.json).
The [completion census](eval_dataset2_20261220/execution_completion.json)
verifies all 18 refinements, 3,365 unique particles in each, and all 390 LOMO
postprocess STARs (64 folds plus the full reconstruction for each of six arms).

## Failure localisation

Three representative movies (indices 0, 3 and 63 in the fixed manifest) all
fail before Stage 2. Movie 0 has a Stage 0 coarse range of 1546 × 949 pixels;
movie 3, 1586 × 985; movie 63, 1773 × 891. v1 shifts are only a few pixels.
Movie 0's final cumulative path is 18,863 pixels and stops at `max_iters` (80),
with a 2.5-pixel final step. Disabling defects still yields a 17,711-pixel path.
The three default masks contain only 132, 8 and 6 pixels respectively out of
5,892,480; none has broad all-zero/gain-zero masking.

Both arms receive float32 76 × 2046 × 2880 MRC data, pixel size 0.7988 Å,
dose 69/76 and no further `--bin`. The raw 11520 × 8184 uint8 TIFFs use LZW;
the converter reverses Y once, multiplies the gain and sums 4 × 4 pixels.
v1 metadata confirms binning 1, 76 frames and this sampling/dose. Actual native
v2 input without defect correction matches the canonical first-four-frame sum
exactly (correlation 1). The first raw frame has mean 0.0600 versus ~0.0316 in
later frames; this count difference exists in the deposited data. EER is not
supported by this v2 input path and is not used.

On movie 0, the unrestricted pair graph has median residual 679 pixels and
worst-node median residual 1119 pixels; PSR medians around 4.7 reflect noise
maxima rather than reliable capture. Pooling four adjacent frames reduces the
residuals to 0.66 and 1.31 pixels and the coarse range to 4.33 × 1.25 pixels.
Pooling two frames is insufficient (worst-node median 1055 pixels).

A causal ablation substitutes **only** the v1 global initialisation, retaining
all v2 Stage 1/2/3 settings: the final path becomes 39.7 pixels, stops by
`rel_obj_tol`, and CTFFIND CC improves from 0.0234 to 0.1581, with fit limit
717 Å → 3.12 Å (v1: 0.1361, 3.52 Å). A pooled 16-frame initialisation similarly
reaches CC 0.1602 and 3.32 Å. These are diagnostic initialisations, not benchmark
arms. The weak 4.32 Å reported with `skip_defect` does not establish recovery:
its CC remains 0.0417 and its trajectory is still catastrophically wrong.

![Same movie with v1, unfixed v2 diagnostic rerun, and fixed v2](eval_dataset2_20261220/capture_comparison.png)

The central crop uses identical 3–50-pixel Gaussian spatial filtering and contrast
limits set from v1. The unfixed panel is the retained causal diagnostic rerun
(717 Å fit), not an additional movie in the 64-movie census. The specimen texture
is retained in v1 and fixed v2 and lost in the unfixed correction.

## Unalignable movies and batch behaviour

An incoherent graph after every permitted pooling attempt produces **no corrected
micrograph or motion STAR**. A dedicated `Stage0CaptureError` carries the pyramid
factor, residual limit and residual for each attempted group size. Both CLI paths
catch this per movie, write `<stem>_nextgen.json` with `status: failed` and
`stage0_capture: incoherent`, print a warning and retain an explicit
`failed_movies.json`. A mixed batch continues; the CLI exits nonzero only when
all input movies fail capture. Other fatal errors retain their existing handling.

Successful movies alone enter `corrected_micrographs.star`; the STAR points
readers to the explicit failure list. Prior same-stem outputs and prior dataset
STARs are moved to `failed_outputs/` on failure so a rerun cannot reuse stale
results. This preserves evidence while avoiding invented trajectories for an
unalignable movie. It is an intentional change to failure/publication behaviour.

Tests cover a pure-noise movie alone and a three-movie batch with noise in the
middle, on CPU and native CUDA. The two neighbours match their single-movie DW
and noDW payloads within 3e-5. A temporary three-way CLI merge with polishing
PR #325 head `39896ff4` also passes all three failure tests, including the
resident batch STAR census: two valid entries and no dangling failed motion STAR.
That merge has one conflict: retain #325's successful `star_models` emission,
then call `_write_run_records`. The exception `continue` precedes
`star_models.append`, so failed movies never reach its deferred STAR writer.

Exact CLI hunks owned here: `sys`/exception imports; three failure/manifest/exit
helpers; a `Stage0CaptureError` catch around each pipeline call; the final batch
manifest call; and CLI exit handling. #325 owns motion-STAR emission and #327
owns performance changes. The existing mask-transport test now supplies stationary
texture, because a pure noise-only movie is deliberately unalignable; its dead
cluster and all mask assertions remain unchanged. Initial harness/import and
noise-only fixture failures remain in the remote logs and are not counted as passes.

## Dataset and design

[EMPIAR-10579](https://www.ebi.ac.uk/empiar/EMPIAR-10579/) is mouse heavy-chain
apoferritin recorded on a **Gatan K3**, 300 kV, without the energy-filter slit.
It supplies raw TIFFs, a gain reference, dose metadata and final particle
coordinates. Octahedral symmetry makes a few thousand particles useful for an
independent refinement. This is a different detector and voltage from the earlier
K2, 200 kV tutorial result.

Selection is the first 64 coordinate-bearing TIFF names in normalised basename
order from grid square 314. It precedes engine comparison and uses no image or
refinement quality filtering. The selected grid square avoids the documented
later acquisition affected by room-temperature-related coma. Input URLs and
particle counts are in [movies.json](eval_dataset2_20261220/movies.json).
The deposited TIFF dimensions are 11,520 × 8,184 × 76, at 0.1997 Å/super-resolution
pixel; total exposure is 69 e⁻/Å², hence 69/76 e⁻/Å²/frame. Cs is 2.7 mm and amplitude
contrast 0.1. Source: the entry's
[acquisition notes](https://ftp.ebi.ac.uk/empiar/world_availability/10579/data/dataset_details_apoF_set3_noEF.txt).

The raw stack is too large for a comfortable full-resolution v2 run on an 80 GB
GPU. Both engines therefore receive the **same** float32 MRC movie after common
gain multiplication and 4 × 4 pixel summation, at **0.7988 Å/pixel**. This changes
the sampling and does not test native super-resolution correction. TIFF top-down
rows are reversed once into MRC order. The deposited coordinates already fit the
2880 × 2046 binned micrographs; dividing them again would be incorrect.

The interface change is one optional `protocol.json` per scratch directory.
Without it, tutorial settings and paths remain the default. The fixed-pose
secondary tier remains tutorial-only and rejects custom protocols. Custom protocols
supply the movie census, physical metadata, extraction geometry, reference, mask,
symmetry and SSNR band. Coordinate-only import removes deposited poses, CTFs and
higher-order aberrations and builds one common optics group from the protocol.
The separate native TIFF converter exists to avoid Python overhead on thousands
of two-row TIFF strips; it changes no engine code. On real input its first,
middle and final frames match the NumPy conversion **exactly**.

## Engine arms and orientation controls

- v1: `031ccc93cc26c00cbb01c69e751c9f618b533774`, CUDA Release, SM80. All 270 source
  files match the supplied binary's source tree. Binary SHA-256:
  `71090596112cbcc7730d0d633b0dc1d09f5c26facdc63d4fcde7c3e265a97cf7`.
- v2: `79e233a6ff2f7de91f19dfb49eaca97fd066b348`, rebuilt from an isolated source
  export. CUDA library SHA-256:
  `df03ba17199bc514079e04bacd37fb727ee0f3c9bdf0733c65992a9f9db4c4db`.
- v1 uses 5 × 5 patches, B-factor 150, CUDA, eight CPU threads; v2 uses its CLI
  defaults. Both receive the same pixel size, voltage, dose and pre-corrected
  movie, and write DW and unweighted sums. Default algorithm differences remain.
- `v1_rerun` repeats correction. `v1_noise05` and `v1_noise20` add independent,
  deterministic Gaussian noise to DW and noDW micrographs, with variance 5% and
  20% of the respective image variance, matching the existing benchmark controls.
- The gain-orientation probe selects identity after the TIFF row conversion.
  High-pass residual SD is 0.71986 for identity versus 0.72147–0.72204 for the
  other shape-compatible reflections. See [orientation.json](eval_dataset2_20261220/orientation.json).
- A five-frame real-input TIFF/MRC null gives relative RMSE 0 for v1 and
  3.06 × 10⁻⁸ for v2, below the existing 10⁻⁴ image gate. The deposited-coordinate
  ring contrast is −0.04073 versus −0.00085 after reflecting Y, independently
  supporting the selected row order. Receipts: [ingest_null.json](eval_dataset2_20261220/ingest_null.json),
  [coordinate_orientation.json](eval_dataset2_20261220/coordinate_orientation.json).

## Fair baseline selection

The primary baseline is `v1_grouped`, the same pinned v1 binary and all previous
settings plus `--group_frames 4`. Selection uses v1's own local-fit diagnostics,
not CTF or 3D quality. Groups 3 and 4 both passed on indices 0, 3 and 63; the
predeclared smaller-group tie-break initially selected 3. Early production exposed
fallbacks on indices 1 and 5. Extending the same diagnostic check to those cases
gave **3/5 valid local fits for group 3 versus 5/5 for group 4**, so group 4 was
frozen before any grouped-v1 refinement. The eight completed group-3 movies are
retained as `v1_group3_partial`, calibration only; they are not a scored arm.
Receipts: [choice](eval_dataset2_20261220/grouping_choice.json) and
[initial tie](eval_dataset2_20261220/grouping_choice_initial3.json).
Full production has 63/64 valid local fits; the remaining fallback is retained
in the 64-movie arm, without further grouping selection or quality filtering.

Grouped-v1 uses the same 64 movies, deposited particle set, per-arm CTFFIND,
extraction, mask and paired seed→GPU mapping. The primary contrast is fixed v2
versus grouped v1. The default-v1 contrast is secondary. Calibration controls
remain relative to their actual unperturbed source, default v1; no control verdict
is recalibrated against a different image arm. `dataset2_fair_metrics` reuses the
unchanged SSNR/paired-seed/jackknife helpers; a test distinguishes the grouped
reference from the default reference and rejects fewer than three distinct seeds.

The headline quality call uses the paired-seed mean and its two-sided 95%
Student-t interval (three distinct seeds), with the original control gates
unchanged. An interval wholly above/below 1 supports a win/loss; an interval
including 1 is a tie within seed variation. LOMO is reported separately as
conditional-on-poses uncertainty, and does not replace seed uncertainty. A failed
required calibration control makes the quality claim inconclusive.

For the extra raw stream, `df` is recorded before every download batch; admission
requires at least 15 GB projected free afterwards. Workspace admission reserves
the unwritten part of an 11 GB LOMO-map peak within the approximately 55 GB
ceiling, counting already allocated maps once. Raw TIFFs are deleted
immediately after each grouped output pair is hashed. Completed validation copy
payloads and superseded 50 Å-start iteration maps are SHA-recorded before removal;
original reference outputs, failure STARs/logs, and the unfixed K3 sums remain.
The final workspace is **42.04 GB**, with zero raw TIFFs or transfer prefixes.
Across 221 admitted operations, the largest projected workspace was 54.964 GB
and the smallest projected global free space was 65.807 GB. These are admission
samples and a final census, not continuous filesystem sampling:
[disk receipt](eval_dataset2_20261220/disk_admission_summary.json).

## Refinement protocol

CTFFIND 4.1.14 runs per arm on unweighted micrographs using the stock container;
the RELION 5.x accelerated build does not contain CTFFIND. All extraction,
refinement, reconstruction and postprocessing use **RELION 5.x accelerated build**,
SIF SHA-256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`.

Extraction uses the identical deposited coordinate set, 320-pixel boxes scaled
to 256 pixels (0.9985 Å/pixel), background radius 90, normalisation and inverted
contrast. The shared reference is EMD-30686 resampled to this grid and filtered with a cosine Fourier low-pass that is zero
above 1/20 Å⁻¹ before refinement. No deposited particle poses or aberration corrections
are used. A shared analytic spherical mask is 1 within 70 pixels, with an 8-pixel
cosine edge. No K2 detector MTF is applied to K3 data; no detector MTF correction
is supplied for this comparison.

Independent gold-standard `relion_refine_mpi` runs use O symmetry, diameter 140 Å,
three MPI ranks, six threads, initial resolution 20 Å and seeds 101, 202, 303.
Seeds 101 and 303 use GPU 3 (`GPU-b2cb2c39-8524-17fb-73a8-80cd61dbf83d`), CPUs 72–119;
seed 202 uses GPU 1 (`GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d`), CPUs 24–47.
Each seed has the same GPU across all arms. The runner passes explicit
`apptainer --env CUDA_VISIBLE_DEVICES=<n>` through `--cleanenv` and checks actual
`nvidia-smi --query-compute-apps` PIDs and UUIDs against its child processes.
GPU/CPU receipts accompany each refinement log. MPI uses `--bind-to none` so
its default socket binding cannot override the outer `taskset` allocation.
The remaining runs use at most two simultaneous refinements on GPU 3, within
CPUs 72–119 and one outer exclusive GPU lock; GPU 1 has one job on CPUs 24–47. This uses direct Apptainer commands;
when using the host wrappers instead, append the same `--env` override to
`RELION_CONTAINER_RUN_ARGS`.

The predeclared SSNR band is **8–2.5 Å**, with reference corrected FSC ≥ 0.143 and
at least ten shells. This stays below the 1.997 Å Nyquist limit after extraction.
Report ρ = median[SSNR(candidate)/SSNR(reference)], SSNR = 2·FSC/(1−FSC), paired seed spread,
d0.143, B-factor, corrected/unmasked/phase-randomised masked FSC, and 64-fold LOMO
on seed 101. LOMO uncertainty is conditional on the full-data refined poses.
The historical `pp_all24` directory name denotes the full reconstruction even
when the protocol contains 64 movies.

## Reproduction

Work on branch `eval/dataset2-20261220`, based on `v2`; the PR target is `v2`.
The remote workspace is `/mnt/clathrin/alex-research-20261219/dataset2/` on `4GPUs`.
Scripts live under `tools/mceval/refine/`. Keep the Python checkout in `repo/`, the
pinned engine export in `v2/`, and run with
`/home/alex/miniforge3/envs/cil/bin/python3`. Set `RELION_CONTAINER_IMAGE` to the
SIF whose hash is given above. The supplied v1 executable path is recorded in
`dataset2_produce.py`; source verification is recorded alongside the results.

1. Export `research/nextgen_mc` **and `src`** from `79e233a6` into the remote `v2/`
   directory, then run `bash research/nextgen_mc/cuda/build.sh` there.
2. Compile `bin_k3.cpp`: `g++ -O3 -std=c++17 -fopenmp tools/mceval/refine/bin_k3.cpp -ltiff -o ../bin_k3`
   from `repo/`.
3. Run `python -m tools.mceval.refine.dataset2_download` to fetch the fixed subset,
   gain, coordinates, acquisition notes and EMD-30686 reference.
4. Run `python -m tools.mceval.refine.dataset2_prepare` to build the shared
   coordinates, low-resolution reference, mask and `protocol.json`.
5. Run `python -m tools.mceval.refine.dataset2_produce` for the original five arms.
   It keeps one expanded movie at a time and alternates correction arm order.
   To reproduce the unfixed diagnostic, run `dataset2_diagnose` with
   `PYTHONPATH` ordered as `v2/:repo/`, while the raw probe movies are available.
   `dataset2_capture_ablation --mode ablate` reproduces the retained pair-graph
   census and v1/global-pooling substitution on movie 0; run with
   `CUDA_VISIBLE_DEVICES=1`, CPUs 24–47 and the GPU-1 correctness lock.
   Its `--mode ctf` reproduces the five-way causal CTFFIND comparison. This
   driver packages the numerical steps used in the original diagnostic; the
   v1 applied-shift sign is reversed into v2's forward-displacement convention.
6. Export this branch into a separate `candidate/` directory, keeping the pinned CUDA library.
   Run `dataset2_validate_capture --mode diagnose`, `--mode ctf`, `--mode truth`,
   `--mode census --split dev` and `--mode census --split test`, then
   `dataset2_tutorial_parity`. Run the native engine suite including
   `test_low_snr_capture` and `test_capture_failures`. Only after those gates pass,
   run `python -m tools.mceval.refine.dataset2_produce_fixed`; it records a separate
   `v2_capture_fix` arm and preserves the unfixed `v2` arm.
7. Run `python -m tools.mceval.refine.dataset2_evaluate --v2-arm v2_capture_fix` for per-arm CTF/extraction,
   paired seeds, LOMO and analysis. It may be started earlier and waits for all
   five provenance files. `dataset2_ingest_null` and `dataset2_checks` reproduce
   the supplementary orientation/preprocessing checks.
   The executed resume path uses `dataset2_finish_lomo`: the same reconstruction
   and postprocess commands, 36 workers on CPUs 24–47,72–119, one arm at a time.
   Its receipts skip already completed censuses. The interrupted 12-worker
   first attempt was unscored; its logs and map hashes remain retained.
8. Run `dataset2_grouped --mode probe`, then `--mode probe --indices 1 5 --extend`
   to reproduce the diagnostic selection, and `--mode produce` for the final
   grouped arm. Run `dataset2_evaluate_grouped` for its paired refinements and
   64-fold LOMO, after the default matrix finishes. `fair_results.json` holds the
   primary contrast; `results_with_grouped.json` keeps the six-arm calibration ledger.
9. Benchmark tests: `python -m unittest tools.mceval.refine.test_refine_metrics tools.mceval.refine.test_protocol tools.mceval.refine.test_dataset2_prepare tools.mceval.refine.test_dataset2_download tools.mceval.refine.test_dataset2_fair_metrics tools.mceval.refine.test_dataset2_storage -v`.

Launch each long remote job detached, for example:

```sh
ssh 4GPUs 'setsid nohup bash -c "cd /mnt/clathrin/alex-research-20261219/dataset2/repo && taskset -c 24-47 /home/alex/miniforge3/envs/cil/bin/python3 -m tools.mceval.refine.dataset2_produce" > /mnt/clathrin/alex-research-20261219/dataset2/produce.log 2>&1 < /dev/null & echo $!'
```

Poll with `ssh -o ServerAliveInterval=30 -o ServerAliveCountMax=4 4GPUs ...`.
Scripts wait before new work while `../eff2x/QUIET_REQUEST` exists.
`dataset2_prefetch_fixed` optionally maintains a bounded download lookahead
(two connections; window four for grouped production). Transfers resume byte ranges after network read errors; every
fixed-arm payload must match its original SHA-256. Network failures and their
restarts are retained in the remote logs; they do not change the movie census. The experiment
uses GPUs 1 and 3 only, and stays within the assigned CPU sets. Keep total scratch
below about 55 GB, with at least 15 GB free on the shared filesystem before each download batch. LOMO removes temporary half-maps and fold postprocess maps after
retaining FSC STARs; final micrographs and the URL/SHA-256 input manifest are retained. After all
five arms are hash-verified, `dataset2_cleanup` removes 63 downloaded TIFFs,
initially keeping movie 0 as a real-data fixture. Grouped production removes each
re-downloaded TIFF, including movie 0, immediately after output verification.
Use the bounded producer/prefetcher for another raw stream. The full downloader
is for a fresh workspace; restoring all 20 GB beside retained final outputs
would exceed the 55 GB workspace ceiling.

## Limitations and retained failures

This evaluates one K3 acquisition at reduced sampling, not all K3/Falcon data or
native EER/super-resolution performance. Graph consistency is a capture sanity
check, not a proof of correct alignment: coherent aliases or stationary detector
patterns can evade it, and temporal pooling can blur fast initial motion. The
full-geometry synthetic residual error is therefore reported explicitly. Gain multiplication precedes correction
in both arms, so engine-specific raw-gain defect handling is not compared. The
first 64 movies in one grid square are a fixed convenience subset, not random
sampling of the full entry. MTF and higher-order aberration refinement are omitted
in both arms. Per-movie engine wall times exclude common conversion and include
CLI start-up; the shared host may be active elsewhere, so these are descriptive
times rather than quiet-host throughput claims.

The workflow pilot retained failed attempts caused by missing CTFFIND in the
accelerated image, links outside the pilot bind, an optional pick-score column,
an optics-group naming mismatch,
and an over-blurred starting reference. The Gaussian-reference pilot reached
10.22 Å on 348 particles. A subsequent 50 Å Fourier-cutoff start also stalled
around 10.2 Å on the full v1 set (seeds 101 and 202); those owned jobs were
stopped and retained as `*_ini50_partial`, before any v2 refinement. The final
common protocol uses a 20 Å cutoff/start to retain apoferritin orientational
detail, still entirely outside the 8–2.5 Å endpoint band. These starting-reference repairs did not change the engines or scoring thresholds.
The later Stage 0 robustness fix is reported separately above. These attempts are excluded from the final census. These are benchmark setup failures, not
engine results. Failed launcher/preprocessing attempts remain in remote logs.
No failed attempt is counted as a pass or included in the final census.


The initial MPI launch policy overrode `taskset`: this was observed on the two
null-control refinements as CPU masks `0–61` and `62–123`. Both live ranks and
all their threads were repaired to the assigned CPU sets. Initial baseline CPU
affinity was not sampled and is therefore unverified, despite the requested
ranges in its metadata. Their GPU UUIDs were verified. The launcher was paused,
existing jobs allowed to finish under device locks, and the remaining launches
changed to `mpirun --bind-to none`, with actual rank-affinity validation. The
original affinity and live-repair receipts are retained. This is a resource
control failure in the initial runs; it does not alter the scientific parameters,
but their refinement wall times are not evidence for matching resource conditions.
