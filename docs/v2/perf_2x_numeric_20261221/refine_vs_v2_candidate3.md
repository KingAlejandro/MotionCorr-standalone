# RELION 5 Real-Refinement Benchmark Scoreboard

Reference arm: `v2_candidate3`. LOMO jackknife seed: `101` (24 folds, own refined poses). RELION build: RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`). Scratch: `/mnt/clathrin/alex-research-20261219/eff2x_num/evalRefine_fast`.

## Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)

| Arm | Seeds | ρ (LOMO vs v1) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `v2_candidate3` | 3 | 1.0000 (ref) | 1.0000 (ref) | 3.144 [3.124, 3.154] | -34.7 [-39.4, -31.4] | — | — | — |
| `v2_fast2x` | 3 | 0.9990 ± 0.0088 (-0.11) | 0.9964 ± 0.0040 | 3.144 [3.124, 3.154] | -34.5 [-35.8, -32.7] | -0.0013 ± 0.0011 | +0.0011 ± 0.0025 | +0.0023 ± 0.0039 |

## Controls

All required controls pass: **False**

| Control | Criterion | ρ ± SE | z vs 1 | Status |
|---|---|---:|---:|---|
| `v1_rerun` | — | — | — | FAIL (missing) |
| `v1_noise20` | — | — | — | FAIL (missing) |

## CTFFIND4 Summary (Secondary, `_noDW.mrc`)

| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |
|---|---:|---:|---:|
| `v2_candidate3` | 3.430 | 3.334 | 0.2045 |
| `v2_fast2x` | 3.426 | 3.358 | 0.2043 |
