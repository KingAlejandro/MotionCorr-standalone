#!/usr/bin/env python3
"""Particle subsets and reconstruction jobs (i61_stageB_plan.py design).

Subsets are defined by movie id only, so membership is identical across arms:
all24, held22 (excludes development movies 00021, 00046) and the 22
delete-one-movie jackknife subsets of held22, for every arm.
"""
import os, sys, json
W = "/mnt/clathrin/alex-research-20261218/wave2B/exp"
BIN = "/home/alex/relion-container-tests/bin/relion-container-bin-r2"
DEV = ["00021", "00046"]
arms = sys.argv[1:]


def read_star(path):
    lines = open(path).read().splitlines()
    i = lines.index("data_particles")
    pre = lines[:i]
    j = i
    while not lines[j].startswith("loop_"):
        j += 1
    k = j + 1
    cols = []
    while lines[k].strip().startswith("_rln"):
        cols.append(lines[k].strip().split()[0])
        k += 1
    rows = [l for l in lines[k:] if l.strip()]
    return pre, lines[i:k], cols, rows


def mid_of(row, mic_idx):
    return row.split()[mic_idx].split("_")[-2]


plan, sizes = [], {}
for arm in arms:
    pre, hdr, cols, rows = read_star(f"{W}/proj/{arm}/Extract61/particles.star")
    mic = cols.index("_rlnMicrographName")
    mids = sorted({mid_of(r, mic) for r in rows})
    held = [m for m in mids if m not in DEV]
    assert len(mids) == 24 and len(held) == 22, (len(mids), len(held))
    sets = {"all24": mids, "held22": held}
    for m in held:
        sets[f"jk_{m}"] = [x for x in held if x != m]
    outdir = f"{W}/stars/{arm}"
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(f"{W}/rec/{arm}", exist_ok=True)
    os.makedirs(f"{W}/pp/{arm}", exist_ok=True)
    for name, keep in sets.items():
        ks = set(keep)
        sel = [r for r in rows if mid_of(r, mic) in ks]
        with open(f"{outdir}/{name}.star", "w") as fh:
            fh.write("\n".join(pre + hdr + sel) + "\n")
        sizes.setdefault(arm, {})[name] = len(sel)
        for h in (1, 2):
            out = f"{W}/rec/{arm}/{name}_half{h}_class001_unfil.mrc"
            plan.append(f"cd {W}/proj/{arm} && {BIN}/relion_reconstruct --i {outdir}/{name}.star --o {out} --ctf --sym D2 "
                        f"--subset {h} --pad 2 > {W}/logs/rec_{arm}_{name}_h{h}.log 2>&1")
open(f"{W}/jobs_reconstruct.txt", "w").write("\n".join(plan) + "\n")
json.dump(sizes, open(f"{W}/subset_sizes.json", "w"), indent=1, sort_keys=True)
print("reconstruct jobs:", len(plan))
print("held22 sizes identical across arms:", len({sizes[a]["held22"] for a in arms}) == 1)
