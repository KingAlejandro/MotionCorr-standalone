# RELION 5 Real-Refinement Benchmark Scoreboard

Reference arm: `v1`. LOMO jackknife seed: `101` (24 folds, own refined poses). RELION build: RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`). Scratch: `/mnt/clathrin/alex-research-20261219/eff2x_num/evalRefine_fast`.

## Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)

| Arm | Seeds | ρ (LOMO vs v1) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `v1` | 3 | 1.0000 (ref) | 1.0000 (ref) | 3.176 [3.154, 3.218] | -38.3 [-43.4, -35.0] | — | — | — |
| `v2_candidate3` | 3 | 1.1223 ± 0.0292 (+4.19) | 1.1206 ± 0.0078 | 3.144 [3.124, 3.154] | -34.7 [-39.4, -31.4] | +0.0073 ± 0.0021 | +0.0278 ± 0.0043 | +0.0336 ± 0.0072 |
| `v2_fast2x` | 3 | 1.1285 ± 0.0285 (+4.50) | 1.1102 ± 0.0209 | 3.144 [3.124, 3.154] | -34.5 [-35.8, -32.7] | +0.0060 ± 0.0021 | +0.0289 ± 0.0040 | +0.0359 ± 0.0064 |

## Controls

All required controls pass: **False**

| Control | Criterion | ρ ± SE | z vs 1 | Status |
|---|---|---:|---:|---|
| `v1_rerun` | — | — | — | FAIL (missing) |
| `v1_noise20` | — | — | — | FAIL (missing) |

## Secondary Tier (Fixed `job029` Poses — biased toward v1)

| Arm | Mode | ρ (LOMO vs v1) ± SE | d0.143 (Å) | B (Å²) | ΔFSC 4–2.8 Å |
|---|---|---:|---:|---:|---:|
| `v1` | unreg | 1.0000 (ref) | 2.978 | -17.4 | — |
| `v1` | origreg | 1.0000 (ref) | 2.978 | -17.4 | — |

## CTFFIND4 Summary (Secondary, `_noDW.mrc`)

| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |
|---|---:|---:|---:|
| `v1` | 3.478 | 3.414 | 0.2018 |
| `v2_candidate3` | 3.430 | 3.334 | 0.2045 |
| `v2_fast2x` | 3.426 | 3.358 | 0.2043 |
