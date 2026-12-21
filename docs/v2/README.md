# MotionCorr v2 (`research/nextgen_mc`): current status

## Current result

On the RELION 3.0 tutorial dataset (24 K2 movies, 200 kV, 4,452 particles), v2 gives a
**higher-SNR 3D reconstruction than v1** through a full, independent RELION 5 refinement of each arm:

| v2 vs | SSNR ratio ρ, 5 paired seeds (mean ± SD) | ρ, LOMO jackknife ± SE (z) |
|---|---:|---:|
| `v1` (`031ccc93`) | **1.113 ± 0.012** (5/5 seeds) | 1.122 ± 0.029 (+4.2) |
| `v1` + cubic interpolation (`41dc2e56`) | 1.084 ± 0.005 | 1.083 ± 0.029 (+2.9) |
| `nextgen` prototype (#317 `34160a73`) | 1.018 ± 0.003 | 1.011 ± 0.018 (+0.6) |

ρ is the median ratio of half-map SSNR, `2·FSC/(1−FSC)`, over 8–3 Å shells. A ρ of 1.11 is worth
about 11% more particles. The noise controls calibrate it: v1 with 5% / 20% added noise variance
gives 0.942 / 0.829, against 0.952 / 0.833 expected; a v1 re-run gives 0.999. Mean d0.143 is
3.13 Å for v2 vs 3.18 Å for v1. The gain survives phase randomisation (masked residual +0.0015),
so it is not a mask or correlated-noise artefact.

On the held-out synthetic known-motion census (36 movies, 14 motion and detector classes), v2's
RMS motion-field error is **0.59× v1's** (0.103 vs 0.175 Å; B_mot 0.49 vs 1.58 Å²) at `d1297a73`.
v2 is better than v1 in all 14 classes, from 0.32× (out-of-model motion) to 0.97× (5-frame movies),
with 0/36 failures (`docs/v2/truth_20261219_final.json`).

**Second detector (K3, EMPIAR-10579, 64 movies, 4× binned):** with the weak-frame Stage 0 fix (#326),
v2/v1 ρ is **1.665 ± 0.027 SD** (3 paired seeds, 3/3 gains; LOMO 1.709 ± 0.164 SE) against v1 with
`--group_frames 4`, and 1.719 against default v1. Mean d0.143 is 2.185 vs 2.443 Å. Before the fix,
v2 failed on this set (noise-peak Stage 0 capture). [Report](eval_dataset2.md).

**Speed** on one A100, quiet host, with the 2× numeric defaults (`docs/v2/performance.md` section 7,
branch `perf/v2-2x-numeric-20261221`): 1.98× faster than v2 before the speed PRs on the 24 tutorial
movies, 2.37× on 12 and 2.04× on 4 movies of 4096²×40. Against v1 that is 1.82×, 2.43× and 1.81×, and
2.59× on 8 K3 movies. A single tutorial movie is still 0.92× v1 (start-up cost); a single 4096² movie
is 1.21×. Peak GPU memory is 7.1–12.2 GiB vs 3.3–6.1 GiB for v1. The new defaults keep the DEV census
(−1.95%), refinement ρ vs `v2_candidate3` (0.9964 paired) and TEST census (−3.2%) within gates;
`--legacy_numerics` restores the old numbers. K3 science has not been re-checked with them.

"v2" in the tutorial refinement is #323; its arm `v2_candidate3` was produced at `d5f99801`. The
merged `v2` head (#325–#328) reproduces those 24 micrographs within the 3e-5 gate (median relRMSE
8.9e-8, max 1.2e-7; #327's float-order changes, the merge itself is at the 2e-8 repeat floor
against #327) with 0/24 Stage 0 pooling triggers, so the tutorial ρ still applies
([merge validation](merge_validation_20261221.md)).

**After Bayesian polishing:** v2/v1 ρ is **1.020 ± 0.016** (3 paired seeds, one polishing split); polish gains are **22.3% for v1 / 10.8% for v2**. Most of the pre-polish lead closes; [protocol, uncertainty and MPI resource caveat](engine.md#bayesian-polishing-integration-2026-12-20).

## What v2 changes

- **Motion model:** a likelihood fit of a smooth field (5×5 cubic B-spline in space ×
  relaxation modes in dose), frame-0 gauge, coupled leave-one-out Fourier objective with empirical
  Bayes regularisation (#317).
- **Reconstruction:** tiled Fourier warp with Grant–Grigorieff dose weighting (#317).
- **Detector defects:** dead clusters, judged against their own boundary ring, and invalid-gain
  pixels are masked, inpainted and down-weighted in the likelihood. Hot/cold pixels are replaced
  (#323).
- **Speed:** native TIFF/MRC ingest, a resident GPU pipeline and an overlapped multi-movie driver
  (#320).

Where the gain over v1 comes from (refinement attribution, `docs/v2/eval_refinement.md`): the
motion field gives about 80% of #317's gain. Interpolation gives the rest; cubic B-spline equals
the Fourier warp. Defect masking adds 1.8–2.7% more. Refining the gain reference
leave-one-out *lost* 1.1% (5/5 seeds), so it stays off (`--refine_gain`).

## How to test

| What | Where | Command |
|---|---|---|
| Unit and parity tests (49) | `research/nextgen_mc/tests/` | build `research/nextgen_mc/cuda/build.sh` (check its exit code; GPU tests skip without the library), then `python3 -m unittest research.nextgen_mc.tests.test_nextgen_mc research.nextgen_mc.tests.test_v2_engine research.nextgen_mc.tests.test_capture_failures research.nextgen_mc.tests.test_low_snr_capture` |
| Known-motion truth benchmark | `tools/mceval/truth/`, `docs/v2/eval_known_motion.md` (#319) | `python3 -m tools.mceval.truth.score_arm score --manifest tools/mceval/truth/manifest_test.json --fixtures-root <test_fixtures> --arm-dir <arm> --arm-name <name> --format field_npz --out <json>` |
| Real RELION refinement benchmark | `tools/mceval/refine/`, `docs/v2/eval_refinement.md` (#322) | `python3 -m tools.mceval.refine.run_eval {setup,ctffind,extract,refine,lomo,analyze} ...` on an arm directory of 24 DW + 24 noDW micrographs |
| Wall time vs v1 | `docs/v2/performance.md` (#320) | paired, order-alternating A/B on an otherwise idle host |

Tune on the DEV census only. The TEST census was scored three times in this work, each time
after review fixes, never for tuning, and a fourth time on 2026-12-21 for the frozen 2× numeric
defaults (0.0998 Å, −3.2% vs `d1297a73`, no class worse); record any further TEST evaluation.

## Limitations

- **Two real datasets**: K2 tutorial (200 kV, 24 movies) and one K3 acquisition (64 movies, 4× binned,
  3 seeds). Not checked on native super-resolution, EER or higher-drift samples.
- Movies whose Stage 0 graph stays inconsistent after pooling are excluded (`failed_movies.json`, no
  output or STAR entry); the CLI exits nonzero only if every movie fails.
- The LOMO jackknife SE is conditional on poses refined on all 24 movies; the 5/5 paired-seed
  agreement covers refinement-to-refinement variation.
- **A single tutorial movie is still slower than v1** (0.92× with the 2× numeric defaults), and v2 needs
  7–12 GiB of GPU memory. The 2× numeric defaults change Stage 0, where the K3 fix lives, and have not
  been re-checked by a K3 refinement.
- Polishing closes most of the tutorial lead (ρ 1.020 after polishing); polishing parameter training
  is unrun. Batch `--write_relion_star` supports RELION Bayesian polishing; `--refine_gain` stays on the per-movie path ([polishing protocol and results](engine.md#bayesian-polishing-integration-2026-12-20)).
- GPU float atomics make outputs non-bit-reproducible between runs (see above).
- Stage 3 applies one translation per 320-px tile core, so strong local strain attenuates high frequencies (on an affine 1% expansion probe, transfer at 0.35 cyc/px drops to 0.738). The new `stage3_max_intratile_spread_px` diagnostic warns above 0.55 px (`T(0.35) ≈ 0.98`); on the 24 tutorial movies median spread is 0.227 px with 2/24 above threshold (`00031`: 1.89 px, `00043`: 1.22 px), and on the 36-movie TEST census 30/36 are ≤ 0.376 px while all 3 `exp_r3_doming` (1.24–1.69 px) and all 3 `outmodel` (1.51–1.83 px) exceed 0.55 px. Opt-in `--stage3_adaptive_tiles` shrinks those cores (+5.6% batch wall time on the tutorial). The spread is a worst case over tiles and frames: the over-threshold census classes still keep measured high-band transfer of 0.990 (`outmodel`) and 0.987 (`exp_r3_doming`), the same as low-spread classes (0.98–1.02), so the default stays off. The affine probe strains every tile in every frame; data with that kind of deformation should use the flag.
- Movie `20170629_00031_frameImage` stops at `max_iters = 80` with a 0.012 px final step (legacy numerics; the new default cap is 40).
- v2 is a research module in Python + CUDA under `research/`, separate from the v1 C++ program.

## PRs

- #317 `nextgen_mc` prototype → #320 native/GPU speed path → #323 v2 engine (stacked, in that
  order).
- #319 known-motion benchmark and #322 refinement benchmark, both based on `main` and independent of
  the stack.
- Merged into `v2` on 2026-12-21: #326 K3 dataset and weak-frame Stage 0 fix, #325 batch RELION motion
  STARs and polishing, #328 GPU Stage 0 pooling, #327 throughput/VRAM (with a fix for id()-keyed caches,
  `8cb7b663`).
- Detail: `docs/research/nextgen_mc_20261218/REPORT.md` (#317), `docs/v2/performance.md`,
  `docs/v2/engine.md`, `docs/v2/eval_known_motion.md`, `docs/v2/eval_refinement.md`,
  `docs/v2/eval_dataset2.md`.
