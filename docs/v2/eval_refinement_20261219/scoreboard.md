# RELION 5 Real-Refinement Benchmark Scoreboard

Reference arm: `v1`. LOMO jackknife seed: `101` (24 folds, own refined poses). RELION build: RELION 5.x accelerated build (SIF sha256 `96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7`). Scratch: `/mnt/clathrin/alex-research-20261219/evalRefine`.

## Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)

| Arm | Seeds | ρ (LOMO vs v1) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `v1` | 5 | 1.0000 (ref) | 1.0000 (ref) | 3.180 [3.154, 3.218] | -38.2 [-43.4, -35.0] | — | — | — |
| `v1_rerun` | 3 | 0.9987 ± 0.0159 (-0.08) | 1.0000 ± 0.0002 | 3.176 [3.154, 3.218] | -38.1 [-43.4, -34.7] | -0.0002 ± 0.0018 | -0.0001 ± 0.0045 | +0.0013 ± 0.0048 |
| `v1_noise05` | 3 | 0.9417 ± 0.0165 (-3.53) | 0.9464 ± 0.0076 | 3.187 [3.154, 3.251] | -38.9 [-43.9, -35.0] | -0.0040 ± 0.0024 | -0.0125 ± 0.0073 | -0.0133 ± 0.0114 |
| `v1_noise20` | 3 | 0.8290 ± 0.0268 (-6.37) | 0.8170 ± 0.0112 | 3.251 [3.251, 3.251] | -41.9 [-44.9, -38.5] | -0.0162 ± 0.0030 | -0.0392 ± 0.0098 | -0.0333 ± 0.0093 |
| `v1_cubic` | 5 | 1.0292 ± 0.0142 (+2.05) | 1.0286 ± 0.0053 | 3.167 [3.154, 3.218] | -34.3 [-38.8, -30.7] | +0.0016 ± 0.0012 | +0.0074 ± 0.0024 | +0.0076 ± 0.0069 |
| `nextgen` | 5 | 1.1004 ± 0.0227 (+4.43) | 1.0936 ± 0.0060 | 3.142 [3.124, 3.154] | -34.6 [-37.6, -32.3] | +0.0064 ± 0.0019 | +0.0231 ± 0.0055 | +0.0316 ± 0.0131 |

## Controls

All required controls pass: **True**

| Control | Criterion | ρ ± SE | z vs 1 | Status |
|---|---|---:|---:|---|
| `v1_rerun` | |rho - 1| <= 2 * SE | 0.9987 ± 0.0159 | -0.08 | PASS |
| `v1_noise20` | (rho - 1) / SE <= -3.0 | 0.8290 ± 0.0268 | -6.37 | PASS |
| `v1_noise05` | reported (marginal detection expected) | 0.9417 ± 0.0165 | -3.53 | PASS |

## Secondary Tier (Fixed `job029` Poses — biased toward v1)

| Arm | Mode | ρ (LOMO vs v1) ± SE | d0.143 (Å) | B (Å²) | ΔFSC 4–2.8 Å |
|---|---|---:|---:|---:|---:|
| `v1` | unreg | 1.0000 (ref) | 2.978 | -17.4 | — |
| `v1_rerun` | unreg | 1.0000 ± 0.0000 | 2.978 | -17.4 | +0.0000 ± 0.0000 |
| `v1_noise05` | unreg | 0.9655 ± 0.0082 | 2.978 | -28.6 | -0.0078 ± 0.0048 |
| `v1_noise20` | unreg | 0.8683 ± 0.0076 | 3.006 | -18.9 | -0.0218 ± 0.0068 |
| `v1_cubic` | unreg | 1.0178 ± 0.0030 | 2.950 | -23.8 | +0.0062 ± 0.0008 |
| `nextgen` | unreg | 0.9186 ± 0.0188 | 3.034 | -27.2 | -0.0210 ± 0.0070 |
| `v1` | origreg | 1.0000 (ref) | 2.978 | -17.4 | — |
| `v1_cubic` | origreg | 1.0178 ± 0.0030 | 2.950 | -23.8 | +0.0062 ± 0.0008 |
| `nextgen` | origreg | 1.0399 ± 0.0116 | 2.950 | -26.5 | +0.0136 ± 0.0047 |

## CTFFIND4 Summary (Secondary, `_noDW.mrc`)

| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |
|---|---:|---:|---:|
| `v1` | 3.478 | 3.414 | 0.2018 |
| `v1_rerun` | 3.478 | 3.414 | 0.2018 |
| `v1_noise05` | 3.462 | 3.414 | 0.1972 |
| `v1_noise20` | 3.501 | 3.430 | 0.1814 |
| `v1_cubic` | 3.466 | 3.414 | 0.2002 |
| `nextgen` | 3.458 | 3.381 | 0.2026 |
