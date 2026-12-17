# Supplemental replay of the #289 controls

Registered before this replay on 12 December 2026. The original October
run stays STOPPED, with 95/160 jobs executed. Two B3 identity comparisons
failed for the CUDA zero fixture. After the existing directory and clock
normalisation, only the two CUDA duration values differed.

Apply [the comparator patch](stage_c_log.patch) to the grader at
`711c6edf9e8129b802fbd9cdae21f080f524251e`. Only in the per-movie log,
replace the finite, unsigned two-decimal millisecond values on the two
observed complete lines. Keep labels, units, line order, count, RMSD,
VRAM, output names, console, STAR, image, exit and publication checks.
Reject new differences. Preserve the original logs. All numerical cutoffs
and the stop rules for row validity, coverage, B3 and reproducibility stand.

The original host has competing GPU work. Run the full 160 K and N rows
on a Slurm-allocated A100, with new builds of the original experiment
source `96e7e7be0f08469da51c67a1ab251ae4e97cdfc3`. Use the pinned fixtures,
ledger, retained reference and scorer hashes. Record the new environment,
device, binary hashes and per-job receipts separately. Check the granted
CPU set, GPU occupancy, shared locks and scratch space before execution.
A cross-host replay cannot fill entries in the earlier run. Report field
accuracy failures separately from successful execution. Exclude tier M.

## Original host replication

After the SCARF replay, the original 80 GB A100 became idle. Re-run the
same 160-row ledger in a fresh directory with the retained binaries,
driver, fixtures, references, resource guard and CPU 80–87 / GPU 2 locks
on 4GPUs. Use the same two-line log amendment. Admit no foreign GPU PID
(the guard's exemption is set to PID 0). As before, score every result,
preserve the first stop and keep both earlier runs intact. Compare the
isotropic vel0-N9 regression explicitly across hosts. This replication
does not authorise tier M or a release.

## Original 65-row continuation

A fresh replication stopped at the CPU occupancy guard after 47 rows.
Keep that attempt separate. To answer the original question without
repeating the CPU phase, use the sealed 95 October rows as the inputs to
a separate 65-row continuation. Check all original file hashes before
using them. Regrade the original rows, including B3 and C-REPRO. Execute
exactly the original UNRUN set, in order, using the same program, pins,
amended comparator, thresholds and original-host resource guards as the
replication. Record all new outputs separately and mark reused rows
explicitly. Stop at any further guard or scoring failure. A combined
report must distinguish historical and new observations.

## Matched GPU session on the original host

The 65-row continuation stopped after 17 new CUDA rows. It compared
a fresh affine log with an October control. Free device memory differed
(80,718 versus 80,297 MiB). Retain that STOPPED record. Keep the memory
comparison and the two-line duration amendment unchanged.

In a separate directory, run all 80 CUDA rows together on the original
host, including the 65 originally missing and the 15 GPU controls.
Recheck the full October manifest and regrade all 80 original CPU
controls in ledger order. Use the original pins, devices, guards, locks,
B3 and C-REPRO checks from the preceding continuation. Stop on failure.
This is a separate replication. Do not attribute new results to October.
