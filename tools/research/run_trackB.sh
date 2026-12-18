#!/bin/bash
# Commands used for docs/research/kill_tests_20261218 on 4GPUs (GPU1 = GPU-cd5b9f86..., CPUs
# 24-47). Kept as a record and for re-running; each step is idempotent only where noted.
# Paths: S = scratch, T = tutorial movies, P = Python with numpy/scipy/tifffile.
set -euo pipefail
S=${S:-/mnt/clathrin/alex-research-20261218/trackB}
T=${T:-/home/alex/MotionCorr-standalone/relion30_tutorial/Movies}
P=${P:-/home/alex/miniforge3/envs/cil/bin/python3}
G=$T/gain.mrc
R=$S/wt/tools/research            # this directory, copied to scratch
MC=$S/build-rc2/motioncorr        # v0.1.0-rc2 (031ccc93), Release, CUDA sm_80
CPUS=24-47

# 0. build (under the shared build lock)
# flock /tmp/motioncorr-build.lock taskset -c $CPUS bash -c "cmake -S src-rc2 -B build-rc2 \
#   -DCMAKE_BUILD_TYPE=Release -DCUDA=ON -DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc \
#   -DCMAKE_CUDA_ARCHITECTURES=80 -DPython3_EXECUTABLE=$HOME/.mc-venv/bin/python3 && \
#   cmake --build build-rc2 -j 24 --target motioncorr"

# 1. thinning: 3-way (A, B, C) and 2-way (A, B) splits of the raw counts
ls $T/*.tiff | xargs -P 12 -I{} taskset -c $CPUS $P $R/thin_movie.py split {} --outdir $S/thin3 --parts 3 --seed 20261218
ls $T/*.tiff | xargs -P 12 -I{} taskset -c $CPUS $P $R/thin_movie.py split {} --outdir $S/thin2 --parts 2 --seed 20261219

# 2. rc2 runs, one process for all 24 movies each (tutorial parameters + --save_noDW)
run_mc() {  # <name> <movies dir>
  mkdir -p $S/runs/$1 && cd $S/runs/$1 && ln -sfn $2 Movies
  cp $T/../movies.star movies.star
  CUDA_VISIBLE_DEVICES=1 flock /tmp/motioncorr-gpu1-correctness.lock taskset -c $CPUS $MC \
    --i movies.star --o MotionCorr --use_own --gpu 0 --j 8 --dose_weighting --dose_per_frame 1.277 \
    --patch_x 5 --patch_y 5 --bfactor 150 --gainref $G --save_noDW > run.log 2>&1
}
run_mc full $T; run_mc thin3A $S/thin3/A; run_mc thin2A $S/thin2/A; run_mc thin2B $S/thin2/B

# 3. render aligned frame-group sums (job list in $S/render/jobs*.txt)
#    B, C of the 3-way split with theta_A, groups of 4 frames, three interpolators;
#    full movie with the full-dose field, groups 1-5,...,21-24.
for m in $(ls $T/*.tiff | xargs -n1 basename | sed s/.tiff//); do
  A=$S/runs/thin3A/MotionCorr/Movies/$m.star
  for part in B C; do for meth in bilinear fourier_tiled spline3; do
    echo "--movie $S/thin3/$part/$m.tiff --star $A --gain $G --groups every4 --method $meth --out $S/render/${part}_$meth/$m.npz"
  done; done
  echo "--movie $T/$m.tiff --star $S/runs/full/MotionCorr/Movies/$m.star --gain $G --groups 1-5,6-10,11-15,16-20,21-24 --method bilinear --out $S/render/full_groups5/$m.npz"
done > $S/render/jobs_all.txt
xargs -P 14 -L1 bash -c "taskset -c $CPUS $P $R/render_aligned.py \$0 \$@" < $S/render/jobs_all.txt

# 4. analyses
$P $R/thin_movie.py audit $T/*.tiff --gain $G --json $S/results/audit_all.json   # per movie in practice
$P $R/score_thinned_frc.py transfer --b-dir $S/render/B_bilinear --c-dir $S/render/C_bilinear --json $S/results/transfer.json
$P $R/killtest_lowrank_svd.py --full $S/runs/full/MotionCorr/Movies --half-a $S/runs/thin2A/MotionCorr/Movies \
  --half-b $S/runs/thin2B/MotionCorr/Movies --json $S/results/killtest4_lowrank.json
RELION_CONTAINER_RUN_ARGS="--cleanenv --bind /home/alex/relion-container-tests:/home/alex/relion-container-tests --bind $S:$S --env HOME=/home/alex/relion-container-tests/cache/home --env TMPDIR=/home/alex/relion-container-tests/tmp/alex/manual" \
  $P $R/killtest_defocus_drift.py --groups-dir $S/render/full_groups5 --workdir $S/ctf --jobs 8 --json $S/results/killtest6_defocus.json
$P $R/killtest_warp_ssnr.py --render-dir $S/render --stars $S/runs/thin3A/MotionCorr/Movies --json $S/results/killtest9_warp.json
$P $R/crb_audit.py velocity --stars $S/runs/full/MotionCorr/Movies/*.star --json $S/results/velocity_blur_gain.json

# 5. CRB fixtures: known-motion replicates (noise seed offsets) and the 40-frame census
#    (generate_known_motion_fixture.py --noise-seed-offset i --label <case>_r<i>;
#     generate_realistic_motion.py --condition {dose05,dose1,dose4} --seed {0,1,2});
#    rc2 runs with the fixtures' recommended options (run_km.sh, run_census_mc.sh in $S), then
#    crb_audit.py km|census on the resulting STARs.
