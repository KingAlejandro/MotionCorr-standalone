# Real-Refinement Evaluation Benchmark (`tools/mceval/refine/`)

Primary real-data endpoint for comparing MotionCorr engines on the 24 RELION 3.0 tutorial beta-galactosidase movies (`3710×3838×24`, `0.885 Å/px`, `200 kV`, `Cs 1.4 mm`, `1.277 e⁻/Å²/frame`).

Earlier 3D comparisons reconstructed particles with **fixed poses** from `Refine3D/job029`, which were refined against `v1` micrographs and therefore favor `v1` (requiring a 6-parameter micrograph-to-micrograph origin correction to evaluate `nextgen_mc`). This benchmark gives every arm its own CTF estimation, re-extraction, gold-standard 3D auto-refinement, post-processing, and leave-one-movie-out (LOMO) jackknife using each arm's **own** refined poses.

## Current Results (2026-12-19)

**Current v2 arm:** `v2_candidate3` (`d5f99801` on `#320` `dafdee15`, boundary-ring dead-pixel rule, `zero_stripe_axes=True`, `radial_gate=auto`, raw gain, `10.82s` / `0.451 s/movie`): vs `v1` LOMO `ρ = 1.1223 ± 0.0292` (`z = +4.19`), paired 5-seed `1.1132 ± 0.0120` (`5/5` wins); vs `v1_cubic` LOMO `1.0831 ± 0.0288` (`z = +2.88`), p5 `1.0838 ± 0.0047`; vs `nextgen` (`#317`) LOMO `1.0109 ± 0.0176` (`z = +0.62`), p5 `1.0177 ± 0.0034`; vs `eng_ng_defects` LOMO `0.9997 ± 0.0091` (`z = -0.04`), p5 `0.9912 ± 0.0060`.

Committed machine-readable results and generated scoreboard: [`docs/v2/eval_refinement_20261219/results.json`](eval_refinement_20261219/results.json), [`docs/v2/eval_refinement_20261219/scoreboard.md`](eval_refinement_20261219/scoreboard.md), [`docs/v2/eval_refinement_20261219/attribution.json`](eval_refinement_20261219/attribution.json), and [`docs/v2/eval_refinement_20261219/v2_candidates_summary.json`](eval_refinement_20261219/v2_candidates_summary.json). Full scratch artifacts: `/mnt/clathrin/alex-research-20261219/evalRefine/` on `4GPUs` (`proj/` trimmed to `24 GB` after deleting extracted stacks and LOMO fold postprocess MRC maps; `arms/` retains all 14 evaluated arms = `36 GB`).

All required controls pass. Under independent per-arm refinement, `nextgen` beats `v1` on `5/5` seeds (`ρ = 1.1004 ± 0.0227`, `z = +4.43` LOMO; paired 5-seed `1.0936 ± 0.0060`) and beats `v1_cubic` on `5/5` seeds (`ρ = 1.0689 ± 0.0169`, `z = +4.08` LOMO; paired 5-seed `1.0623 ± 0.0087`). The gain survives phase randomization and appears in unmasked FSC.

### Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)

