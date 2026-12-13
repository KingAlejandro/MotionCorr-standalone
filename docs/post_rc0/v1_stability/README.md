# MotionCorr v1 stability candidate

Based on C1 at `0a3099219827bebe8d410fd6f4b61d82350f0ce9`. RC0 and its
published qualification results remain historical controls.

See the [current release assessment](release.md) for the reflected-peak
fix, the limits of the comparison and the tests on the latest source.
Use the [current source list](release_candidate.sha256) for this checkout.
The evidence below the contract records the earlier DC-only candidate.

## Contract

CPU and CUDA use the RELION-derived estimator, with the same frame
grouping, frequency weights, search window, polynomial fit and rejection
rules. The new default zeroes the zero-frequency term of **each cross
correlation** before its single-precision inverse transform (#262). A
constant offset cancels from peak comparisons and parabolic differences
in exact arithmetic. In float it can erase a small, real maximum. Only
the scratch correlation changes. The input Fourier images, DC in the
output sum and dose weighting are untouched. CUDA handles the DC lane in
the existing kernel, including batched patches.

This changes CPU pixels and trajectories compared with RELION and RC0.
CUDA now follows CPU signed raster order for exact ties. Both backends
also recognise the [narrow reflected tie](release.md#why-the-peak-changed)
seen on the nine-frame control. No alternate local estimator, smoothing
or research switch is included.

For a backend comparison, report the total applied
STAR field in Å RMS on the #294 grid (129 × 129 sites inset 32 pixels,
all frames, 0.020 Å diagnostic), the image error and the convergence
state. Keep the original image tests, including the 0.001 relative-RMSE
diagnostic. A small field gap alone cannot validate reconstruction. A
same-field reconstruction check and independent motion truth address
different questions.

- Global non-convergence (#268) emits a warning to stderr and the movie
  log. The last estimate and existing exit/publication behaviour remain.
- Motion STAR polynomial coefficients (#265) use full round-trip double
  precision. Other columns retain their formats. Re-reading the model
  can change later-frame shifts compared with older rounded STAR files.
- A transformed EPU `.gain` for EER/ECC (#258) remains a multiplicative
  float TIFF. The transform uses detector coordinates, first page, with
  clockwise quarter turns in file-row order followed by Y or X flip.
  A generic TIFF viewer that reverses Y shows the opposite rotation.
  The movie STAR records `eer_gain.gain`. Regular movies in the same run
  use `gain.mrc`. For a mixed run with a single EPU file both outputs use
  page zero. The same quarter turn is clockwise in each movie's working
  coordinates, so a 90° or 270° turn goes in opposite directions when
  both are viewed in raw TIFF row order. Count-style EER references
  retain reciprocal correction.
  Reprocess affected data in a new directory. Resuming with
  `--only_do_unfinished` can mix old and new gain or alignment results.
  Real EPU orientation against a manufacturer reference is unverified.

## Earlier DC-only candidate and its limits

The exact synthetic reference in [expected_dc.json](../../../test-data/synthetic/expected_dc.json)
comes from a separate build of #289 at `96e7e7be`, configured with
`-DMC_EXPERIMENT_CCF_DC=ON`, using `MC_EXPERIMENT_CCF_DC_ARM=both`,
`--j 1` and the unchanged command in
[test_synthetic_regression.py](../../../tests/test_synthetic_regression.py).
It records the SHA-256 of the entire 512 × 512 float32 MRC payload after
the 1024-byte header and all eight global STAR shifts. Linux x86-64
(GCC 11.5) and Apple Silicon use separate exact controls. Their original
defect replacement streams already differ. On each host the DC-off
experiment reproduced C1 and DC-both reproduced the candidate. The Linux
off control also matched the original RC0 fixture. Against that fixture
the Linux candidate **failed** with max pixel difference 2.043716 and max
shift change 0.00028 px. The unmodified reference and comparison remain
available with `--reference rc0`.

[Border comparison](border_sums.csv) uses the retained #269 CPU and
CUDA `none` arms and C1 CUDA on 4GPUs. Each CPU payload was checked
against its archive member SHA-256. All 100 pre/post CUDA maximum deltas
matched the C1 ledger. A separate #254+#260 build verified the retained
pre-#270 CUDA pixels on its 50 available cases. The other 50 use the
retained diagnostic build. Of 90 changed movies, 52 improved and 38
worsened in RMS error against CPU. Maximum absolute error improved on
15, stayed equal on 67 and worsened on 8. Ten images were unchanged.
These end-to-end comparisons include field differences between CPU and
CUDA. They establish no general accuracy improvement from #270.
Keep M1 open and preserve both historical A13 and K269-CUDA failures.

[Native cases](native_metrics.json) cover three hash-checked #269 movies
(4096 × 4096, 40 frames) in SCARF job 3902663 on one A100-SXM4-40GB,
driver 580.196.11, CUDA 12.8.61, 8 allocated CPUs, Release, SM80.
The first candidate build preceded the subsequent gain handling edits.
There was no gain transform in these cases. Native GPU PIDs were observed
on the assigned device. Each CPU arm ran once. GPU order after one
pre-#270 control was C1, candidate, candidate, C1, repeated twice.
Wall times include startup, I/O, correction and reporting. The two
low-contrast cases had similar medians. The high-pedestal case followed
different alignment trajectories. These timings cannot establish a
general speedup. Reproduction uses the #294 synthetic recipe.

```sh
motioncorr --i input.star --o output --use_own --j 8 \
  --patch_x 5 --patch_y 5 --group_frames 1 --bin_factor 1 --seed 1 \
  --skip_defect --save_noDW --first_frame_sum 1 --last_frame_sum 40 \
  --skip_logfile --ingest float
# Add --gpu 0 --ingest_witness ingest.txt for the CUDA arm.
python3 tests/test_synthetic_regression.py --binary build/motioncorr --threads 1,2,3,4,5,6,7,8
ctest --test-dir build --output-on-failure
```

### What changes on the same input

The native runs above estimate motion independently on each backend.
The last column isolates the effect of applying an identical motion
field during reconstruction. Image errors are RMSE divided by the CPU
image standard deviation.

| Synthetic input | C1 field RMS (Å) | Candidate field RMS (Å) | Candidate image error | Same-field image error |
| --- | ---: | ---: | ---: | ---: |
| contrast025-s04 | 0.03637 | 0.00000374 | 0.000136 | 0.000117 |
| contrast025-s09 | 0.06692 | 0.00000411 | 0.000148 | 0.000116 |
| pedestal32-s01 | 2.19770 | 0.00002196 | 0.000184 | 0.000123 |

[Same-field results](same_field_metrics.json) come from SCARF job
3902703, an A100 40 GB with eight CPUs. Apply the [diagnostic patch](same_field.patch)
with `git apply --unidiff-zero` to a separate candidate build. For each
synthetic input, set `MC_CHECK_FIELD` to a fresh absolute filename and
run the CPU recipe above, then the CUDA recipe with the same file.
The CPU saves 40 global shift pairs and 18 local coefficient pairs.
The CUDA application reads those values at the corresponding stages.
All three CPU controls reproduced the independent CPU pixels exactly,
all three GPU processes were observed and the STAR fields agreed
exactly. The diagnostic patch is excluded from the product.

### Real movies

[Twenty comparisons](real_movies.csv) in SCARF job 3902673 cover one
movie from each of the ten #243 families at both 3 × 3 and 5 × 5.
The source archive SHA-256 was
`5d57702fcd842a6ae11a9b82511d0dc54aeaa318b55037a4bf601bdf0935613a`.
Use the row IDs and recipes from `docs/post_rc0/s1/sweep/evidence/manifest.json`
at `f5cc1464`. Movie and gain SHA-256 values were checked. Both backends
used `--use_own --dose_weighting --bfactor 150 --seed 1 --j 8` with
the recorded dose, frame count, gain and EER grouping where applicable.
The GPU used `--gpu 0 --ingest auto` and its PID was observed for every
case. Compare the dose-weighted sum and the total applied STAR field.

All 20 pairs met both backend diagnostics. Maximum field RMS was
0.002552 Å and maximum image error was 0.000253 rounded up. For
`e10216-01` both backends warned and published without global
convergence on both grids. The 18 other comparisons had a maximum field
RMS of 0.000016 Å. Both backends also reported zero local observations
for `e10641-00` at 5 × 5. Agreement does not establish useful motion
estimates in these cases. The remaining 104 movies per grid are UNRUN.
The complete original inputs were unavailable in the retained corpus.

For context the last two columns reproduce the primary venue and image
error from `per_movie.csv` at `f5cc1464`, joined by input hash, movie ID
and grid. On frozen RC0 (`6d68e2d6`) all 20 exceeded 0.001 and four
reached 0.1. The measurements span different hosts and include other
changes since RC0. They cannot isolate the contribution of DC removal
or replace the historical backend checks.

See the [supplemental #289 replay plan](stage_c_amendment.md).
The [completed 114-movie study](release.md#cpu-and-cuda-on-the-114-real-movies)
used the later candidate. Stable CUDA support, downstream science and
release acceptance remain open.

## Checks before the tie fix on 12 December 2026

[Superseded DC-only hashes](candidate.sha256) identify the earlier changes on top of
`0a309921`. Both CPU builds used CMake Release and `BUILD_TESTING=ON`.
The CUDA builds also used `CUDA=ON`, architecture 80. No hosted CI or
downstream reconstruction is included.

| Environment | Check | Result |
| --- | --- | --- |
| Apple Silicon | Full CPU CTest | 91 passed, 2 skipped (pbzip2 absent and Linux native staging) |
| Ubuntu 24.04, GCC 13.3, FFTW 3.3.10, CPUs 48–55 | Full CPU CTest | 93 passed, including pbzip2 from an unpacked Ubuntu package |
| Ubuntu and macOS | Synthetic image and shifts, `--j` 1 through 8 | Exact match to the respective DC reference |
| 4GPUs, A100 80 GB, CPUs 80–87, GPU 2 | Focused CTest before the tie fix | 12 passed including 8 hardware cases |
| SCARF job 3902673, A100 40 GB | Same focused CTest on the preceding build | 12 passed |

The first Ubuntu archive lacked two sets of test evidence and the
Git-backed fixture manifest. Three harness tests failed. Restoring the
tracked evidence and a shallow copy of the exact baseline fixed those
failures. An early SCARF build pairing the old warp source with C1's
source-mutation tests stopped at configure. The pre-#270 comparison
binary alone was rebuilt without those incompatible tests.

The focused selection was
`^(MotionCoefficientRoundtrip|EerGainTransform|SyntheticRegression|AlignmentStability|CudaAlignmentStability|CudaPatchWorkspace|CudaPatchBatch|CudaHermitianCCF|CudaPeakFit|CudaRealspaceBorderBranch|CudaResidentRetryFailures|CudaDeviceGainPool)$`.
The 12 px offset control failed on C1 for CPU and CUDA and passed on
the candidate. A scratch build removing the movie-loop gain switch
failed the mixed test with the EER STAR pointing at `mixed/gain.mrc`.
The final change after the SCARF build selected page zero for **both**
outputs of a mixed transformed EPU gain run and improved test diagnostics.
The real-movie checks used no gain rotation or flip.

### Native DC controls

The [log comparator amendment](stage_c_log.patch) applies to the #289
grader, which lives on another branch. Use `git apply --unidiff-zero`
on an isolated copy of `711c6edf`. The amended grader has SHA-256
`48fa335944ed52ca8a84c01267f38af2034109532994e937c11855211af84f1b`.
Both original zero-case comparisons passed when regraded. The earlier
STOPPED record remains intact.

SCARF job 3902671 ran all 160 producers of the #289 experiment, with
all 80 CUDA processes observed on the allocated GPU. All 32 B3 identity
comparisons and 16 retained CPU reproduction rows passed. All 96 pairs
were evaluated. [Runtime and STAR results](stage_c_pairs.csv) include
the failures. The run manifest SHA-256 is
`75fbb4b7bb27e02aa7b45c5e0252d2d2fde64c79912a94ebc5968c91d982bbed`.

**Initial decision to hold promotion.** With production weights, CUDA with DC removed on
both stages had 2 PASS, 12 FAIL and 2 UNIDENTIFIABLE truth outcomes.
With DC retained, CUDA had 1 PASS, 13 FAIL and 2 UNIDENTIFIABLE.
CPU had 1 PASS, 13 FAIL and 2 UNIDENTIFIABLE in each arm. No previously
passing production control failed after the change.

The test-only isotropic build did introduce a regression on `vel0-N9`.
With DC retained, both backends converged in four iterations (CPU
0.0513 Å RMS, CUDA 0.0678 Å). With DC removed, neither converged in
five iterations (CPU 3.8885 Å, CUDA 0.2433 Å). This is a global-only
1 × 1 case. The first logged update RMSD already differs (CPU 13.4965
versus 15.0510 px, CUDA 12.2806 versus 12.6943 px). The failure is
visible in the runtime field before STAR rounding. It violates the
predeclared no-new-failure check. Isotropic
weighting is absent from the candidate. The [follow-up](release.md) traces the first divergent peaks and records the fix.
The truth limits have no noise-floor calibration. No tolerance was changed.

### Replication on the original 80 GB A100

The original October run stays STOPPED at 95 of 160. Three later
attempts also stopped and remain separate in the 4GPUs scratch tree
`/mnt/clathrin/alex-motioncorr-v1-20261212`.

| Directory | Outcome |
| --- | --- |
| `original/runs` | The first job failed to create its diagnostic report using a relative output path. |
| `original2/runs` | With absolute paths, CPU 81 exceeded the 50% occupancy limit after 47 jobs. |
| `original2/continuation` | All 2,712 October hashes passed, 95 rows regraded and 17 CUDA jobs ran. The affine log reported different free memory from the archived control. B3 stopped the run with 48 jobs remaining. |

A separate replication in `original2/fresh` rechecked the October
manifest and regraded the 80 CPU controls. All 80 CUDA commands ran
in one session, including the 65 originally missing. The driver
observed each process on CPUs 80–87. Its GPU sampler recorded no
process UUIDs for these commands. Treat this as numerical replication.
The SCARF run above supplies independent GPU process observations.

All 32 identity checks and 16 reproduction controls passed. All 96
paired runtime and STAR verdicts agreed with SCARF, including the
isotropic regression. The largest absolute difference between the
reported RMS values was 7.11 × 10⁻¹⁵ Å. Free memory remained part
of the identity check. The replication manifest SHA-256 is
`a3366a160dbb84560fcb843a43b5164157a594ebab704d6f9368dd2bbd3f15d3`.

### Review and performance

Two Opus implementation reviews covered the shared alignment routes,
gain file semantics, STAR serialisation and regression checks. The
follow-up tests covered mixed inputs, transformed file permissions,
multiple TIFF pages and the GCC 13 Linux reference. Host-specific
hashes remain strict. The two tested platforms cannot establish
portability to other FFTW builds or architectures.

Neon used Pi Vertex to review the code and the SCARF timings.
It ran no additional benchmarks. With four launches per arm, median
GPU times on the two low-contrast cases moved from 2.891 to 2.902 s
and from 2.843 to 2.863 s. These
changes fall within run-to-run variation. The pedestal case went from
3.791 to 2.793 s and from 0 to 1,000 local observations, so it measures
a change in the work performed. Single CPU timings have no repeat
estimate. Alternating EER and regular movies can evict the single
cached gain and related device state. This path has no throughput
measurement. Profile input conversion and buffer reuse separately before
changing allocation, retry or transfer behaviour.
