# Known-motion truth benchmark (`tools/mceval/truth/`)

Engine-agnostic benchmark that scores any motion-correction arm against ground-truth
displacement fields, image-level spectral transfer, and the model-matched Cramér–Rao bound
(CRB) on a frozen held-out synthetic TEST census (plus the earlier DEV census reported
separately).

## Metrics

All field metrics are evaluated on a fixed `129 × 129` interior spatial lattice spanning
`[32, nx - 33] × [32, ny - 33]` (matching `tools/check_realistic_motion.py`).
Let `E(f, p)` be the estimated applied field (`-injected_motion`), `T(f, p)` the true
applied field (both in unbinned pixels, `bin_factor = 1`), `e(f, p) = E(f, p) - T(f, p)`,
and `w_f` normalized per-frame dose weights (`sum_f w_f = 1`; uniform here).

- **(a) Relative (sharpness) error — gauge-invariant.**
  `r(f, p) = e(f, p) - sum_{f'} w_{f'} e(f', p)`.
  Reports RMS, P95, and max of `||r||_2` in Å (and px), plus the equivalent motion B-factor
  `B_mot = 8 π² · <|r_A|²> / 2 = 4 π² · RMS(r_A)²` [Å²] (per-axis Gaussian envelope
  `exp(-B_mot / (4 d²))`).
- **(b) Absolute (registration) error — two gauges, reported separately.**
  - `frame0`: `(E(f, p) - E(0, p)) - (T(f, p) - T(0, p))`.
  - `centroid`: `(E(f, p) - bar_E) - (T(f, p) - bar_T)`, where `bar_X` is the global
    dose-weighted spatio-temporal mean across all frames and lattice positions.
  A constant per-position offset `c(p)` leaves (a) unchanged while changing (b).
- **(c) Spectral transfer.**
  Non-dose-weighted corrected sum vs continuous `truth_scene_2d` using the bands of
  `tools/check_realistic_image.py` (`[0.01, 0.04], [0.04, 0.08], [0.08, 0.12], [0.12, 0.16]`
  cycles/px): reports `T_inband`, `T_hi` (`[0.12, 0.16]`), `FRC_inband`, and border RMSE.
- **(d) CRB efficiency `η = CRB / MSE`.**
  Uses the unknown-template Fisher-moment formulation from PR #309 (`af20d092:tools/research/crb_audit.py`),
  evaluated in `tools/mceval/truth/crb.py` over frames `2..N` in the `frame0` gauge.
  Applies only to in-model polynomial classes without unmodeled detector defects
  (`inmodel_d05/d1/d2/d4`, `large_drift`, `frames5`, `frames9`, and `zero_control`, which
  lies inside the polynomial span and measures hallucination efficiency). Marked
  `crb_applicable: false` with reason for `outmodel`, `exp_r3_doming`, and `defect_*`.
- **(e) Failures.**
  A movie fails if its exit code is nonzero, any estimated field entry is non-finite
  (NaN/Inf), or global drift error exceeds `1.0 px` (`max_f ||global_est_f0(f) - global_truth_f0(f)||_2 > 1.0`).

## Census splits

- **TEST (frozen, held out): `tools/mceval/truth/manifest_test.json`** (sha256 `aa4db6e41eb5…`).
  36 movies at tutorial geometry (`3838 × 3710`, `0.885 Å/px`, `300 kV`, `24` frames except
  `frames5`/`frames9`), **42.22 GiB** on scratch at
  `/mnt/clathrin/alex-research-20261219/evalTruth/test_fixtures`.
  Fresh `scene_seed = 918273`, single shared synthesis halo `margin = 112 px` (covers
  `large_drift` without clipping so every movie shares the same `truth_scene_2d.npy`; its
  `truth_scene_2d.json` sidecar records the `scene_key`, and `score_arm` reuses the cache only on an
  exact key match, otherwise re-synthesizing, ~18 s per scene), and
  fresh `noise_seed`s (`s10–s12`, derived via SHA-256 offset `>= 100000`).
  Classes:
  - `inmodel_d05`, `inmodel_d1`, `inmodel_d2`, `inmodel_d4` (3 seeds each; `0.5/1/2/4 e/Å²/frame`)
  - `outmodel` (3 seeds; sinusoidal field)
  - `exp_r3_doming` (3 seeds; exponential early jump + radial `r³` doming + swirl)
  - `zero_control` (3 seeds; Poisson noise with zero displacement)
  - `large_drift` (3 seeds; global end-to-end drift `~78.4 px`, beyond 50 px)
  - `defect_gain`, `defect_dead` (`~0.02%` exact zeros), `defect_hot` (`~0.005%`),
    `defect_k2_combo` (2 seeds each; run with defect detection enabled, `--skip_defect` omitted)
  - `frames5`, `frames9` (2 seeds each; in-model polynomial, `1.0 e/Å²/frame`)
  Forward–inverse closure across all expectation groups was `≤ 1.42e-12 px`.