Seeds `101, 202, 404` ran on physical GPU 3 (`GPU-b2cb2c39-8524-17fb-73a8-80cd61dbf83d`, CPUs `72-119`); seeds `303, 505` ran on physical GPU 1 (`GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d`, CPUs `24-47`). Every seed ran on the same physical GPU for every arm. LOMO jackknife uses seed `101` (24 folds, each arm's own final refined poses).

| Arm | Seeds | ρ (LOMO vs `v1`) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `v1` | 5 | 1.0000 (ref) | 1.0000 (ref) | 3.180 [3.154, 3.218] | -38.2 [-43.4, -35.0] | — | — | — |
| `v1_rerun` | 3 | 0.9987 ± 0.0159 (-0.08) | 1.0000 ± 0.0002 | 3.176 [3.154, 3.218] | -38.1 [-43.4, -34.7] | -0.0002 ± 0.0018 | -0.0001 ± 0.0045 | +0.0013 ± 0.0048 |
| `v1_noise05` | 3 | 0.9417 ± 0.0165 (-3.53) | 0.9464 ± 0.0076 | 3.187 [3.154, 3.251] | -38.9 [-43.9, -35.0] | -0.0040 ± 0.0024 | -0.0125 ± 0.0073 | -0.0133 ± 0.0114 |
| `v1_noise20` | 3 | 0.8290 ± 0.0268 (-6.37) | 0.8170 ± 0.0112 | 3.251 [3.251, 3.251] | -41.9 [-44.9, -38.5] | -0.0162 ± 0.0030 | -0.0392 ± 0.0098 | -0.0333 ± 0.0093 |
| `v1_cubic` | 5 | 1.0292 ± 0.0142 (+2.05) | 1.0286 ± 0.0053 | 3.167 [3.154, 3.218] | -34.3 [-38.8, -30.7] | +0.0016 ± 0.0012 | +0.0074 ± 0.0024 | +0.0076 ± 0.0069 |
| `nextgen` | 5 | 1.1004 ± 0.0227 (+4.43) | 1.0936 ± 0.0060 | 3.142 [3.124, 3.154] | -34.6 [-37.6, -32.3] | +0.0064 ± 0.0019 | +0.0231 ± 0.0055 | +0.0316 ± 0.0131 |
| `v2_candidate` (`95a166c2`) | 5 | 1.1268 ± 0.0292 (+4.33) | 1.1121 ± 0.0129 | 3.136 [3.093, 3.186] | -35.3 [-38.6, -32.9] | +0.0073 ± 0.0021 | +0.0279 ± 0.0039 | +0.0324 ± 0.0074 |
| `v2_candidate2` (`3ff318e7`) | 5 | 1.1264 ± 0.0327 (+3.87) | 1.1090 ± 0.0141 | 3.142 [3.093, 3.186] | -36.4 [-40.4, -33.3] | +0.0074 ± 0.0023 | +0.0285 ± 0.0040 | +0.0333 ± 0.0072 |
| `v2_candidate3` (`d5f99801`) | 5 | 1.1223 ± 0.0292 (+4.19) | 1.1132 ± 0.0120 | 3.130 [3.093, 3.154] | -35.3 [-39.4, -31.4] | +0.0073 ± 0.0021 | +0.0278 ± 0.0043 | +0.0336 ± 0.0072 |

*Direct `nextgen` vs `v1_cubic`:* paired 5-seed `ρ = 1.0623 ± 0.0087` (SE `0.0039`), `ΔFSC[4–2.8 Å] = +0.0189 ± 0.0038` (SE `0.0017`); seed-101 LOMO `ρ = 1.0689 ± 0.0169` (`z = +4.08`).

### Controls

| Control | Criterion | ρ (LOMO) ± SE | z vs 1 | Status |
|---|---|---:|---:|---|
| `v1_rerun` | `\|ρ − 1\| ≤ 2·SE` | 0.9987 ± 0.0159 | -0.08 | PASS |
| `v1_noise20` | `(ρ − 1)/SE ≤ −3.0` | 0.8290 ± 0.0268 | -6.37 | PASS |
| `v1_noise05` | reported (marginal expected) | 0.9417 ± 0.0165 | -3.53 | PASS |

Real per-arm refinement amplifies noise loss relative to fixed-pose evaluation (`v1_noise05`: `0.9417` vs `0.9655`; `v1_noise20`: `0.8290` vs `0.8683`) because noise degrades both particle signal and refined poses/CTF. Note also that `v1_noise05` leaves `d0.143` unchanged on seeds `101` and `202` (`3.154 Å`), while continuous `ρ` detects the loss clearly.

### Per-Seed Pairing (`v1`, `v1_cubic`, `nextgen`)

| Seed | Physical GPU | ρ (`cub`/`v1`) | ρ (`NG`/`v1`) | ρ (`NG`/`cub`) | ΔFSC 4–2.8 (`NG` − `v1`) | ΔFSC 4–2.8 (`NG` − `cub`) |
|---:|---|---:|---:|---:|---:|---:|
| 101 | GPU 3 | 1.0336 | 1.0984 | 1.0634 | +0.0293 | +0.0212 |
| 202 | GPU 3 | 1.0313 | 1.0927 | 1.0488 | +0.0227 | +0.0140 |
| 303 | GPU 1 | 1.0200 | 1.0888 | 1.0691 | +0.0282 | +0.0213 |
| 404 | GPU 3 | 1.0305 | 1.0870 | 1.0600 | +0.0304 | +0.0224 |
| 505 | GPU 1 | 1.0276 | 1.1011 | 1.0703 | +0.0240 | +0.0156 |

### FSC-Inflation / Phase-Randomization Check (5 seeds `101–505`)

Checked `relion_postprocess` curves across all 5 seeds to rule out correlated-noise inflation:

| Band | Curve | `v1` mean (SD) | `v1_cubic` mean (SD) | `nextgen` mean (SD) | `nextgen − v1` mean (SD) |
|---|---|---:|---:|---:|---:|
| 5–3.5 Å | Corrected | +0.6915 (0.0020) | +0.6987 (0.0024) | +0.7142 (0.0019) | **+0.0227 (0.0012)** |
| 5–3.5 Å | Unmasked | +0.1979 (0.0020) | +0.2030 (0.0022) | +0.2133 (0.0014) | **+0.0154 (0.0007)** |
| 5–3.5 Å | Phase-randomized masked | -0.0007 (0.0033) | -0.0018 (0.0021) | +0.0004 (0.0017) | +0.0011 (0.0020) |
| 4–2.8 Å | Corrected | +0.2748 (0.0035) | +0.2828 (0.0041) | +0.3017 (0.0019) | **+0.0269 (0.0034)** |
| 4–2.8 Å | Unmasked | +0.0400 (0.0012) | +0.0415 (0.0009) | +0.0454 (0.0004) | **+0.0054 (0.0014)** |
| 4–2.8 Å | Phase-randomized masked | +0.0019 (0.0022) | +0.0018 (0.0014) | +0.0039 (0.0026) | +0.0021 (0.0020) |
| ≤ 2.9 Å | Corrected | +0.0119 (0.0046) | +0.0120 (0.0064) | +0.0153 (0.0021) | +0.0034 (0.0037) |
| ≤ 2.9 Å | Unmasked | +0.0014 (0.0009) | +0.0013 (0.0010) | +0.0019 (0.0008) | +0.0005 (0.0018) |
| ≤ 2.9 Å | Phase-randomized masked | +0.0027 (0.0011) | +0.0034 (0.0016) | +0.0034 (0.0007) | +0.0007 (0.0011) |

The `nextgen` gain is present in both unmasked FSC (`+0.0154` at `5–3.5 Å`, `+0.0054` at `4–2.8 Å`) and phase-randomization-corrected FSC (`+0.0227` and `+0.0269`), while the phase-randomized masked residual stays near zero (`+0.0011` to `+0.0021`, within ~1 SD of zero; `≤ 2.9 Å` tail matches `v1_cubic` at `+0.0034`). The gain is not a mask/correlated-noise artifact.

### Engine Attribution (`16ad3c97`, 5 seeds `101–505`)

All 5 attribution arms ran with identical protocol and seed→GPU mapping (`101, 202, 404` on GPU 3, `303, 505` on GPU 1; two concurrent refinements per GPU, `25` runs total, `2.66 GPU-h`; `libnextgen_mc_cuda.so` sha256 `d167c1bd89f33c693510eeefe12d958ed682a5494e52bf3cdb60247d3634ab06`). Percent columns give `(ρ_arm − 1) / (ρ_nextgen − 1)` where `nextgen` gain over `v1` is `+0.1004` (LOMO) / `+0.0936` (paired 5-seed).

| Arm | Description | ρ vs `v1` (LOMO ± SE, z) | ρ vs `v1` (p5 ± SD) | ρ vs `nextgen` (LOMO ± SE, z) | ρ vs `nextgen` (p5 ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean | % `nextgen` gain (LOMO / p5) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `v1` | v1 poly field + bilinear | 1.0000 (ref) | 1.0000 (ref) | 0.9059 ± 0.0131 (-7.18) | 0.9137 ± 0.0049 | 3.180 [3.154, 3.218] | -38.2 | 0.0% / 0.0% |
| `v1_cubic` | v1 poly field + Keys cubic | 1.0292 ± 0.0142 (+2.05) | 1.0286 ± 0.0053 | 0.9349 ± 0.0135 (-4.84) | 0.9404 ± 0.0085 | 3.167 [3.154, 3.218] | -34.3 | 29.0% / 30.6% |
| `eng_v1field_ngwarp` | v1 STAR field + nextgen tiled Fourier warp | 1.0444 ± 0.0286 (+1.55) | 1.0318 ± 0.0065 | 0.9367 ± 0.0297 (-2.14) | 0.9446 ± 0.0062 | 3.167 [3.154, 3.218] | -35.7 | 44.2% / 34.0% |
| `eng_ngfield_bilinear` | nextgen field + bilinear (`scipy` order 1) | 1.0803 ± 0.0238 (+3.37) | 1.0776 ± 0.0059 | 0.9754 ± 0.0149 (-1.65) | 0.9838 ± 0.0046 | 3.148 [3.124, 3.186] | -35.8 | 80.0% / 82.9% |
| `eng_ngfield_cubic` | nextgen field + cubic B-spline (`scipy` order 3) | 1.1027 ± 0.0274 (+3.74) | 1.1002 ± 0.0102 | 1.0008 ± 0.0140 (+0.05) | 1.0040 ± 0.0042 | 3.142 [3.124, 3.154] | -32.6 | 102.3% / 107.1% |
| `nextgen` | nextgen field + nextgen tiled Fourier warp | 1.1004 ± 0.0227 (+4.43) | 1.0936 ± 0.0060 | 1.0000 (ref) | 1.0000 (ref) | 3.142 [3.124, 3.154] | -34.6 | 100.0% / 100.0% |
| `eng_ng_defects` | nextgen v2 + defect mask/inpaint, raw `gain.mrc` | 1.1279 ± 0.0293 (+4.37) | 1.1263 ± 0.0104 | 1.0146 ± 0.0159 (+0.92) | 1.0270 ± 0.0055 | 3.124 [3.063, 3.154] | -30.9 | 127.4% / 134.9% |
| `eng_ng_defects_gain` | nextgen v2 + defect mask/inpaint + LOO refined gain | 1.1132 ± 0.0302 (+3.75) | 1.1139 ± 0.0067 | 1.0065 ± 0.0256 (+0.25) | 1.0156 ± 0.0058 | 3.142 [3.124, 3.154] | -32.6 | 112.7% / 121.7% |

Key pairwise contrasts (LOMO seed `101` conditional SE / paired 5-seed mean ± SD):

- **Motion field (~65–80% of `nextgen` gain over `v1`):**
  - Holding warp bilinear (`eng_ngfield_bilinear` vs `v1`): LOMO `1.0803 ± 0.0238` (`z = +3.37`), p5 `1.0776 ± 0.0059` (`80.0%` / `82.9%` of `nextgen`'s gain).
  - Holding warp cubic (`eng_ngfield_cubic` vs `v1_cubic`): LOMO `1.0719 ± 0.0225` (`z = +3.20`), p5 `1.0660 ± 0.0110`.
  - Holding warp at `nextgen` Fourier warp (`nextgen` vs `eng_v1field_ngwarp`): LOMO `1.0676 ± 0.0344` (`z = +1.97`), p5 `1.0581 ± 0.0063`.
- **Interpolation (~20–30% of `nextgen` gain; cubic captures all of the warp gain):**
  - `v1_cubic` vs `v1`: LOMO `1.0292 ± 0.0142` (`z = +2.05`), p5 `1.0286 ± 0.0053` (`29.0%` / `30.6%` of `nextgen`'s gain).
  - `eng_ngfield_cubic` vs `eng_ngfield_bilinear`: LOMO `1.0273 ± 0.0163` (`z = +1.67`), p5 `1.0205 ± 0.0027`.
  - `nextgen` Fourier warp vs cubic: on `v1` field (`eng_v1field_ngwarp` vs `v1_cubic`), LOMO `1.0083 ± 0.0303` (`z = +0.27`), p5 `1.0044 ± 0.0023`; on `nextgen` field (`nextgen` vs `eng_ngfield_cubic`), LOMO `0.9992 ± 0.0139` (`z = -0.05`), p5 `0.9960 ± 0.0042`.
- **Defect masking/inpainting (adds a further `+2.7%` SSNR above `nextgen`) vs LOO gain refinement (`-1.1%` vs raw gain):**
  - `eng_ng_defects` vs `nextgen`: LOMO `1.0146 ± 0.0159` (`z = +0.92`), p5 `1.0270 ± 0.0055` (`+0.0061 ± 0.0007` corr / `+0.0042 ± 0.0013` unmasked FSC in `5–3.5 Å`; `+0.0081 ± 0.0025` corr / `+0.0017 ± 0.0005` unmasked in `4–2.8 Å`; phase-randomized masked residual `+0.0002` to `+0.0004`).
  - `eng_ng_defects_gain` vs `eng_ng_defects`: LOMO `0.9918 ± 0.0129` (`z = -0.63`), p5 `0.9889 ± 0.0041` (raw `gain.mrc` wins on `5/5` seeds).
  - *Caveat:* in `eng_ngfield_bilinear`, `eng_ngfield_cubic`, `eng_ng_defects`, and `eng_ng_defects_gain`, movie `20170629_00031_frameImage` reached `max_iters = 80` (`stage2_converged: false`). `eng_ngfield_cubic` uses `scipy` order-3 cubic B-spline interpolation rather than Keys `a = -0.5` cubic convolution.

### Final v2 Candidates (`v2_candidate`, `v2_candidate2`, `v2_candidate3`)

All three arms run the batched CUDA v2 engine on `#320` (`dafdee15`) with `defect_mode=mask_inpaint`, raw `gain.mrc`, `zero_stripe_axes=True`, `radial_gate=auto`, and `max_iters=80` (seeds `101, 202, 404` on GPU 3, `303, 505` on GPU 1; LOMO jackknife seed `101`):

- `v2_candidate` (`95a166c2`, `14.44s` / `0.602 s/movie`, `23/24` converged — `00031` hit `max_iters=80`)
- `v2_candidate2` (`3ff318e7`, review fixes including defect mask in Stage 1, `27.28s` / `1.137 s/movie`, `24/24` converged)
- `v2_candidate3` (`d5f99801`, boundary-ring dead-pixel rule, `10.82s` / `0.451 s/movie`, `23/24` converged — `00031` hit `max_iters=80`)

| Contrast | ρ (LOMO ± SE, z vs 1) | ρ (paired 5-seed ± SD, SE) |
|---|---:|---:|
| `v2_candidate` vs `v1` | 1.1268 ± 0.0292 (+4.33) | 1.1121 ± 0.0129 (0.0058) |
| `v2_candidate` vs `v1_cubic` | 1.0861 ± 0.0259 (+3.33) | 1.0804 ± 0.0040 (0.0018) |
| `v2_candidate` vs `nextgen` | 1.0125 ± 0.0179 (+0.70) | 1.0150 ± 0.0065 (0.0029) |
| `v2_candidate` vs `eng_ng_defects` | 0.9971 ± 0.0074 (-0.40) | 0.9899 ± 0.0095 (0.0043) |
| `v2_candidate2` vs `v1` | 1.1264 ± 0.0327 (+3.87) | 1.1090 ± 0.0141 (0.0063) |
| `v2_candidate2` vs `nextgen` | 1.0151 ± 0.0243 (+0.62) | 1.0141 ± 0.0040 (0.0018) |
| `v2_candidate2` vs `eng_ng_defects` | 1.0001 ± 0.0089 (+0.01) | 0.9872 ± 0.0099 (0.0044) |
| `v2_candidate3` vs `v1` | 1.1223 ± 0.0292 (+4.19) | 1.1132 ± 0.0120 (0.0053) |
| `v2_candidate3` vs `v1_cubic` | 1.0831 ± 0.0288 (+2.88) | 1.0838 ± 0.0047 (0.0021) |
| `v2_candidate3` vs `nextgen` | 1.0109 ± 0.0176 (+0.62) | 1.0177 ± 0.0034 (0.0015) |
| `v2_candidate3` vs `eng_ng_defects` | 0.9997 ± 0.0091 (-0.04) | 0.9912 ± 0.0060 (0.0027) |
| `v2_candidate3` vs `v2_candidate` | 1.0012 ± 0.0054 (+0.21) | 1.0002 ± 0.0038 (0.0017) |
| `v2_candidate3` vs `v2_candidate2` | 0.9982 ± 0.0039 (-0.46) | 1.0022 ± 0.0037 (0.0017) |

All three variants keep most of `eng_ng_defects`' gain over `nextgen` (`+1.4%` to `+1.8%` vs `+2.7%` paired 5-seed), sit slightly below `eng_ng_defects` on paired 5-seed `ρ` (`-0.9%` to `-1.3%`, `5/5` seeds; LOMO `z = -0.40` to `+0.01`), and match `v1` runtime (`10.82s` vs `10.3s` for all 24 movies).

- **FSC-inflation check (5 seeds, `v2_candidate3`):** gain over `v1` persists in corrected (`5–3.5 Å: +0.0267`, `4–2.8 Å: +0.0311`) and unmasked FSC (`+0.0183`, `+0.0064`), with phase-randomized masked residual near zero (`+0.0013`, `+0.0015`, `≤2.9 Å: +0.0005`).
- **`rlnNormCorrection` & background norm:** `v2_candidate3` movie `00023` background `mean +0.00000 (sd 0.00004)`, `std 1.00000 (sd 0.00003)`; `Refine_seed101/run_data.star` `_rlnNormCorrection` mean `0.50457 (sd 0.00593, min 0.46318, max 0.53461)` (identical to `eng_ng_defects` `0.50457`, `sd 0.00592`).

### Secondary Tier (Fixed `job029` Poses — Biased Toward `v1`)

| Arm | Mode | Mean offset vs `v1` | ρ (LOMO vs `v1`) ± SE | d0.143 (Å) | B (Å²) | ΔFSC 4–2.8 Å |
|---|---|---:|---:|---:|---:|---:|
| `v1` | unreg | 0 | 1.0000 (ref) | 2.978 | -17.4 | — |
| `v1_rerun` | unreg | 0 | 1.0000 ± 0.0000 | 2.978 | -17.4 | +0.0000 ± 0.0000 |
| `v1_noise05` | unreg | 0 | 0.9655 ± 0.0082 | 2.978 | -28.6 | -0.0078 ± 0.0048 |
| `v1_noise20` | unreg | 0 | 0.8683 ± 0.0076 | 3.006 | -18.9 | -0.0218 ± 0.0068 |
| `v1_cubic` | unreg | 0.0007 px | 1.0178 ± 0.0030 | 2.950 | -23.8 | +0.0062 ± 0.0008 |
| `nextgen` | unreg | 0.4851 px | 0.9186 ± 0.0188 | 3.034 | -27.2 | -0.0210 ± 0.0070 |
| `v1_cubic` | origreg | 0.0007 px | 1.0178 ± 0.0030 | 2.950 | -23.8 | +0.0062 ± 0.0008 |
| `nextgen` | origreg | 0.4851 px | 1.0399 ± 0.0116 | 2.950 | -26.5 | +0.0136 ± 0.0047 |

Fixed `job029` poses reverse `nextgen`'s sign when unregistered (`ρ = 0.9186`) due to the `0.4851 px` (`0.4293 Å`) local coordinate offset, and even after 6-parameter quadratic origin registration capture less than half of the gain (`1.0399` vs `1.1004`) seen when each arm receives its own refinement.

### DW Scale & Particle Normalization Check

`nextgen` outputs DW micrographs on the unweighted-sum scale (movie `00023` mean `25.512`, std `5.113` vs `v1` mean `5.208`, std `0.856`, ~`4.9×`). After `relion_preprocess --norm --bg_radius 71`, extracted particle noise statistics match across all 6 arms:

- Movie `00023` background (`r ≥ 71 px`): `mean = +0.00000 (sd 0.00004)` and `std = 1.00000 (sd 0.00003)` identically across all 6 arms.
- `_rlnNormCorrection` across all `4,452` particles (`Refine_seed101/run_data.star`): `v1` / `v1_rerun` `0.51329 (sd 0.01122)`, `v1_cubic` `0.51000 (sd 0.00818)`, `nextgen` `0.50435 (sd 0.00706)`, `v1_noise05` `0.51299 (sd 0.01092)`, `v1_noise20` `0.51207 (sd 0.01031)`.

### CTFFIND4 Summary (Secondary, `_noDW.mrc`)

| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |
|---|---:|---:|---:|
| `v1` | 3.478 | 3.414 | 0.2018 |
| `v1_rerun` | 3.478 | 3.414 | 0.2018 |
| `v1_noise05` | 3.462 | 3.414 | 0.1972 |
| `v1_noise20` | 3.501 | 3.430 | 0.1814 |
| `v1_cubic` | 3.466 | 3.414 | 0.2002 |
| `nextgen` | 3.458 | 3.381 | 0.2026 |

`v1_noise05` achieves a better CTFFIND4 `MaxRes` mean than `v1` (`3.462` vs `3.478 Å`) while losing particle SSNR (`ρ = 0.9417`), confirming why CTFFIND4 is secondary only.

### Measured Compute Cost (`4GPUs`, NVIDIA A100 80GB PCIe)

- Arm production: `v1` `10.3s`, `v1_rerun` `9.9s`, `v1_cubic` `10.4s`, `nextgen` (`f0_pure`) `513.6s` wall (`2.4–3.7s` compute/movie + I/O and two Stage 3 reconstructions), `v1_noise05` `19.9s`, `v1_noise20` `20.0s`.
- CTFFIND4: `~37s` per arm (`12` CPU threads).
- Extraction (`relion_preprocess`): `~20.6s` per arm.
- 3D auto-refinement (`24` runs total): `7,450.0 s` (`2.07 GPU-h` total; mean `308.3s` `[267.0, 342.4]` on GPU 3, `313.9s` `[290.4, 335.4]` on GPU 1). Dual-GPU wall time for the remaining 20 runs was `~60 min`.
- Primary LOMO jackknife (24 folds + `all24`, 22 CPU workers): `211–266s` per arm.
- Secondary fixed-pose LOMO (8 jobs, 22 CPU workers): `232–286s` per job.

## Arm Contract

An arm is a directory containing 48 float32 2D MRC micrographs plus `provenance.json`:

- `20170629_<id>_frameImage.mrc` (24 dose-weighted micrographs, tutorial IDs `00021`–`00049`)
- `20170629_<id>_frameImage_noDW.mrc` (24 unweighted micrographs, same IDs)
- `provenance.json` (`schema_version: 1`):
  - `arm`, `engine`, `commit`, `binary_path`, `binary_sha256`, `command`, `exit_codes`, `wall_s`, `gpu_uuid`, `host`, `created_utc`
  - `movies`: per-stem map with `dw_file`, `dw_payload_sha256`, `nodw_file`, `nodw_payload_sha256`, `shape`, `angpix`

Payload hashes skip the `1024 + nsymbt` MRC header bytes so header timestamps do not affect identity checks (`mrc_payload_sha256` in `tools/mceval/refine/common.py`).

To add a new arm, place the 48 MRC files and `provenance.json` in `/mnt/clathrin/alex-research-20261219/evalRefine/arms/<name>/` and validate:

```bash
python3 -c 'from pathlib import Path; from tools.mceval.refine.common import validate_arm_dir; print(validate_arm_dir(Path("/mnt/clathrin/alex-research-20261219/evalRefine/arms/<name>"), verify_hashes=True)["arm"])'
```

Then run `setup`, `ctffind`, `extract`, `refine` (for shared `--random_seed` values, keeping a given seed on the same physical GPU across arms), `lomo`, and `analyze` via `python3 -m tools.mceval.refine.run_eval`.

## Arms Evaluated

| Arm | Source commit | Notes |
|---|---|---|
| `v1` | `031ccc93` (`v0.1.0-rc2`) | CUDA Release (`sm_80`), binary sha256 `138271e6588a02c3...`, tutorial MotionCorr flags (`--use_own --dose_weighting --save_noDW --dose_per_frame 1.277 --patch_x 5 --patch_y 5 --bfactor 150 --gainref gain.mrc`) |
| `v1_rerun` | `031ccc93` | Identical second run (null control; 24/24 DW and 24/24 noDW payload hashes identical to `v1`) |
| `v1_cubic` | `41dc2e56` | CUDA Release (`sm_80`), binary sha256 `fb3bf0dbda7543ad...`, same flags plus `--local_interp cubic` |
| `nextgen` | `34160a73` | `research/nextgen_mc` prototype (`libnextgen_mc_cuda.so` sha256 `4c1b2d2079aa8c26...`, `bspline=5`, `relaxation`, `frame0` gauge, Grant–Grigorieff `f0_pure` DW + unweighted sum) |
| `v1_noise05` | `031ccc93` | `v1` DW and noDW micrographs + independent Gaussian noise with variance `0.05 × var(mic)` (deterministic per-file SHA-256 seed; empirical ratio `0.0500`) |
| `v1_noise20` | `031ccc93` | `v1` DW and noDW micrographs + independent Gaussian noise with variance `0.20 × var(mic)` (positive control; empirical ratio `0.2000`) |

## Protocol

- **CTFFIND:** CTFFIND 4.1.14 (stock `relion-container-bin-r2`).
- **RELION (`preprocess`, `refine_mpi`, `reconstruct`, `postprocess`):** RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`).
- **GPU pinning:** `apptainer exec --cleanenv` strips `CUDA_VISIBLE_DEVICES` and `APPTAINERENV_CUDA_VISIBLE_DEVICES`; `run_eval.py` and `relion_env.sh` pass `--env CUDA_VISIBLE_DEVICES=<n>` and `--env CUDA_DEVICE_ORDER=PCI_BUS_ID` explicitly, set `APPTAINER_TMPDIR` under `/mnt/clathrin`, and always pass `--gpu 0` to `relion_refine_mpi`. Physical GPU UUIDs are recorded in each run's `refine_meta.json` and `results.json`.
- **Primary steps:**
  1. `setup`: isolated `proj/<arm>/` with symlinks to the arm's micrographs and shared tutorial assets; strips `job029/run_data.star` to coordinates only (`_rlnCoordinateX`, `_rlnCoordinateY`, `_rlnAutopickFigureOfMerit`, `_rlnMicrographName`, `_rlnOpticsGroup`), dropping all `v1` angles, origins, CTFs, and `CtfRefine` optics aberrations (`BeamTilt`, `Odd/EvenZernike`, `MagMat`).
  2. `ctffind`: `job003` settings on `_noDW.mrc`, rewriting paths to DW `.mrc` for extraction.
  3. `extract`: `relion_preprocess` (`job018` settings: `--extract_size 360 --scale 256 --norm --bg_radius 71 --white_dust -1 --black_dust -1 --invert_contrast`, `4,452` particles at `1.244531 Å/px`). Local coordinate offsets between engines (e.g. `0.485 px` for `nextgen`) are small relative to the `360 px` box and `--offset_range 5` search.
  4. `refine`: `mpirun -n 3 relion_refine_mpi --auto_refine --split_random_halves` inside the container (`job019` protocol: `--ref Class3D/job016/run_it025_class002_box256.mrc --firstiter_cc --ini_high 50 --pad 2 --ctf --particle_diameter 200 --flatten_solvent --zero_mask --oversampling 1 --healpix_order 2 --auto_local_healpix_order 4 --offset_range 5 --offset_step 2 --sym D2 --low_resol_join_halves 40 --norm --scale --gpu 0 --random_seed <S>`), followed by `relion_postprocess` (`--mask MaskCreate/job020/mask.mrc --angpix 1.244531 --mtf mtf_k2_200kV.star --mtf_angpix 0.885 --auto_bfac --autob_lowres 10`).
  5. `lomo`: 24-fold leave-one-movie-out jackknife using each arm's own final `run_data.star` (`relion_reconstruct --ctf --sym D2 --pad 2`).
- **Endpoints:** `ρ = median` over `8–3 Å` shells where reference corrected FSC `≥ 0.143` of `SSNR_arm / SSNR_v1` (`SSNR = 2·FSC/(1−FSC)`), masked `d0.143`, auto-B, `ΔFSC` in `8–5`, `5–3.5`, and `4–2.8 Å`.
- **Unit tests:** `python3 -m unittest tools.mceval.refine.test_refine_metrics -v` (12 tests covering parsing, `compute_rho`, `fsc_at_res`, `jackknife_stats`, `paired_seed_stats`, `evaluate_controls`, `mrc_payload_sha256`, `strip_v1_priors_and_aberrations`, `rewrite_ctf_micrograph_suffix`, `validate_arm_dir`, and fail-closed seed census in `analyze_results`).

## Limitations

- Single dataset (24 K2 movies, 4,452 beta-galactosidase particles); results may differ on other detectors, defocus ranges, or ice thicknesses.
- LOMO jackknife is computed on one seed (`101`); multi-seed uncertainty is captured separately via the paired-by-seed spread across `5` seeds (`3` for controls).
- The LOMO folds drop one movie's particles and reconstruct with poses refined on all 24 movies, so the jackknife SE (and its `z`) is conditional on those poses. It does not include the uncertainty of the refinement itself; a movie that influenced other particles' alignment stays influential after exclusion. Read `z` as the strength of evidence given the poses; the 5/5 paired-seed agreement covers refinement-to-refinement variation.
- Attribution arms (`eng_ngfield_bilinear`, `eng_ngfield_cubic`, `eng_v1field_ngwarp`, `eng_ng_defects`, `eng_ng_defects_gain`) now decompose `nextgen`'s gain into motion field vs interpolation vs defect/gain handling; the residual difference between `scipy` order-3 cubic B-spline (`eng_ngfield_cubic`) and `nextgen`'s tiled Fourier warp is within `0.4%` SSNR.
