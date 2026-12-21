# Merge validation: #325–#328 into `v2` (2026-12-21)

Merged code head `6c6b743c` (merge order #326, #325, #328, #327 at `8cb7b663`). Host `4GPUs`,
GPU 1 (`GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d`), `taskset -c 40-47`, `OPENBLAS_NUM_THREADS=1`,
Python `/home/alex/miniforge3/envs/cil` (numpy 1.26.4, scipy 1.13.1). Not a timing run.

| Check | Command | Result |
|---|---|---|
| CUDA build | `research/nextgen_mc/cuda/build.sh` | rc 0; `libnextgen_mc_cuda.so` sha256 `65409313b0d894bbf0b9efb74e5fad24a108a7dbfb6520f0c740b7ef9fdf8c8e` |
| Engine tests | `python -m unittest -v research.nextgen_mc.tests.{test_nextgen_mc,test_v2_engine,test_capture_failures,test_low_snr_capture}` | rc 0; 49 run, 0 skipped, 0 failed |
| Benchmark tests | `python -m unittest -v tools.mceval.truth.test_harness tools.mceval.refine.{test_dataset2_download,test_protocol,test_dataset2_prepare,test_refine_metrics,test_dataset2_storage,test_dataset2_fair_metrics}` | rc 0; 40 run, 0 skipped, 0 failed |
| Tutorial batch | `python -m research.nextgen_mc.cli --i movies.star --gainref Movies/gain.mrc --angpix .885 --voltage 200 --dose_per_frame 1.277 --dose_weighting --save_noDW` (24 movies) | rc 0; 0 failed, 0/24 Stage 0 pooling triggers (max pairwise residual 1.23 px, trigger 8 px) |

Micrograph payload relRMSE, 24 DW + 24 noDW images:

| Merged head vs | median | max | > 3e-5 |
|---|---:|---:|---:|
| `v2_candidate3` (refinement arm, `d5f99801`) | 8.92e-8 | 1.155e-7 | 0/48 |
| #327 head `8cb7b663`, same host and GPU | 1.84e-8 | 2.02e-8 | 0/48 |

The shift against `v2_candidate3` matches #327's own report (max 1.127e-7 vs the v2 base). Against
#327 the merged head is at the ~2e-8 run-to-run floor, so neither the merge nor #325/#326/#328
changes tutorial pixels. Outputs: `/mnt/clathrin/alex-research-20261219/integrate_v2/`.
