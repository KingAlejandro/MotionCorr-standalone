#!/bin/bash
# CTFFIND 4.1 (i61_stageA.sh settings) and matched re-extraction (i61_extract.sh) per arm.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B/exp
BIN=/home/alex/relion-container-tests/bin/relion-container-bin-r2
mkdir -p $W/logs
source "$(dirname "$0")/relion_env.sh"
for arm in "$@"; do
  P=$W/proj/$arm; cd "$P" || exit 1
  {
    printf '\n# version 30001\n\ndata_optics\n\nloop_ \n'
    printf '_rlnOpticsGroupName #1 \n_rlnOpticsGroup #2 \n_rlnMtfFileName #3 \n'
    printf '_rlnMicrographOriginalPixelSize #4 \n_rlnVoltage #5 \n_rlnSphericalAberration #6 \n'
    printf '_rlnAmplitudeContrast #7 \n_rlnMicrographPixelSize #8 \n'
    printf 'opticsGroup1            1 mtf_k2_200kV.star     0.885000   200.000000     1.400000     0.100000     0.885000 \n \n'
    printf '\n# version 30001\n\ndata_micrographs\n\nloop_ \n_rlnMicrographName #1 \n_rlnOpticsGroup #2 \n'
    for m in MotionCorr/job002/Movies/*.mrc; do printf '%s            1 \n' "$m"; done
  } > mics.star
  rm -rf CtfFind61 Extract61; mkdir -p Extract61
  taskset -c 24-47 /usr/bin/time -v $BIN/relion_run_ctffind \
      --i mics.star --o CtfFind61/ \
      --Box 512 --ResMin 30 --ResMax 5 --dFMin 5000 --dFMax 50000 \
      --FStep 500 --dAst 100 --ctffind_exe $BIN/ctffind --ctfWin -1 \
      --is_ctffind4 --fast_search --j 8 \
      > $W/logs/ctffind_$arm.log 2> $W/logs/ctffind_$arm.time
  c_rc=$?
  taskset -c 24-47 /usr/bin/time -v $BIN/relion_preprocess \
    --i CtfFind/job003/micrographs_ctf.star \
    --reextract_data_star Refine3D/job019/run_data.star \
    --recenter --recenter_x 0 --recenter_y 0 --recenter_z 0 \
    --part_star Extract61/particles.star --pick_star Extract61/extractpick.star \
    --part_dir Extract61/ --extract --extract_size 360 --minimum_pick_fom -3 \
    --scale 256 --norm --bg_radius 71 --white_dust -1 --black_dust -1 --invert_contrast \
    > $W/logs/extract_$arm.log 2> $W/logs/extract_$arm.time
  e_rc=$?
  echo "$arm ctffind_rc=$c_rc n_ctf=$(grep -c frameImage CtfFind61/micrographs_ctf.star 2>/dev/null) extract_rc=$e_rc parts=$(grep -c 'mrcs' Extract61/particles.star 2>/dev/null)"
done
