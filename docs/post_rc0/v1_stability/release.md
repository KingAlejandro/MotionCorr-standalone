# MotionCorr v1 release assessment • 12 December 2026

**Hold stable release.** The regression that stopped the earlier replay
is fixed. Production motion truth still fails on the nine-frame control
and 29 of 228 real-movie comparisons fail the image gate. Keep CUDA local
alignment at evaluation status.

The candidate keeps one RELION-derived estimator on CPU and CUDA.
Its reference is the **updated CPU implementation**. Both sides remove
the correlation offset and resolve the same narrow class of peak ties.
This can change shifts and pixels relative to RELION and RC0. See the
[compatibility notes](README.md#contract) for the convergence warning,
STAR coefficients and transformed EER gain. Use a fresh output directory.

This revision consists of base `0a3099219827bebe8d410fd6f4b61d82350f0ce9`
plus the [14 source, fixture and test files](release_candidate.sha256). Verify with `shasum -a 256 -c docs/post_rc0/v1_stability/release_candidate.sha256`
from the repository root. The SHA-256 of that list is
`d8b2018309be5575a35c61b116e6d8a5fc24bb4dc3b4e31d5fa1ada77a4e93f4`.

| Question | Finding |
| --- | --- |
| [Did the regression go away?](#motion-truth-and-the-regression) | Yes on the isotropic test. Both production runs still miss 0.20 Å. |
| [How often did the tie rule change a real CPU peak?](#how-often-did-the-cpu-change-its-choice) | Zero replacements among 558,018 searches. The instrumented control detected three. |
| [Do CPU and CUDA agree?](#cpu-and-cuda-on-the-114-real-movies) | 228 of 228 motion fields met 0.020 Å. The backend gate improved from 86 to 199 passes. |
| [Can the same motion still give different images?](#two-errors-with-identical-motion) | Yes. Two failures persisted under identical motion. A separate CUDA precision change cleared both in that diagnostic. |
| [What passed on this source?](#checks-on-the-release-executable) | CPU and CUDA checks passed with two macOS skips. The nvCOMP run passed on repeat after one timing failure. |
| [Did the tie rule slow it down?](#performance-check) | No clear timing change on the three A100 inputs tested. |

### Which revision was tested?

The full suites and movie sweep used the 14-file list with SHA-256
`05f1c8c96593360fd0dcd10b499d021e5458438bce293d9120c7f0c4be39ef88`
(archive `scarf/tie3.sha256`). The only subsequent source edit
[clarifies one comment](clarify.patch) in `src/motioncorr_runner.cpp`
about RELION and near-ties. Reverse that patch with
`git apply -R --unidiff-zero` to recover the exact tested sources.
SCARF 3902850 rebuilt the CPU executable before and after that edit.
The binaries compared byte-for-byte equal with SHA-256
`c6a526ced078f70d67cfb0bd9be9de8d44f1eadacb0223d9cbe987a41ad2385b`.
Job 3902855 rebuilt the affected C++ object with CUDA and with CUDA
plus nvCOMP. Each object matched the corresponding pre-edit bytes.
These were host compilation checks. The earlier native runs remain
the hardware evidence.

## What needs sign-off

- The numerical reference changes. Removing DC preserves exact-arithmetic
  peak locations. Extending signed raster order to reflected near-ties
  is a distinct policy choice. RELION takes the strict maximum. The
  shared policy restored consistent choices on the nine-frame control.
  It can reduce accuracy on an individual control. Decide whether to
  accept this departure before promoting the CPU build.
- The [C1 acceptance packet](../c1-20261022/ACCEPTANCE_PACKET.md)
  leaves M1 with the maintainer. A13 and K269-CUDA still fail their
  frozen checks. The [border comparison](README.md#earlier-dc-only-candidate-and-its-limits)
  found 52 improved and 38 worse CUDA images against CPU among the
  90 changed by the earlier border fix. Review these dispositions and
  the native backend failures explicitly. Keep their recorded verdicts.
- This is an uncommitted source snapshot. Check hosted CI on the actual
  submission and retain the independent review on the same source.
  Upstream C1 CI cannot qualify this change.
- No reconstruction or polishing study establishes scientific
  equivalence (#65). The synthetic transformed-gain tests cover the
  documented convention. Real EPU orientation remains unverified.
  Avoid claims of stable CUDA local alignment or RELION byte parity.

## CPU and CUDA on the 114 real movies

We reran both patch grids on all 114 primary movies from #243. Every
movie and gain matched its recorded SHA-256. The [per-movie results](breadth.csv)
compare independently estimated CPU and CUDA products. Each column is
a count out of 114. The two builds include all intervening changes
and ran on different allocations. This comparison cannot attribute the
improvement to one change.

| Measure | RC0 5 × 5 | Candidate 5 × 5 | RC0 3 × 3 | Candidate 3 × 3 |
| --- | ---: | ---: | ---: | ---: |
| Backend failures | 69 | 16 | 73 | 13 |
| Image relative RMSE > 0.001 | 114 | 1 | 114 | 0 |
| Image relative RMSE ≥ 0.1 | 23 | 0 | 9 | 0 |

**199 of 228 pairs passed the unchanged backend gate.** All 86 prior
passes held. Of 142 prior failures, 113 passed and 29 still failed on
21 distinct movies. The remaining failures span EMPIAR-10028 (9),
10164 (1), 10216 (13) and 10361 (6). They all exceed the maximum
absolute pixel error of 5. Five also exceed image RMSE of 0.02. The
largest pixel difference was 534.017 on `e10028-07` at 5 × 5.

The relative image limit is a separate diagnostic in this gate. Only
`e12963-05` at 5 × 5 exceeded it (0.00133846). That pair passed the
backend gate. Neither metric substitutes for the other.

All 228 total motion fields reconstructed from the STAR files met the
0.020 Å RMS criterion. The worst RMS was 0.002552 Å and the largest
sampled point difference was 0.019599 Å. We evaluated the vector
difference over all frames on a uniform 129 × 129 grid inset by 32
pixels. This checks the recorded fields. It cannot see every coordinate
at the border or the full internal precision of the global shifts.

Accepted patch sets were identical in every pair, including eight pairs
with no accepted patches. Both backends warned that global alignment
failed to converge for `e10216-01`, `e10441-01` and `e10441-03` on
both grids. The worst RMS occurred on `e10216-01` at 3 × 3. These
six pairs remain in all counts. Agreement alone cannot establish that
the motion estimate is correct.

### Why a small motion difference can fail the image gate

Across the 29 failures, 46 pixels exceeded 5. All lay within 29 pixels
of a border. At each of these locations the two recorded local fields
predict at least one frame in which the interpolation branch or the
clamped source pixel differs. The audit floored the displaced coordinates
and compared the in-bounds tests and clamped integer coordinates. This
is a prediction from STAR values. The kernels were not instrumented
to count branch decisions. See the [single-pixel example](#a-one-pixel-failure).

SCARF 3902836 [replayed all 30 outlying pairs](local_replay.csv) on
one A100-SXM4-40GB with eight CPUs. The [diagnostic patch](local_replay.patch)
kept CUDA global shifts and replaced the final local model with the
CPU coefficients, after fitting. Each unforced CUDA run reproduced the
original image exactly. The ingest witness, published global shifts,
coefficient source and number of local rows were checked for each run.
All 60 CUDA processes were observed on the assigned device.

With shared local coefficients, 27 of the 29 failures passed. Both
grids of `e10216-08` still failed, with maximum errors of 5.533 and
6.629 at 3 × 3 and 5 × 5. All 30 relative errors were below 0.001,
including 0.000252 on `e12963-05`. These diagnostics leave all native
verdicts intact.

### Two errors with identical motion

A [full-field replay](full_field_replay.json) on SCARF 3902845 supplied
both the original CPU global shifts and the CPU polynomial to CUDA at
round-trip precision. The independent CPU and CUDA controls reproduced
the sweep pixels exactly in all three cases. The forced fields agreed
at every sampled site. The relative error of `e12963-05` fell below
0.001, but one pixel on each grid of `e10216-08` still exceeded 5.

The #270 change computes the source cell using double subtraction.
It receives a polynomial already evaluated in float. Rounding there
can still move a coordinate across an integer. Re-evaluating the
saved CPU models at the two discrepant pixels predicts these crossings.
Positions and frames are zero-based.

| Grid | Output (x, y) | Frame | Predicted difference |
| --- | --- | ---: | --- |
| 3 × 3 | (2680, 21) | 10 | Y shift 21.00000091 rounds to 21. The source row changes from −1 to 0 and the sample becomes interpolable. |
| 5 × 5 | (366, 3) | 3 | X shift 1.000000034 evaluates just below 1 in float. The source is outside in Y, so the fallback column changes from 364 to 365. |

A [separate CUDA build](warp_diagnostic.json) kept the polynomial
terms and their spatial evaluation in double. It kept float bilinear
weights and the existing border convention. SCARF 3902847 repeated
the three CUDA comparisons against the same CPU outputs, first with
independent motion and then with the same saved fields. All six CUDA
STAR models matched the corresponding models from 3902845.

| Maximum absolute image error on `e10216-08` | 3 × 3 | 5 × 5 |
| --- | ---: | ---: |
| Same motion, candidate | 5.53273 | 6.62926 |
| Same motion, double polynomial | 0.01297 | 0.01189 |
| Independent motion, candidate | 19.80933 | 8.19461 |
| Independent motion, double polynomial | 19.80933 | 8.19461 |

This isolates a reconstruction precision issue under identical motion.
It leaves the two independently estimated failures intact. The
[separate precision change](#separate-cuda-precision-patch) is outside
the 14-file candidate. A different border interpolation convention
would also change CPU results and is outside this release.

Both diagnostics ran on a 40 GB A100 with eight CPUs. The verification
archive includes `edge_cells.py` for the predictions and the scripts
under `drivers/`. Start with a clean candidate for each build. For
3902845, apply `residual.patch` with `git apply --unidiff-zero`, build
the `motioncorr` target and use `residual.py`. This extends the saved-field
diagnostic below to the specific 4096 × 4096 × 59 and 4096 × 4096 × 39
inputs. For 3902847 apply both `residual.patch` and `precise.patch`
and use `warp_double.py` with the CPU files from 3902845. These are
instrumented builds for the executable only. Job 3902846 stopped at
configuration because the diagnostic changed the source pattern used
by a mutation test. Job 3902847 restored the pattern. The following
hashes identify the two executables.

| Job | SHA-256 |
| --- | --- |
| 3902845 | `55a1cd044c240ee82b12e2b477257b965ac7c02053f29fba9c810f8e34d19fa6` |
| 3902847 | `0e8a8b698dbcb2bfc839401a7843e643fbd944df0bd8e0d34b4c76c70cd32705` |

### Reproduce the real-movie comparison

Use the CUDA executable from 3902782, identified below. The historical
inputs at `f5cc1464` are `docs/post_rc0/s1/sweep/evidence/manifest.json`
(SHA-256 `8525c7df143795d4b6b7248a190b8634bee04a9a5ba51a47a67352179330fe89`)
and `docs/post_rc0/s1/sweep/per_movie.csv`, primary sample only
(file SHA-256 `d5aa7784df123b5c0ab0ab02b86a39d7dcc14d179983ee2e7612d25fe4d66809`).
The RC0 rows refer to `6d68e2d6`. We recovered 61 missing inputs
from EMPIAR and checked their sizes and hashes before use.

SCARF jobs 3902797 and 3902821 ran 192 and 36 pairs respectively.
Each worker used eight assigned CPUs and one A100-SXM4 (40 or 80 GB,
driver 580.196.11). They ran one arm at a time. All 456 processes
exited successfully. CUDA was hidden on CPU. For each GPU run the
sampler matched the child process to the assigned device UUID.
Auto ingest selected compact for 208 and float for 20. Job 3902827
audited the results against the frozen sample, receipts, patch centres,
logs and corrected pixels.

Use each recipe's optics and dose with one movie per STAR file. Supply
the recipe gain with `--gainref` where present and the stated EER
grouping with `--eer_upsampling 1` for EER. Add `--gpu 0 --ingest auto`
only on CUDA. Give each arm its own directory and witness.

```sh
/usr/bin/time -v -o "$arm/time-v.log" motioncorr --use_own --dose_weighting \
  --dose_per_frame "$dose" --bfactor 150 --seed 1 --i movies.star \
  --o "$arm/out/" --j 8 --patch_x "$grid" --patch_y "$grid" \
  --expected_frames "$frames" --ingest_witness "$arm/witness.txt" "$@"
python3 tools/compare_motioncorr.py --ref cpu/out --test cuda/out \
  --test-log cuda/time-v.log --gate backend --require-complete-coverage \
  --json-out backend.json
```

The comparator SHA-256 was
`cb37991af515c5529f31ac48adb157771b1ac21b8308ba28735362f36085e46b`.
For the local replay alone, apply `local_replay.patch` with
`git apply --unidiff-zero` to a separate copy of the candidate and
rebuild. The resulting executable SHA-256 was
`7c664b46a45cca346a064eb85e7725311b21f2ef893a1684bc689a134f866968`.
Repeat the CUDA command first with `MC_CHECK_LOCAL` unset and then
pointing to a text file with width, height and frame count on the
first line and the 18 pairs of CPU coefficients at 17 significant
digits below. The verification archive includes the exact arguments,
input list, log excerpts, graders and per-process receipts.

## Why the peak changed

The nine-frame `vel0-N9` control contains repeated integer translations
of the same 128 × 96 image. Correlating a frame with the sum of all
other frames can produce two equally good, reflected peaks. Removing
the constant term before the inverse FFT changes which one wins in
float. A small change in height can switch the selected displacement by
several pixels. The split was already visible at the first global update,
before the local fit, STAR output or image interpolation.

On the test-only isotropic CPU run with DC removed, SCARF probe 3902761
found these first-iteration alternatives. Gaps are in units of the last
place at the larger float value. Frame indices start at zero.

| Frame | Two positions in pixels | Gap |
| ---: | --- | ---: |
| 0 | (5, −10) and (4, −8) | 3 |
| 4 | (5, −6) and (−5, 6) | 1 |
| 8 | (−4, 8) and (−5, 10) | 3 |

The other six gaps were at least 35,546 units. The first and last
correlations differ by a translation of (−9, 18) pixels. Selecting
corresponding lobes preserves that displacement. An independent
double-precision replay of the eight initial choices reproduced both
large errors. Choosing the first signed raster position at each split
predicted 0.0231 Å RMS. Choosing the later position consistently
would also preserve the first-to-last displacement. The result does
not show that raster order itself is more accurate.

### Selection rule

1. Find the strict maximum in the original search window. At equal
   heights prefer the earliest signed (y, x) raster index. CUDA used to
   depend on which reduction lane held a maximum (#70).
2. Compare earlier positions against that fixed winner. Both centres
   must strictly exceed all eight neighbours. The centres must differ
   by at least two samples along one axis. Require the centre values and
   all eight point-reflected pairs of neighbours to agree within
   `4 * FLT_EPSILON * abs(peak)`. This is a numerical tie policy that
   can select a slightly lower peak. It excludes plateaux, a single
   interpolation shoulder and unrelated peaks of similar height.
3. Use the earliest qualifying centre and its own height for the
   existing quadratic fit. Keeping the comparison anchored to one
   winner prevents a chain of approximate ties. CPU and CUDA share
   [the predicate](../../../src/ccf_peak.h). No FFT weights, iteration
   limits, stopping thresholds, polynomial fit, patch rejection or
   acceptance tolerances changed. Isotropic weighting remains test-only.

A review found a flat shoulder that the initial non-strict rule
would accept. The final predicate requires two strict maxima. Tests
include adjacent samples, a plateau, unrelated slopes, exact CUDA lane
ties and the interpolation height. `AlignmentStability` and its CUDA
variant regenerate the nine-frame control and check the first update at
B factors 40 and 150. The prior Linux CPU and CUDA binaries failed this
test. On CUDA the middle frame was (−3.65915, 8.48113) pixels.

### How often did the CPU change its choice?

SCARF 3902850 built a CPU-only diagnostic from the current source
list with the archive's `drivers/counter.patch` applied using
`git apply --unidiff-zero`. It recorded the number of frames at
the start of each alignment iteration, then emitted a record on each
actual replacement of the original strict maximum. It left the
selection code intact. The positive control ran the five
`AlignmentStability` cases and passed. At B = 40, the first update
of the nine-frame case changed frames 4 and 8. At B = 150 it changed
frame 8. The diagnostic SHA-256 was
`28b5f921bd866c3dd77f04d43000fbdc5b2b1381cbdf2bcc151dcd1054813e0d`.

Job 3902854 ran the [full CPU survey](selection.csv) with that binary
and the original 228 CPU commands, changing only executable, output
and witness paths. Sixteen workers ran on four nodes with eight
assigned logical CPUs per worker. The driver verified the movie and
gain hashes. All 228 MRC pixel payloads and 228 movie STAR files
matched the uninstrumented CPU results byte for byte.

There were **zero replacements in 29,282 global and 528,736 local
searches**. Thus the reflected rule did not cause the real CPU changes
on this sample. Counting replacements does not measure how often a
symmetric pair was already ordered correctly. No counter ran on CUDA.
The real-data survey cannot establish that this choice is universally
safe or that it improves accuracy. In particular, the five-frame CPU
control below got worse.

## Motion truth and the regression

Values below are runtime field RMS errors in Å against known motion.
The existing limits are 0.20 RMS, 0.40 at the 95th percentile and 0.80
maximum. The [DC-only results](stage_c_pairs.csv) and the
[full strict replay](strict_replay.csv) preserve the individual verdicts.

| Nine-frame fixture | DC retained | DC removed only | DC removed and ties resolved |
| --- | ---: | ---: | ---: |
| Isotropic CPU | 0.051280 | 3.888480 | **0.023075 PASS** |
| Isotropic CUDA | 0.067785 | 0.243253 | **0.023078 PASS** |
| Production CPU | 0.384297 | 0.566761 | **0.210264 FAIL** |
| Production CUDA | 0.468842 | 0.175736 | **0.210261 FAIL** |

The isotropic regression is fixed. Both backends converge in five
iterations. The production runs converge in four but miss the RMS limit.
Against the unconditioned baseline no passing control became a failure.
Against the interim DC-only version, the CUDA production result lost a
pass while the two isotropic results gained passes. The shared numerical
rule was retained as specified [before replay](strict_plan.md).

With production weights each backend recorded 1 PASS, 13 FAIL and 2
UNIDENTIFIABLE across the 16 fully conditioned controls, the same counts
as the original baseline. Some existing errors grew. For example, CPU
`vel0-N5` changed from 0.264 to 0.519 Å. With isotropic weights 7/8
passed per backend. The historical `vel1-N20` failure remains around
10.47 Å. Agreement between backends cannot establish motion accuracy.

### Replay method

SCARF job 3902776 used one A100 40 GB and eight allocated CPUs. All 160
K and N jobs completed. All 80 CUDA processes were observed on the
assigned device. All 32 identity checks and 16 CPU reproduction checks
passed. The grader evaluated all 96 pairs. The 144 requested runtime
taps are distinct from the 16 default-build controls without a tap.
The earlier non-strict replay in job 3902763 gave the same pair report.
The two runs remain separate. The original October stop is preserved.

Reproduction uses the #289 control plan, ledger and driver at
`711c6edf` with the [two-line timing amendment](stage_c_amendment.md).
In a separate diagnostic tree at `96e7e7be` copy the candidate's
`src/ccf_peak.h` and apply [the source overlay](strict_controls.patch)
with `git apply --unidiff-zero`. Relink the two affected objects into
the experiment and isotropic builds using their existing Release SM80
flags. The overlay selects the new search only on conditioned stages.
The unconditioned path and default build retain their original code.
These builds retain the older STAR writer. The shipped source contains
no diagnostic arm selection.

| SCARF 3902776 item | SHA-256 |
| --- | --- |
| Experiment | `76e1f05e7a686a870fd4a37e6158e694e8dd3cf2ce668344936521ac142c5ff6` |
| Isotropic | `dc1cfa0098892138a6a7cec5d0dd20a605ad03ff0ff7e433385c1e2eddcf5e2b` |
| Raw manifest of 4,551 entries | `227f66dc28a526e9dc7f258f49613b247b85b435e0eb44aa899adbbb65013dd6` |
| Pair report | `3678fbc2f9361a640cae66db24b36a94da2dbf64335222251d72d3edbf3feaed` |

A second 160-job run on the original 80 GB A100 host used the same
overlay and the original compiler flags and libraries. All 96 runtime
and STAR pair verdicts matched SCARF. The maximum difference across the
384 reported RMS values was 7.11 × 10⁻¹⁵ Å. The process sampler did
not capture the GPU UUID on any of its 80 CUDA jobs. Treat this as
numerical replication only. Its raw manifest under
`/mnt/clathrin/alex-motioncorr-v1-20261212/strict-80/runs` has SHA-256
`3b2427e81f57839f64e384e646d8914cfb3c77b58ec9ced4053d8985983cb31f`.

## Checks on the release executable

These checks used the [tested source list](#which-revision-was-tested). Builds used CMake
Release with `BUILD_TESTING=ON`. CUDA builds used CUDA 12.8, SM80 and
GCC 11.5 on SCARF. Job numbers below refer to separate directories under
`/scratch/scarf1415/mc-v1-20261212`. Test counts include the focused
tests, counted once. The two CUDA builds have distinct binaries.

| Build | Check | Outcome |
| --- | --- | --- |
| Ubuntu 24.04, GCC 13.3, CPUs 48–55 | Full CPU CTest | 94/94 passed |
| Apple Silicon, fresh Release build | Full CPU CTest | 92 passed, 2 skipped (pbzip2 absent and Linux native staging) |
| SCARF 3902782, A100 40 GB | CUDA CTest | 95/95 ordinary and 53/53 hardware passed |
| SCARF 3902777, A100 40 GB | CUDA with nvCOMP 5.3 | 95/95 ordinary and 57/58 hardware passed on the first run |
| SCARF 3902809, same binary and hardware | Full nvCOMP repeat | 95/95 ordinary and 58/58 hardware passed |

The five focused CUDA-build checks passed on job 3902782. They were
`ReflectedPeak`, `AlignmentStability`, `CudaAlignmentStability`,
`CudaPeakFit` and `SyntheticRegression`. Ubuntu also passed the eight
Python suites in the CPU CI recipe and the exact synthetic reference
with 1–8 threads. Apple Silicon also matched its separate exact
reference at 1–8 threads. macOS used a fresh build with two compiler
jobs and serial CTest in a temporary RAM volume. The canonical
known-motion runner passed its own aggregate checks and retained
individual characterisation failures.
An early Ubuntu test archive omitted tracked fixture data. Restoring
the pinned files resolved those harness failures.

`StageProfileDeviceTiming` failed its CPU setup and teardown check on
3902777. The combined time was 79.937 of 172.971 ms, above 25%.
Both products and the stage accounting matched. On the same device
and binary, job 3902805 ran the unchanged test three times from shared
storage and three from node-local storage. All six passed, with
combined times from 5.316 to 13.876 ms. The original outlier remains
unexplained. A separate complete repeat on 3902809 used a copy of
the test directory with the same CTest definitions and binaries.
The original logs remain under `qual-3902777`. No test or timing limit
changed.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=ON
# For CUDA add -DCUDA=ON -DCMAKE_CUDA_ARCHITECTURES=80
# For nvCOMP also add -DUSE_NVCOMP=ON -DNVCOMP_ROOT="$NVCOMP_ROOT"
cmake --build build --parallel 8
ctest --test-dir build --output-on-failure -j2 -LE hardware
ctest --test-dir build --output-on-failure -L hardware
python3 tests/test_synthetic_regression.py --binary build/motioncorr --threads 1,2,3,4,5,6,7,8
```

| Executable | SHA-256 |
| --- | --- |
| Apple Silicon CPU | `45c6f0727b6d4398d55380f9eecde4b46c14013e0fb5f217a4c23a4c5ba21c65` |
| Linux CPU | `1443355e9ff7ffc731ba484b367bebe8730acf5008a73d75c6b25c7a2dde2df0` |
| CUDA | `09283d84b623e2ed94cf064738fd4f2bba54a2a1331ab1a47d1db0da0a894c91` |
| CUDA with nvCOMP | `783e4d7b9384f2e9bf2790a75d6702c4abc5ca09e526a1f1e858565665a66d5d` |

### Cross-check against the instrumented builds

SCARF 3902804 [reran the 32 production-weight cases](bridge.csv)
with the CUDA executable from 3902782, using the CPU path with CUDA
hidden and the GPU path with `--gpu 0`. Each row uses the input hashes
and CLI of its matching 3902776 `exp-both-prod` receipt, changing only
the executable and output path and omitting the diagnostic variables.
The job used the original K and N graders for STAR, with no tap.
All 16 GPU processes were observed. All 32 MRC pixel payloads, STAR
truth verdicts and convergence results matched the instrumented
versions. Coefficient precision can still change the STAR field RMS.
This connects the diagnostic result to the production executable,
including the nine-frame production failure.

### Tutorial movies

Job 3902782 [ran 24 producers](tutorial_runs.csv) and
[scored 24 comparisons](tutorial_pairs.csv). Job 3902804 checked
the witnesses, product payloads and convergence. Each of the four
settings used the same TIFF and gain hashes as #288, once global-only
and once with 5 × 5 patches for each movie. All global fits converged
and all 25 requested patches converged on every local run. All 12 GPU
processes were observed. All 16 experiment witnesses were valid.
This is an independent SCARF check. Formal #289 tier M on 4GPUs
remains separate.

```sh
motioncorr --i movies.star --o out --j 8 --use_own --dose_weighting \
  --dose_per_frame 1.277 --bfactor 150 --seed 1 --expected_frames 24 \
  --gainref Movies/gain.mrc --ingest float
# Local runs add --patch_x 5 --patch_y 5
# GPU runs add --gpu 0 --ingest_witness ingest.txt
python3 tools/compare_motioncorr.py --ref left/out --test right/out \
  --gate relaxed --test-log right/time-v.log --require-complete-coverage
```

The relaxed profile includes the 0.001 relative image RMSE limit.
The backend profile reports that limit separately and requires a
successful process log. Both retain the original shift, absolute image
and metadata checks. Field RMS uses all frames on the 129 × 129 grid
inset by 32 pixels. The 0.020 Å field diagnostic is separate from the
0.020 **pixel** trajectory test.

| CSV comparison | Left and right | Result |
| --- | --- | --- |
| C-BASE | Original CPU and original CUDA in the experiment | 4 FAIL |
| C-GOAL | Original CPU and conditioned CUDA | 4 FAIL |
| C-CPU | Original and conditioned CPU | 4 FAIL |
| C-COMMON | Conditioned CPU and conditioned CUDA | 4 PASS |
| product | Release CPU and CUDA, relaxed profile | 4 PASS |
| backend | Same product pair, backend profile | 4 PASS |

The original CPU image differed by more than 0.001 in all comparisons
against conditioned output. The release pairs stayed within 0.0000851
relative image RMSE and 0.00000537 Å STAR field RMS. All eight product
image payloads matched the corresponding conditioned experiment arm.
The older coefficient format explains why the experimental STAR and
runtime measurements need separate columns. For `00021-p5`, C-CPU
measured 0.01021 Å from STAR and 0.00326 Å at runtime. On C-COMMON
the old writer gave 0.0000588 Å from STAR. The same product images with
full coefficient precision gave 0.00000381 Å from STAR.

### Performance check

SCARF 3902804 compared the DC-only binary `e705aba7f4b0ff709ba7eabf56c4d614aa29383c543ab53696c4d3b88e64baef`
with the 3902782 release executable. The [raw times](perf.csv) cover
one 4096 × 4096 × 40 float MRC per process using the [#294 command](README.md#earlier-dc-only-candidate-and-its-limits)
on one A100-SXM4-40GB with eight CPUs and no gain, defects or dose
weighting. Each arm had one warm-up, then old/new/new/old twice.
The sampler observed all 30 GPU processes. All ten payloads per input
were identical. Median seconds, excluding warm-up, follow.

| Input | DC only | Candidate |
| --- | ---: | ---: |
| contrast025-s04 | 3.798 | 3.688 |
| contrast025-s09 | 3.704 | 3.677 |
| pedestal32-s01 | 3.710 | 3.675 |

The ranges overlap on each movie. This small comparison shows no clear
slowdown or general speedup. These timings do not cover alternating
EER and regular gains, long batches or CPU performance. Switching types
can reload the gain, rebuild the defect mask and discard CUDA plans.
C1 already keyed its single gain cache by EER status and invalidated
the CUDA cache on a generation change. The new file names do not add
that cache miss. The cost of alternating movies is unmeasured.

Matching output alone cannot establish how often a tie was resolved. The new
four-epsilon boundary covers about four to eight float spacings at
normal amplitudes. Peaks on opposite sides of that boundary can still
produce different results.

### Did the tie change affect the original movie panel?

Job 3902818 [matched all 40 image payloads](panel.csv) across the
previous DC-only run (3902673) and this candidate (3902797). These
are ten movies, one per family, both grids and both backends. Each
comparison used the same input hash and arguments, allowing different
output paths. The maximum total STAR field difference on the diagnostic
grid was zero. This comparison measures the observed effect on outputs.
The production executable has no counter. See the [instrumented CPU survey](#how-often-did-the-cpu-change-its-choice).

### A one-pixel failure

On `e10361-00` with 5 × 5 patches the STAR field gap was only
0.00000484 Å RMS. One top-row pixel at zero-based (4715, 0) differed
by 17.9784, above the maximum of 5. The STAR fields predict different
sampling decisions there. The inherited warp switches from bilinear
interpolation to a single boundary sample when either coordinate goes
out of range. A small field difference near this boundary can cause a
large intensity difference.

In SCARF job 3902816 the [diagnostic build](edge.patch) reproduced
the independently estimated CPU and CUDA payloads at both grids.
It then used the CPU global shifts and fitted polynomial on CUDA.
At 5 × 5 the [maximum error fell to 0.0295](edge_replay.json) and
the original pixel differed by 0.000061. At 3 × 3 the maximum was
0.975 in both runs. This isolates field sensitivity on this movie.
The original 5 × 5 backend failure stands. A different boundary rule
would change how the estimator is applied and needs separate review.

For this diagnostic only, apply the patch to the manifest revision
using `git apply --unidiff-zero`. The resulting CUDA executable had
SHA-256 `b0181826a6e1e34d8a66ba0fbef441f93fd7825114df3f707aab3b144c325d36`.
Repeat the movie command with a fresh `MC_CHECK_FIELD` path on the CPU,
then with that variable unset on CUDA and finally with the saved path
on CUDA. Use a different output directory each time. The file holds
62 pairs of global shifts and 18 pairs of polynomial coefficients.
The patch accepts this unbinned 5760 × 4092 × 62 geometry only.

## Separate CUDA precision patch

### First attempt and negative results

The first attempt is preserved in the archive as `drivers/warp_precision.patch`
(SHA-256 `ebf7d093916f6c033c988daee025a691ef1c1a618c33da16a318654c6d8ab4ce`).
This build contained no field overrides. It is retained as a failed control. It changes CUDA
reconstruction arithmetic and extends the existing hardware regression
test. It can affect every pixel, including interior pixels. It requires
its own qualification before it can be considered for inclusion.

SCARF 3902848 built the extended test against the original CUDA warp.
All four new cases failed. They exercise both axes, at a boundary and
in a fallback sample. The original controls passed. With the precision
change the extended test and both mutants passed. The executable
SHA-256 is `fab4e82405b121e81c163721ddf493ffb8472ab7c4521d8da40ee4308d9e3110`.


The first attempt passed 95/95 ordinary and 51/53 hardware checks.
`CudaDoseNormalization` and `CudaDoseSessionPlan` failed their exact
pixel checks. The non-polynomial session controls passed. Evaluating
the displacement in double before casting it back to float also
changed the interpolation weights. The motion model and dose
normalisation equations were unchanged. This attempt is excluded
from the proposed changes. The frozen dose oracles remain unchanged.

SCARF 3902849 tested the [30 outliers and seven controls](first_warp.csv).
The extra controls passed the candidate gate with maximum image error
at least 4 or absolute RMSE at least 0.0195. These conditions selected
inputs only. The gate itself stayed fixed. All 37 published CUDA fields
matched those of the candidate. The 29 native failures and eight passes
held. The binary produced different pixel hashes on each of the three
timing inputs. The archive preserves the first attempt and its timings.

### Revised source-cell selection

The proposed follow-up is `drivers/cell.patch` in the archive
(SHA-256 `6de7701750cb0d5d9d18856fa6e1c7b84eeaa5cdd52c5b73ea8257ba9280ab46`).
It applies directly to the current candidate. It retains the original
float calculation of the interpolation targets and evaluates the
model separately in double to choose the source cell. When the two
evaluations straddle an integer, weights are clamped to the selected
cell to avoid extrapolation. Some pixels can therefore still change.
There is no change to how motion is estimated, the CPU border policy
or the test tolerances.

The extra spatial test uses a 64 × 64 X ramp, a half-pixel X shift
and a Y displacement of 21 plus the normalised X coordinate times
2⁻²⁰. The two coefficients are exactly representable in float. At
(48, 21), double precision gives 21 + 2⁻²² and the CPU samples column
47. Rounding to 21 makes the GPU interpolate 47.5 instead. The test
caught the original error at 31 sites in row 21. All five new cases
failed against the unmodified warp. All passed with the revised code.
Both mutations of the floor calculation were still detected.

SCARF job 3902858 built the revised executable, SHA-256
`a0a2e50b09581f73eb95d19555a5233cfa432920c11b53eae94c78431fd0a745`.
Job 3902860 added only the field override from `residual.patch` to
that build for the [matched-field replay](cell_diagnostic.json).
The diagnostic executable SHA-256 was
`528f8ca38481c3c4298e9e67192d3b7aa189fa4325be10727c99ea07def6ebbf`.
The device checks ran on job 3902862. Both exact dose controls that
failed previously passed. The two fixed-field maxima on `e10216-08`
were again 0.01297 and 0.01189. The independent reconstructions kept
their original maximum errors.

### Follow-up performance and scope

SCARF 3902862 compared [30 timed runs](cell_perf.csv) on the same
A100-SXM4-40GB with eight CPUs. It used the [same three input recipes
and interleaving](#performance-check) as the earlier check. All 30
processes were observed and all image payloads matched within each
input. The following figures are median seconds for the four measured
runs per arm, excluding the warm-up. Compare within this allocation.

| Input | Candidate | Revised selection |
| --- | ---: | ---: |
| contrast025-s04 | 2.663 | 2.604 |
| contrast025-s09 | 2.659 | 2.622 |
| pedestal32-s01 | 2.800 | 2.790 |

Within each pair the ranges overlap. The revised kernel evaluates
two spatial polynomials per axis. Its extra arithmetic has not been
measured on consumer or workstation devices with lower double-precision
throughput. This test cannot resolve small differences or establish a
speedup. These comparisons used the default double-precision CPU
model. They do not qualify builds with single-precision `RFLOAT`.

Job 3902862 also repeated the [37 native GPU comparisons](cell_native.csv)
using the revised executable against the saved CPU outputs. The input
hashes, CUDA ingest, STAR shifts, model coefficients and local rows
were checked against the main sweep. Every CUDA process was observed.
All 29 failures and eight passes retained their verdicts. No maximum
absolute pixel error changed. Relative RMSE changed in 21 pairs.
`e12963-05` at 5 × 5 still exceeded 0.001. This follow-up has no
demonstrated benefit for the native gate on these inputs. The remaining
191 pairs have not been retested with it.

The revised build passed all 53 hardware tests on 3902862. The initial
ordinary suite passed 94/95 in CPU-only allocation 3902858. The scheduling test
reached a CUDA driver query for `--gpu 0` and failed with a driver
version error. This probe runs even in the non-hardware
suite. The unchanged suite passed 95/95 on the GPU node in job
3902869. Both attempts used the same executable and CTest definitions.

Keep this change separate. It fixes an observable discrepancy with a
common input field. Changing the inherited interpolation convention
to force agreement when the fields differ would require a separate
scientific decision.
