#!/usr/bin/env python3
"""Matched RELION projects, one per arm (pattern of mc-issue61/scripts/i61_setup.py).

Every downstream command is identical across arms; only the target of
MotionCorr/job002/Movies/<name>.mrc differs.
"""
import os, sys
W = "/mnt/clathrin/alex-research-20261218/wave2B/exp"
PRE = "/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted"
arms = sys.argv[1:]
MOVIES = ["00021", "00022", "00023", "00024", "00025", "00026", "00027", "00028",
          "00029", "00030", "00031", "00035", "00036", "00037", "00039", "00040",
          "00042", "00043", "00044", "00045", "00046", "00047", "00048", "00049"]
for arm in arms:
    p = f"{W}/proj/{arm}"
    for d in ("MotionCorr/job002/Movies", "CtfFind/job003", "Refine3D/job019", "MaskCreate/job020"):
        os.makedirs(f"{p}/{d}", exist_ok=True)
    for mid in MOVIES:
        tgt = f"{W}/runs/{arm}/MotionCorr/Movies/20170629_{mid}_frameImage.mrc"
        assert os.path.exists(tgt), tgt
        link = f"{p}/MotionCorr/job002/Movies/20170629_{mid}_frameImage.mrc"
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(tgt, link)
    for rel, tgt in [("CtfFind/job003/micrographs_ctf.star", f"{PRE}/CtfFind/job003/micrographs_ctf.star"),
                     ("Refine3D/job019/run_data.star", f"{PRE}/Refine3D/job019/run_data.star"),
                     ("MaskCreate/job020/mask.mrc", f"{PRE}/MaskCreate/job020/mask.mrc"),
                     ("mtf_k2_200kV.star", f"{PRE}/mtf_k2_200kV.star")]:
        link = f"{p}/{rel}"
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(tgt, link)
    print("project", arm)
