#!/bin/bash
# Synthetic controls: 2 conditions x 2 seeds, GG vs --empirical_dw, global alignment only.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
S=$W/src/docs/research/empirical_dw_cubic_20261218/scripts
PY=/home/alex/.mc-venv/bin/python3
D=$W/exp/synth; mkdir -p $D/Movies; cd $D
for cond in gg blur; do for seed in 1 2; do
  m=Movies/${cond}_s${seed}.mrcs
  [ -f $m ] || taskset -c 24-47 $PY $S/synth_movies.py $cond $((seed * 100 + ${#cond})) $m truth_${cond}_s${seed}.mrc
done; done
printf '\n# version 30001\n\ndata_optics\n\nloop_\n_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\nopticsGroup1 1 0.885 300 2.7 0.1\n\n# version 30001\n\ndata_movies\n\nloop_\n_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n' > movies.star
for m in Movies/*.mrcs; do echo "$m 1" >> movies.star; done
export CUDA_VISIBLE_DEVICES=1 CUDA_DEVICE_ORDER=PCI_BUS_ID
for arm in gg emp; do
  f=""; [ $arm = emp ] && f="--empirical_dw"
  rm -rf out_$arm
  flock /tmp/motioncorr-gpu1-correctness.lock taskset -c 24-47 $W/build/motioncorr --i movies.star --o out_$arm \
    --use_own --gpu 0 --j 8 --dose_weighting --dose_per_frame 1.277 --patch_x 1 --patch_y 1 --bfactor 150 $f > run_$arm.log 2>&1
  echo "synth arm=$arm rc=$?"
done
for cond in gg blur; do for seed in 1 2; do
  b=${cond}_s${seed}
  $PY $S/synth_eval.py truth_$b.mrc out_gg/Movies/$b.mrc out_emp/Movies/$b.mrc > eval_$b.json
done; done
echo SYNTH_DONE