- **DEV (not held out): `tools/mceval/truth/manifest_dev.json`** (sha256 `a19916a23bea…`).
  24 existing `4096 × 4096 × 40` fixtures from PR #317 (`s00–s02`, `scene_seed = 238267`),
  reused read-only from `/mnt/clathrin/alex-research-20261218/trackD/fixtures_realistic`.
  Note: the harness failure gate caught that PR #317 generated `exp_r3_doming-d05-s00` from
  `exp_r3_doming_4096x40.npy` (`dose=1.0` in the displacement formula) while sampling Poisson
  noise at `dose=0.5`. `manifest_dev.json` records `motion_dose=1.0` on that one legacy entry
  to match the stored pixels.

Reproduce the TEST census on scratch:

```bash
python3 -m tools.mceval.truth.generate_census test \
  --out-root /mnt/clathrin/alex-research-20261219/evalTruth/test_fixtures \
  --manifest tools/mceval/truth/manifest_test.json
```

## Arms and provenance

Executed on `4GPUs`, physical GPU 1 (`CUDA_VISIBLE_DEVICES=1`, UUID
`GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d`), CPUs `24-47`, under
`flock /tmp/motioncorr-gpu1-correctness.lock`.

| Arm | Source commit | Artifact sha256 (prefix) | Flags / config | TEST mean wall (compute) | DEV mean wall (compute) |
| --- | --- | --- | --- | ---: | ---: |
| `v1` | `031ccc93` (`v0.1.0-rc2`) | `71090596112c` | `--use_own --patch_x 5 --patch_y 5 --bin_factor 1 --save_noDW` | 0.94s (0.94s) | 1.18s (1.18s) |
| `v1_cubic` | `41dc2e56` (PR #314) | `12ad0c245f0e` | same + `--local_interp cubic` | 0.90s (0.90s) | 1.18s (1.18s) |
| `v2cpp` | `41dc2e56` (PR #314) | `12ad0c245f0e` | same + `--motion_engine v2` (ols + cubic) | 0.88s (0.88s) | 1.24s (1.24s) |
| `nextgen` | `34160a73` (PR #317) | `d167c1bd89f3` (`libnextgen_mc_cuda.so`) | `bspline(5) + relaxation`, `output_gauge=frame0`, no DW/blur/env | 3.38s (2.43s) | 6.48s (4.43s) |
| `truth` | oracle | — | exact `-displacement(r, f, x, y)` | 0.00s | 0.00s |

All runs passed `skip_defect=True` on defect-free movies and `skip_defect=False` on `defect_*`.
2D `sum.mrc` outputs were deleted after scoring transfer (`--drop-sums`) to keep scratch usage
at `43 GiB` (under the 50 GB budget); all 36 TEST movies and per-movie field outputs
(`.star` / `field.npz` / `RUN.json`) remain on scratch.

Note on recorded GPU UUID: `run_arms.py`'s initial `_gpu_uuid()` read line 0 of `nvidia-smi`
ignoring `CUDA_VISIBLE_DEVICES=1`. The helper is now fixed, and `gpu_uuids` in the committed
`results/*_combined.json` records physical GPU 1 matching `RUN.json`'s `cuda_visible_devices: "1"`.

## Results

Full per-movie results and scoreboards are committed under `tools/mceval/truth/results/`:
- TEST: `test_combined.json`, `test_scoreboard.md`
- DEV: `dev_combined.json`, `dev_scoreboard.md`

### Key TEST findings (0/36 failures for all arms)

- Overall `RMS(r)` / `B_mot` vs `v1` (`0.1754 Å`, `1.575 Å²`, `η = 0.053`, `T_inband = 0.9850`, `T_hi = 0.9295`):
  - `v1_cubic`: `0.1754 Å` (`1.00x`), `1.575 Å²` (`1.00x`), `η = 0.053`, `T_inband = 0.9928`, `T_hi = 0.9682` (confirms identical field, pure cubic transfer gain).
  - `v2cpp`: `0.1456 Å` (`0.83x`), `1.243 Å²` (`0.79x`), `η = 0.088`, `T_inband = 0.9938`, `T_hi = 0.9728`.
  - `nextgen`: `0.1105 Å` (`0.63x`), `0.584 Å²` (`0.37x`), `η = 0.121`, `T_inband = 0.9980`, `T_hi = 0.9950`.
- On in-model 24-frame classes (`d05–d4`) and `large_drift`, `v2cpp` cuts `RMS(r)` to `0.68–0.77x` of `v1` (`B_mot` `0.46–0.58x`) and roughly doubles `η` (`0.05–0.06 → 0.08–0.13`). `nextgen` matches or edges `v2cpp` on `d1–d4` and `large_drift` (`η` `0.12–0.25`).
- On out-of-model classes (`outmodel`, `exp_r3_doming`), `v2cpp` stays close to `v1` (`0.97–0.98x`, limited by the 18-term polynomial model), while `nextgen` drops `RMS(r)` to `0.32x` (`outmodel`) and `0.42x` (`exp_r3_doming`) and `B_mot` to `0.10x` and `0.18x`.
- On `defect_gain` and `defect_k2_combo`, `v2cpp` (`0.87x`) slightly outperforms `nextgen` (`0.88x`, `0.94x`); on `frames5`, `v2cpp` (`0.1798 Å`, `0.86x`) beats `nextgen` (`0.2299 Å`, `1.10x`).
- All arms captured `large_drift` (`~78.4 px` end-to-end global drift) with `0/3` failures.

## How to add and score a new arm

1. Write one subdirectory `<arm_dir>/<movie_id>/` per manifest movie ID using either format:
   - **`motion_star`**: MotionCorr per-micrograph `.star` (`bin_factor=1`), optional non-DW `.mrc` sum, and optional `RUN.json`.
   - **`field_npz`**: `field.npz` containing:
     - `field_applied_px`: float64 `[n_frames, 16641, 2]` in unbinned pixels, MotionCorr applied-field convention (`-injected_motion`)
     - `x`, `y`: float64 `[16641]` matching `interior_lattice(nx, ny, n=129, margin=32)`
     - optional `sum.mrc`: 2D float32 non-DW sum (for spectral transfer)
     - optional `RUN.json`: `commit`, `binary_sha256`, `gpu_uuid`, `exit_code`, `wall_sec`, `compute_sec`.
2. Score against the frozen TEST manifest:

```bash
/home/alex/miniforge3/envs/cil/bin/python3 -m tools.mceval.truth.score_arm score \
  --manifest tools/mceval/truth/manifest_test.json \
  --fixtures-root /mnt/clathrin/alex-research-20261219/evalTruth/test_fixtures \
  --arm-dir /path/to/new_arm_outputs \
  --arm-name my_new_arm \
  --format field_npz \
  --out results_my_new_arm.json
```

3. Merge with baseline arms to render a scoreboard:

```bash
/home/alex/miniforge3/envs/cil/bin/python3 -m tools.mceval.truth.score_arm merge \
  --inputs test_v1.json test_v1_cubic.json test_v2cpp.json test_nextgen.json results_my_new_arm.json \
  --baseline v1 \
  --out-json test_combined.json \
  --out-md test_scoreboard.md
```

## Self-validation

`tools/mceval/truth/test_harness.py` (10/10 passing):
- `truth` oracle scores exact `0.0` on all field metrics and `0` failures.
- Injected `N(0, 0.1 px)` per axis matches predicted `RMS(r)` and `B_mot`.
- Sign-flipped field fails catastrophically (`drift_err_max_px > 1.0`).
- Constant per-position offset leaves metric (a) unchanged and shifts (b).
- `eta` scales as `1/4` when error doubles.
- NaN field, nonzero exit code, and `> 1 px` global drift each trigger failure.
- `field_npz` and `motion_star` adapters round-trip accurately on non-square geometry.
- `exp_r3_doming` and `large_drift` inverse closures stay `< 1e-7 px` and `large_drift > 50 px`.
- A cached truth scene is reused only when its sidecar `scene_key` matches; a stale or missing sidecar forces re-synthesis.

## Limitations

- `bin_factor = 1` only (MotionCorr writes mixed units for global vs polynomial shifts when `bin_factor ≠ 1`).
- Synthetic fixtures do not model CTF, ice thickness variation, sample radiation damage, or real K2 correlated noise.
- `large_drift` (`~78.4 px` over 24 frames) did not trigger default v1 capture failure; a steeper jump or larger drift would be needed to probe the failure boundary.
- Single-pass wall times reflect uncontended GPU 1 execution and include file I/O (not steady-state throughput benchmarks).
