# RELION 5 Real-Refinement Benchmark Scoreboard

Reference arm: `v1`. LOMO jackknife seed: `101` (64 folds, own refined poses). RELION build: RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`). Scratch: `/mnt/clathrin/alex-research-20261219/dataset2`.

## Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)

| Arm | Seeds | ρ (LOMO vs v1) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `v1` | 3 | 1.0000 (ref) | 1.0000 (ref) | 2.412 [2.389, 2.434] | -48.6 [-48.8, -48.4] | — | — | — |
| `v1_rerun` | 3 | 0.9991 ± 0.0025 (-0.36) | 1.0000 ± 0.0006 | 2.412 [2.389, 2.434] | -48.6 [-48.8, -48.4] | -0.0000 ± 0.0001 | -0.0000 ± 0.0002 | -0.0004 ± 0.0007 |
| `v2_capture_fix` | 3 | 1.8158 ± 0.1646 (+4.96) | 1.7193 ± 0.0254 | 2.185 [2.166, 2.204] | -43.4 [-43.5, -43.1] | +0.0105 ± 0.0029 | +0.0265 ± 0.0052 | +0.1007 ± 0.0172 |
| `v1_noise05` | 3 | 0.9430 ± 0.0239 (-2.38) | 0.9591 ± 0.0124 | 2.420 [2.389, 2.482] | -49.0 [-50.2, -47.7] | -0.0020 ± 0.0011 | -0.0040 ± 0.0018 | -0.0126 ± 0.0044 |
| `v1_noise20` | 3 | 0.8200 ± 0.0365 (-4.93) | 0.8203 ± 0.0146 | 2.460 [2.389, 2.556] | -49.2 [-49.9, -47.9] | -0.0092 ± 0.0022 | -0.0143 ± 0.0025 | -0.0348 ± 0.0066 |
| `v1_grouped` | 3 | 1.0301 ± 0.1309 (+0.23) | 1.0295 ± 0.0187 | 2.443 [2.411, 2.482] | -54.3 [-56.5, -52.5] | +0.0028 ± 0.0035 | +0.0036 ± 0.0071 | -0.0040 ± 0.0221 |

## Controls

All required controls pass: **True**

| Control | Criterion | ρ ± SE | z vs 1 | Status |
|---|---|---:|---:|---|
| `v1_rerun` | \|rho - 1\| <= 2 * SE | 0.9991 ± 0.0025 | -0.36 | PASS |
| `v1_noise20` | (rho - 1) / SE <= -3.0 | 0.8200 ± 0.0365 | -4.93 | PASS |
| `v1_noise05` | reported (marginal detection expected) | 0.9430 ± 0.0239 | -2.38 | PASS |

## CTFFIND4 Summary (Secondary, `_noDW.mrc`)

| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |
|---|---:|---:|---:|
| `v1` | 3.519 | 3.408 | 0.1414 |
| `v1_rerun` | 3.519 | 3.408 | 0.1414 |
| `v2_capture_fix` | 3.311 | 3.298 | 0.1646 |
| `v1_noise05` | 3.520 | 3.400 | 0.1351 |
| `v1_noise20` | 3.567 | 3.449 | 0.1200 |
| `v1_grouped` | 3.718 | 3.368 | 0.1407 |
