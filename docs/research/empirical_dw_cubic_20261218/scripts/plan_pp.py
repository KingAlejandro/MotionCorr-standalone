#!/usr/bin/env python3
"""Post-processing jobs (i61_stageB_pp.py settings), one output directory per job."""
import os, glob, sys
W = "/mnt/clathrin/alex-research-20261218/wave2B/exp"
BIN = "/home/alex/relion-container-tests/bin/relion-container-bin-r2"
jobs = []
for arm in sys.argv[1:]:
    for h1 in sorted(glob.glob(f"{W}/rec/{arm}/*_half1_class001_unfil.mrc")):
        name = os.path.basename(h1).replace("_half1_class001_unfil.mrc", "")
        h2 = h1.replace("half1", "half2")
        assert os.path.exists(h2), h2
        od = f"{W}/pp/{arm}/{name}"
        os.makedirs(od, exist_ok=True)
        jobs.append(f"cd {W}/proj/{arm} && {BIN}/relion_postprocess --i {h1} --o {od}/postprocess "
                    f"--mask MaskCreate/job020/mask.mrc --angpix 1.244531 "
                    f"--mtf mtf_k2_200kV.star --mtf_angpix 0.885 --auto_bfac --autob_lowres 10 "
                    f"> {W}/logs/pp_{arm}_{name}.log 2>&1")
open(f"{W}/jobs_postprocess.txt", "w").write("\n".join(jobs) + "\n")
print("postprocess jobs:", len(jobs))
