#!/bin/bash
# End-to-end CPU (no --gpu) runs of two tutorial movies with the final binary,
# defaults and --local_interp cubic --empirical_dw, for comparison with the GPU arms.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
T=/home/alex/MotionCorr-standalone/relion30_tutorial
B=$W/build-final/motioncorr
for arm in baseline cubic_emp; do
  R=$W/exp/runs/cpu_$arm; rm -rf $R; mkdir -p $R; cd $R
  ln -sfn $T/Movies Movies
  sed -n '1,/_rlnOpticsGroup #2/p' $T/movies.star > movies.star
  grep -E "00022|00035" $T/movies.star | grep tiff >> movies.star
  f=""; [ $arm = cubic_emp ] && f="--local_interp cubic --empirical_dw"
  OMP_NUM_THREADS=24 taskset -c 24-47 $B --i movies.star --o MotionCorr --use_own --j 24 --dose_weighting \
    --dose_per_frame 1.277 --patch_x 5 --patch_y 5 --bfactor 150 --gainref $T/Movies/gain.mrc $f > run.log 2>&1
  echo "cpu_$arm rc=$? n=$(ls MotionCorr/Movies/*_frameImage.mrc | wc -l)"
done
