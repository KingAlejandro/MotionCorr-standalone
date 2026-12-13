#!/usr/bin/env python3
"""CPU-only scheduling controls for #53: partition, merge, failure and resume.

No GPU, no tutorial dataset, no real binary required for the scheduling cases --
they run against tests/fake_worker.py, which reproduces the output naming and
fixed-name aggregates a real process writes. The point is to catch dropped,
duplicated or misrouted movies and mangled metadata before any hardware time is
spent.

Faults are injected rather than assumed: most cases here *are* the negative
control for a guard. The Python-side guards are additionally covered by
docs/multi_gpu/negative_controls.py, which removes each one in a scratch copy
and requires the corresponding case to fail. The one guard that harness cannot
reach is the C++ device-list rejection, because mutating it needs a rebuild;
its control is the recorded unpatched-main binary, which produces a different
message for the same input (docs/multi_gpu/gpu_evidence/a0_device_list_witness.log).

With --binary pointing at a built motioncorr, the --gpu device-list rejection is
also exercised against the real argument parser.

compare24.py is deliberately absent from this port. Post-#128 main ships
docs/issue85_laneC/compare_output_trees.py, which compares MRC header,
extended-header and payload hashes plus normalised STAR/EPS/log bytes against a
movie manifest and carries 18 of its own negative controls under the registered
OutputTreeComparator test. The compare24 cases that used to live here tested its
--reuse report cache -- report-identity keying, injectivity, staleness, and
exit-code agreement -- and that cache has no counterpart in the replacement, so
there is nothing left for them to protect. The one property that does generalise,
that a comparator's exit code must agree with the report it writes, moved to
tests/test_compare_output_trees.py rather than being dropped.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import signal
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "multi_gpu"
FAKE = ROOT / "tests" / "fake_worker.py"
sys.path.insert(0, str(TOOLS))
import star_io  # noqa: E402

PY = sys.executable

OPTICS = """
# version 30001

data_optics

loop_
_rlnOpticsGroupName #1
_rlnOpticsGroup #2
_rlnMicrographOriginalPixelSize #3
_rlnVoltage #4
_rlnSphericalAberration #5
_rlnAmplitudeContrast #6
opticsGroup1            1     0.885000   200.000000     1.400000     0.100000
'optics group two'      2     1.070000   300.000000     2.700000     0.070000

data_movies

loop_
_rlnMicrographMovieName #1
_rlnOpticsGroup #2
_rlnMicrographPreExposure #3
"""


def build_star(path: Path, rows: list[tuple[str, int, float]]) -> None:
    text = OPTICS.lstrip("\n")
    for name, optics, pre in rows:
        token = f"'{name}'" if " " in name else name
        text += f"{token} {optics} {pre:.6f}\n"
    text += "\n"
    path.write_text(text)


DEFAULT_ROWS = [
    ("Movies/20170629_00021_frameImage.tiff", 1, 0.000000),
    ("Movies/20170629_00022_frameImage.tiff", 1, 1.400000),
    ("Movies/20170629_00023_frameImage.tiff", 2, 2.800000),
    ("Movies/sub dir/20170629_00024_frameImage.tiff", 2, 4.200000),
    ("Movies/20170629_00025_frameImage.tiff", 1, 5.600000),
    ("Movies/20170629_00026_frameImage.tiff", 2, 7.000000),
]


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)


def partition(star: Path, n: int, outdir: Path, extra: list[str] | None = None):
    return run([PY, TOOLS / "partition_star.py", "--star", star, "--n", n,
                "--outdir", outdir] + (extra or []))


def merge(manifest: Path, workers: list[Path], out: Path, status: Path | None,
          report: Path | None = None, extra: list[str] | None = None):
    cmd = [PY, TOOLS / "merge_workers.py", "--manifest", manifest, "--out", out,
           "--workers"] + list(workers)
    if status:
        cmd += ["--status", status]
    if report:
        cmd += ["--report", report]
    return run(cmd + (extra or []))


def fake_status(tmp: Path, codes: list[int], verdict: str = "PASS",
                witness: dict | None = None, name: str = "status.json",
                manifest: Path | None = None,
                workers: list[Path] | None = None) -> Path:
    """A launcher status bound to the run it describes.

    merge_workers.py refuses a status that cannot be shown to describe the
    manifest and worker directories being merged, so this mirrors exactly what
    run_multi_gpu.py records: the resolved manifest path, its digest, and each
    worker's log path under its own directory. Defaults match run_workers().
    """
    p = tmp / name
    man = Path(manifest) if manifest is not None else tmp / "shards" / "shard_manifest.json"
    wdirs = workers if workers is not None else [tmp / f"w{k}" for k in range(len(codes))]
    body: dict = {"workers": [{"index": k, "returncode": rc,
                               "log": str((Path(wdirs[k]) / "launcher.console.log").resolve())}
                              for k, rc in enumerate(codes)],
                  "manifest": str(man.resolve()),
                  "manifest_sha256": hashlib.sha256(man.read_bytes()).hexdigest()
                                     if man.exists() else "",
                  "verdict": verdict}
    if witness is not None:
        body["gpu_witness"] = witness
    p.write_text(json.dumps(body))
    return p


def run_workers(tmp: Path, shard_dir: Path, n: int, prefix: str = "shard",
                per_worker: dict[int, list[str]] | None = None,
                resume: set[int] | None = None) -> tuple[list[Path], list[int]]:
    dirs, codes = [], []
    for k in range(n):
        wdir = tmp / f"w{k}"
        wdir.mkdir(exist_ok=True)
        cmd = [PY, FAKE, "--i", shard_dir / f"{prefix}_{n}way_{k}.star", "--o", wdir]
        if resume and k in resume:
            cmd.append("--only_do_unfinished")
        cmd += (per_worker or {}).get(k, [])
        cp = run(cmd)
        dirs.append(wdir)
        codes.append(cp.returncode)
    return dirs, codes


# --------------------------------------------------------------------------
# cases
# --------------------------------------------------------------------------

def case_empty_required_products_refused(tmp: Path) -> None:
    """An empty suffix list cannot turn missing scientific outputs into PASS."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:1])
    shards = tmp / "shards"
    assert partition(star, 1, shards).returncode == 0
    workers, codes = run_workers(tmp, shards, 1)
    manifest = shards / "shard_manifest.json"
    status = fake_status(tmp, codes)
    healthy = merge(manifest, workers, tmp / "healthy", status)
    assert healthy.returncode == 0, healthy.stderr + healthy.stdout
    for worker in workers:
        for path in worker.rglob("*"):
            if path.is_file() and path.suffix in (".mrc", ".star"):
                path.unlink()

    aggregate_marker = tmp / "aggregate_called"
    aggregate = tmp / "aggregate.py"
    aggregate.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\n"
                         f"Path({str(aggregate_marker)!r}).write_text('called')\n")
    aggregate.chmod(0o755)
    for i, products in enumerate(("", " ", ",,,", " , \t, ")):
        for with_aggregate in (False, True):
            out = tmp / f"empty_{i}_{with_aggregate}"
            report = tmp / f"empty_{i}_{with_aggregate}.json"
            extra = ["--products", products]
            if with_aggregate:
                extra += ["--aggregate-with", str(aggregate), "--input-star", str(star)]
            cp = merge(manifest, workers, out, status, report, extra)
            assert cp.returncode == 2 and "required product" in cp.stderr.lower(), \
                f"empty products accepted or refused too late: {cp.stdout} {cp.stderr}"
            assert not out.exists() and not report.exists(), \
                "invalid product list must be refused before staging"
            assert not aggregate_marker.exists(), "invalid product list launched aggregation"


def case_optics_assignment(tmp: Path) -> None:
    star = tmp / "movies.star"
    rows = [(f"Movies/{i}.mrc", group, i / 2)
            for i, group in enumerate([1, 1, 1, 1, 1, 2, 2, 2])]
    build_star(star, rows)
    out = tmp / "balanced"
    cp = partition(star, 3, out, ["--balance-optics"])
    assert cp.returncode == 0, cp.stderr
    manifest = json.loads((out / "shard_manifest.json").read_text())
    assert manifest["partition"] == "balanced-optics"
    assert manifest["canonical_movies"] == [r[0] for r in rows]
    source = star_io.movie_block(star_io.parse(star)).rows
    for shard, expected in zip(manifest["shards"], [[0, 3, 6], [1, 4, 7], [2, 5]]):
        assert shard["input_rows"] == expected
        actual = star_io.movie_block(star_io.parse(Path(shard["path"]))).rows
        assert [r.raw for r in actual] == [source[i].raw for i in expected]
    build_star(star, rows[:5])
    same = tmp / "same"
    assert partition(star, 3, same, ["--balance-optics"]).returncode == 0
    assert json.loads((same / "shard_manifest.json").read_text())["partition"] == "contiguous"


def case_roundtrip_and_metadata(tmp: Path) -> None:
    """Shards preserve optics, exposure and quoted paths byte for byte."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    cp = partition(star, 3, shards)
    assert cp.returncode == 0, cp.stderr

    src = star_io.parse(star)
    src_block = star_io.movie_block(src)
    src_rows = {r.values[src_block.column(star_io.MOVIE_LABEL)]: r for r in src_block.rows}

    optics_src = src.block("optics")
    seen: list[str] = []
    for k in range(3):
        sp = shards / f"shard_3way_{k}.star"
        sh = star_io.parse(sp)
        # optics block is byte-identical, so pixel size / voltage / group names
        # cannot have been altered by partitioning
        assert "".join(sh.lines[sh.block("optics").start : sh.block("movies").start]) == \
               "".join(src.lines[optics_src.start : src.block("movies").start]), \
               f"shard {k} optics block differs from input"
        blk = star_io.movie_block(sh)
        assert blk.labels == src_block.labels, f"shard {k} labels differ"
        for r in blk.rows:
            name = r.values[blk.column(star_io.MOVIE_LABEL)]
            assert r.raw == src_rows[name].raw, f"row bytes changed for {name}"
            assert r.values == src_rows[name].values, f"row values changed for {name}"
            seen.append(name)
    canonical = [r.values[src_block.column(star_io.MOVIE_LABEL)] for r in src_block.rows]
    assert seen == canonical, f"partition lost canonical order: {seen}"
    assert "Movies/sub dir/20170629_00024_frameImage.tiff" in seen, \
        "quoted path with a space was not carried through"

    man = json.loads((shards / "shard_manifest.json").read_text())
    assert man["canonical_movies"] == canonical
    assert sum(s["n_movies"] for s in man["shards"]) == len(canonical)


def case_empty_shard_rejected(tmp: Path) -> None:
    """More shards than movies is refused, not silently given a worker no work."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:2])
    cp = partition(star, 4, tmp / "shards")
    assert cp.returncode != 0, "empty shard was accepted"
    assert "empty shard" in cp.stderr, cp.stderr
    # positive control: the same input with a feasible shard count succeeds
    cp = partition(star, 2, tmp / "shards_ok")
    assert cp.returncode == 0, cp.stderr


def case_output_name_collision(tmp: Path) -> None:
    """Two movies that collapse to one output root are refused up front."""
    rows = list(DEFAULT_ROWS[:2]) + [
        ("Movies/set.1/a.tiff", 1, 0.0),
        ("Movies/set_1/a.tiff", 1, 1.4),
    ]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, f"collision not caught (rc={cp.returncode})"
    assert "output-name collision" in cp.stderr, cp.stderr
    assert star_io.output_root("Movies/set.1/a.tiff") == \
           star_io.output_root("Movies/set_1/a.tiff")
    # positive control: without the aliasing pair the same input partitions
    build_star(star, list(DEFAULT_ROWS[:2]) + [("Movies/set_2/a.tiff", 1, 0.0)])
    assert partition(star, 2, tmp / "shards_ok").returncode == 0


def case_duplicate_movie_in_input(tmp: Path) -> None:
    """A movie listed twice in the input is refused."""
    rows = list(DEFAULT_ROWS[:3]) + [DEFAULT_ROWS[0]]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, f"duplicate input row not caught (rc={cp.returncode})"
    assert "duplicate movie in input" in cp.stderr, cp.stderr


def case_clean_merge(tmp: Path) -> None:
    """A clean sharded run merges, with every movie present exactly once."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 3)
    assert codes == [0, 0, 0], codes
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]
    assert rep["n_movies_expected"] == 6

    # Metadata that went in comes out: each per-movie STAR still carries the
    # optics group and pre-exposure from the row it was partitioned from.
    for name, optics, pre in DEFAULT_ROWS:
        root = star_io.output_root(name)
        payload = json.loads((tmp / "merged" / (root + ".star")).read_text())
        assert payload["rlnMicrographMovieName"] == name, payload
        assert payload["rlnOpticsGroup"] == str(optics), payload
        assert abs(float(payload["rlnMicrographPreExposure"]) - pre) < 1e-9, payload

    # Per-worker fixed-name aggregates are preserved, not merged or dropped.
    assert any(p.endswith("w0/corrected_micrographs.star")
               for p in rep["per_worker_aggregates_preserved"]), rep
    assert not (tmp / "merged" / "corrected_micrographs.star").exists(), \
        "an unauthoritative aggregate was published into the merged tree"
    assert not (tmp / "merged" / "logfile.pdf").exists(), \
        "a logfile.pdf was published despite being path-dependent"


def case_lost_output(tmp: Path) -> None:
    """A movie a worker silently failed to produce fails the merge."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    lost = DEFAULT_ROWS[2][0]
    dirs, codes = run_workers(tmp, shards, 3,
                              per_worker={1: ["--fake_skip", lost]})
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 3, f"lost movie not caught (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any(p.startswith("lost:") and lost in p for p in rep["problems"]), rep["problems"]


def case_duplicate_and_misrouted_output(tmp: Path) -> None:
    """A worker producing a movie it was not assigned is caught twice over."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    man = json.loads((shards / "shard_manifest.json").read_text())
    stolen = man["shards"][1]["movies"][0]
    dirs, codes = run_workers(tmp, shards, 3,
                              per_worker={0: ["--fake_extra", stolen]})
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 3, f"duplicate output not caught (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any(p.startswith("misrouted:") for p in rep["problems"]), rep["problems"]
    assert any(p.startswith("duplicate:") for p in rep["problems"]), rep["problems"]


def case_unassigned_movie_output(tmp: Path) -> None:
    """Output for a movie in no shard is caught, not quietly staged."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2,
                              per_worker={0: ["--fake_extra", "Movies/ghost.tiff"]})
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 3, f"unassigned output not caught (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any("belongs to no movie" in p for p in rep["problems"]), rep["problems"]


def case_failed_worker_blocks_merge(tmp: Path) -> None:
    """A non-zero worker exit blocks the merge even when every file is present."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2, per_worker={1: ["--fake_fail_rc", "4"]})
    assert codes == [0, 4], codes
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 3, "failed worker was merged"
    rep = json.loads(report.read_text())
    assert any("exited 4" in p for p in rep["problems"]), rep["problems"]


def case_missing_status_blocks_merge(tmp: Path) -> None:
    """Merging without recorded exit codes is refused, not assumed clean."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, _ = run_workers(tmp, shards, 2)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", None, report)
    assert cp.returncode == 3, "merge proceeded with no exit codes checked"
    rep = json.loads(report.read_text())
    assert any("no --status" in p for p in rep["problems"]), rep["problems"]


def case_killed_worker_then_nonprefix_resume(tmp: Path) -> None:
    """A SIGKILLed worker fails the merge; resuming it completes a non-prefix gap."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    man = json.loads((shards / "shard_manifest.json").read_text())
    canonical = man["canonical_movies"]

    dirs, codes = run_workers(tmp, shards, 3,
                              per_worker={1: ["--fake_die_after", "1"]})
    assert codes[1] != 0, f"worker 1 was expected to die, exited {codes[1]}"
    assert codes[0] == 0 and codes[2] == 0, codes

    status = fake_status(tmp, codes)
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged_partial", status,
               tmp / "partial.json")
    assert cp.returncode == 3, "a killed worker's run was merged"
    partial = json.loads((tmp / "partial.json").read_text())
    assert any("exited" in p for p in partial["problems"]), partial["problems"]

    # The completed set must genuinely not be a prefix of canonical order, or
    # this exercises the easy case only.
    completed = [m for m in canonical
                 if any((d / (star_io.output_root(m) + ".mrc")).exists() for d in dirs)]
    assert completed != canonical[: len(completed)], (
        "the interrupted run happened to complete a prefix; the resume case would "
        f"not be exercised. completed={completed}")
    assert len(completed) < len(canonical)

    # Resume only the worker that died, against its own partial directory.
    dirs2, codes2 = run_workers(tmp, shards, 3, resume={0, 1, 2})
    assert codes2 == [0, 0, 0], codes2
    status2 = fake_status(tmp, codes2)
    report2 = tmp / "resumed.json"
    cp = merge(shards / "shard_manifest.json", dirs2, tmp / "merged_resumed", status2,
               report2)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report2.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]

    # Resume must not have altered what was already correct.
    for name, optics, pre in DEFAULT_ROWS:
        root = star_io.output_root(name)
        payload = json.loads((tmp / "merged_resumed" / (root + ".star")).read_text())
        assert payload["rlnMicrographMovieName"] == name
        assert payload["rlnOpticsGroup"] == str(optics)


def case_star_parser_refusals(tmp: Path) -> None:
    """Constructs the C++ reader mishandles are refused rather than guessed at."""
    star = tmp / "movies.star"

    build_star(star, DEFAULT_ROWS)
    good = star.read_text()

    star.write_bytes(good.replace("\n", "\r\n").encode())
    cp = partition(star, 2, tmp / "s_crlf")
    assert cp.returncode != 0 and "CR+LF" in cp.stderr, cp.stderr

    star.write_text(good.replace("Movies/20170629_00021_frameImage.tiff",
                                 "'Movies/unterminated.tiff"))
    cp = partition(star, 2, tmp / "s_quote")
    assert cp.returncode != 0 and "quoted token" in cp.stderr, cp.stderr

    star.write_text(good.replace("Movies/20170629_00021_frameImage.tiff",
                                 "\"Movies/a\a\".tiff\""))
    cp = partition(star, 2, tmp / "s_bel")
    assert cp.returncode != 0 and "\\a escape" in cp.stderr, cp.stderr

    star.write_text(good + "; multiline\n")
    cp = partition(star, 2, tmp / "s_semi")
    assert cp.returncode != 0 and "semicolon" in cp.stderr, cp.stderr

    star.write_text(good)
    assert partition(star, 2, tmp / "s_ok").returncode == 0


def case_collapsed_spaces_are_a_collision(tmp: Path) -> None:
    """simplify() collapses runs of spaces inside quotes, so two names alias."""
    assert star_io.tokenize(star_io.simplify("'a  b.tif' 1 0.0"))[0] == "a b.tif"
    rows = [("Movies/a b.tiff", 1, 0.0), ("Movies/a  b.tiff", 1, 1.4),
            ("Movies/c.tiff", 1, 2.8)]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, (
        "two names the C++ reader cannot tell apart were accepted "
        f"(rc={cp.returncode})")
    assert "duplicate movie in input" in cp.stderr, cp.stderr


def case_launcher_refuses_cpu_gpu_confusion(tmp: Path) -> None:
    """A CPU run cannot be filed as a GPU run by omitting --devices."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "run1",
              "--binary", FAKE, "--workers", "2"])
    assert cp.returncode == 2 and "--no-witness" in cp.stderr, cp.stderr

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "run2",
              "--binary", FAKE, "--workers", "2", "--no-witness"])
    # Check the launcher wired up shards, per-worker dirs, and a status file
    # carrying both exit codes.
    status = json.loads((tmp / "run2" / "status.json").read_text())
    assert status["n_workers"] == 2, status
    assert [w["returncode"] for w in status["workers"]] == [0, 0], status
    assert status["devices"] is None
    assert "no throughput claim" in status["wall_seconds_note"]
    assert cp.returncode == 0, cp.stderr

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "run2",
              "--binary", FAKE, "--workers", "2", "--no-witness"])
    assert cp.returncode == 2 and "refusing to reuse" in cp.stderr, cp.stderr


def case_gpu_witness_logic(tmp: Path) -> None:
    """The device witness fails closed on aliased, unobserved and shared devices."""
    sys.path.insert(0, str(TOOLS))
    import gpu_witness

    devices = [
        {"smi_index": "0", "uuid": "GPU-aaaa", "name": "A", "memory_total": "1"},
        {"smi_index": "1", "uuid": "GPU-bbbb", "name": "B", "memory_total": "1"},
    ]
    chosen = gpu_witness.select(["0", "GPU-bbbb"], devices)
    assert [c["uuid"] for c in chosen] == ["GPU-aaaa", "GPU-bbbb"]
    try:
        gpu_witness.select(["0", "GPU-aaaa"], devices)
        raise AssertionError("two selectors for one physical device were accepted")
    except gpu_witness.WitnessError as exc:
        assert "one GPU, not two" in str(exc)

    env = gpu_witness.worker_env(devices[1], {"PATH": "/x"})
    assert env["CUDA_VISIBLE_DEVICES"] == "GPU-bbbb"

    expected = {11: "GPU-aaaa", 22: "GPU-bbbb"}
    ok = gpu_witness.check_observations(expected, [
        {"pid": "11", "gpu_uuid": "GPU-aaaa", "used_gpu_memory": "1 MiB"},
        {"pid": "22", "gpu_uuid": "GPU-bbbb", "used_gpu_memory": "1 MiB"},
    ])
    assert ok["all_pids_witnessed_on_intended_distinct_devices"] is True
    assert ok["distinct_devices_witnessed"] == 2

    # never observed -> unwitnessed, not a pass
    bad = gpu_witness.check_observations(expected, [
        {"pid": "11", "gpu_uuid": "GPU-aaaa", "used_gpu_memory": "1 MiB"}])
    assert bad["unwitnessed_pids"] == [22]
    assert bad["all_pids_witnessed_on_intended_distinct_devices"] is False

    # both workers actually on one device -> caught
    shared = gpu_witness.check_observations(expected, [
        {"pid": "11", "gpu_uuid": "GPU-aaaa", "used_gpu_memory": "1 MiB"},
        {"pid": "22", "gpu_uuid": "GPU-aaaa", "used_gpu_memory": "1 MiB"}])
    assert shared["shared_devices"], shared
    assert shared["wrong_device"], shared
    assert shared["all_pids_witnessed_on_intended_distinct_devices"] is False
    assert shared["distinct_devices_witnessed"] == 1


def case_device_argument_validation(tmp: Path, binary: str) -> None:
    """Lists require an existing STAR on Linux CUDA builds and are refused elsewhere."""
    missing = tmp / "no_such_input.star"
    for spec, needle in (("0:1:2:3", "4 device entries"),
                         ("0,1", "2 device entries"),
                         ("0:1", "2 device entries"),
                         ("0abc", "not a non-negative device id"),
                         ("-1", "not a non-negative device id"),
                         ("2147483648", "outside the supported device id range"),
                         ("4294967296", "outside the supported device id range"),
                         ("18446744073709551616", "outside the supported device id range"),
                         ("9" * 128, "outside the supported device id range")):
        cp = run([binary, "--i", missing, "--o", tmp / "out", "--use_own",
                  "--gpu", spec])
        assert cp.returncode != 0, f"--gpu {spec} was accepted"
        combined = cp.stdout + cp.stderr
        assert needle in combined, f"--gpu {spec}: {combined[:400]}"
        assert spec in combined, f"--gpu {spec} not quoted back: {combined[:400]}"

    # Both ends of the representable range (and leading zeroes) must reach the
    # next check. A rejection of every argument is not a valid range parser.
    for spec in ("0", "00000000000000000000000000000000", "2147483647",
                 "000000000000000000002147483647"):
        cp = run([binary, "--i", missing, "--o", tmp / "out", "--use_own", "--gpu", spec])
        combined = cp.stdout + cp.stderr
        assert "device entries" not in combined, combined[:400]
        assert "not a non-negative" not in combined, combined[:400]
        assert "outside the supported device id range" not in combined, combined[:400]
        assert cp.returncode != 0, f"--gpu {spec} with a missing input must still fail"
        cpu_only = "built without CUDA support" in combined
        if int(spec) == 0:
            cuda_build = ("Using CUDA acceleration on GPU device 0" in combined
                          or "Invalid GPU device ID 0" in combined
                          or "no_such_input.star" in combined)
        else:
            cuda_build = "Invalid GPU device ID 2147483647" in combined
        assert cpu_only or cuda_build, \
            f"representable --gpu {spec} failed for an unrecognised reason: {combined[:400]}"

    # The native ordinal rule must not constrain the external backend's syntax.
    for spec in ("0:1", "4294967296"):
        cp = run([binary, "--i", missing, "--o", tmp / "external", "--use_motioncor2",
                  "--motioncor2_exe", "/bin/false", "--gpu", spec])
        combined = cp.stdout + cp.stderr
        assert cp.returncode != 0 and "no_such_input.star" in combined, combined[:400]
        assert "device entries" not in combined, combined[:400]
        assert "outside the supported device id range" not in combined, combined[:400]


def case_aggregate_star_canonical_order(tmp: Path) -> None:
    """The regenerated dataset STAR must be in canonical input order."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 3)
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--only_do_unfinished "
                      "--fake_note=args-were-forwarded"])
    assert cp.returncode == 0, cp.stderr + cp.stdout
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]
    agg = rep["aggregate_star"]
    assert agg["returncode"] == 0, agg
    assert agg["n_rows"] == len(DEFAULT_ROWS), agg
    assert agg["row_order"] == "canonical", agg
    # The extra arguments really reached the process. Asserting on the recorded
    # command alone would be vacuous -- --only_do_unfinished is added
    # unconditionally -- so this checks a side effect only a forwarded argument
    # could produce. argparse.REMAINDER after a named option silently captures
    # nothing, which is the failure this case exists to catch.
    note = tmp / "merged" / "note.txt"
    assert note.exists() and note.read_text().strip() == "args-were-forwarded", \
        f"extra aggregate arguments were dropped; command was {agg['command']}"

    merged_star = (tmp / "merged" / "corrected_micrographs.star").read_text()
    for name, _, _ in DEFAULT_ROWS:
        assert star_io.output_root(name) + ".mrc" in merged_star, name


def case_aggregate_wrong_order_rejected(tmp: Path) -> None:
    """An aggregate STAR in completion order rather than input order fails."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 3)
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--only_do_unfinished "
                      "--fake_reverse_aggregate"])
    assert cp.returncode == 3, f"reversed aggregate order accepted (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any("canonical input order" in p for p in rep["problems"]), rep["problems"]


def case_aggregate_star_must_match_partition_content(tmp: Path) -> None:
    """Same movie rows with edited optics may not source aggregate metadata."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    manifest = json.loads((shards / "shard_manifest.json").read_text())
    original_sha = manifest["input_sha256"]
    dirs, codes = run_workers(tmp, shards, 2)

    original = star.read_bytes()
    modified = original.replace(b"0.885000", b"0.886000", 1)
    assert modified != original and len(modified) == len(original)
    old_stat = star.stat()
    star.write_bytes(modified)
    os.utime(star, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert star.stat().st_size == old_stat.st_size
    assert star.stat().st_mtime_ns == old_stat.st_mtime_ns
    assert hashlib.sha256(star.read_bytes()).hexdigest() != original_sha

    out = tmp / "must_not_aggregate"
    report = tmp / "aggregate_identity.json"
    cp = merge(shards / "shard_manifest.json", dirs, out,
               fake_status(tmp, codes, manifest=shards / "shard_manifest.json",
                           workers=dirs), report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_note=aggregate-ran"])
    assert cp.returncode == 2, \
        f"aggregate accepted a changed same-size/same-mtime STAR (rc={cp.returncode})"
    assert "does not match the partition manifest" in cp.stderr, cp.stderr
    assert not (out / "note.txt").exists(), "aggregate binary ran on unrelated optics"


def case_aggregate_args_may_not_override_owned_paths(tmp: Path) -> None:
    """Extra arguments cannot redirect the verified aggregate input or output."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    altered = tmp / "changed_optics.star"
    altered.write_bytes(star.read_bytes().replace(b"200.000000", b"201.000000", 1))
    assert altered.read_bytes() != star.read_bytes()
    for name, args in (("input", ["--i", str(altered)]),
                       ("output", ["--o", str(tmp / "redirected")])):
        out = tmp / f"merge_{name}"
        cp = merge(shards / "shard_manifest.json", dirs, out, status,
                   extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                          "--aggregate-args=" + shlex.join(args)])
        assert cp.returncode == 2, \
            f"aggregate accepted owned {args[0]} override: {cp.returncode}; {cp.stdout}; {cp.stderr}"
        assert args[0] in cp.stderr and "aggregate" in cp.stderr, cp.stderr
        assert not out.exists(), "staging started before argument ownership was checked"
        assert not (tmp / "redirected").exists(), "aggregate wrote outside its staged tree"

    out = tmp / "merge_valid"
    cp = merge(shards / "shard_manifest.json", dirs, out, status,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_note=valid"])
    assert cp.returncode == 0, cp.stderr + cp.stdout
    assert (out / "note.txt").read_text().strip() == "valid"


def case_decorated_output_collision(tmp: Path) -> None:
    """A movie whose root is another movie's decorated output is refused."""
    rows = [("Movies/a.tiff", 1, 0.0), ("Movies/a_PS.tiff", 1, 1.4),
            ("Movies/b.tiff", 1, 2.8)]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, (
        f"a_PS.mrc is both movie 'a_PS''s image and movie 'a''s power spectrum "
        f"under --grouping_for_ps, yet the pair was accepted (rc={cp.returncode})")
    assert "decorated-output collision" in cp.stderr, cp.stderr
    # positive control: rename the second movie and the same input partitions
    build_star(star, [("Movies/a.tiff", 1, 0.0), ("Movies/aPS.tiff", 1, 1.4),
                      ("Movies/b.tiff", 1, 2.8)])
    assert partition(star, 2, tmp / "shards_ok").returncode == 0
    # MotionCor2's local-shift log <root>0-Patch-Patch.log is movie
    # 'a0-Patch-Patch''s own .log.
    build_star(star, [("Movies/a.tiff", 1, 0.0), ("Movies/a0-Patch-Patch.tiff", 1, 1.4),
                      ("Movies/b.tiff", 1, 2.8)])
    cp = partition(star, 2, tmp / "shards_mc2")
    assert cp.returncode == 3 and "decorated-output collision" in cp.stderr, \
        (cp.returncode, cp.stderr)


def case_manifest_digest_binds_parsed_snapshot(tmp: Path) -> None:
    """The manifest digest is of the bytes the shards were built from.

    The input is replaced after it has been parsed and round-tripped but before
    the manifest is written. Re-reading the file for the digest would record the
    replacement, and the merge's digest checks would then accept it.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    original = star.read_bytes()
    replacement = original.replace(b"200.000000", b"201.000000", 1)
    assert replacement != original
    wrapper = tmp / "replace_mid_partition.py"
    wrapper.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(TOOLS)!r})\n"
        "import partition_star as ps\n"
        "preflight = ps.preflight\n"
        "def replaced(*a, **k):\n"
        f"    open({str(star)!r}, 'wb').write({replacement!r})\n"
        "    return preflight(*a, **k)\n"
        "ps.preflight = replaced\n"
        "raise SystemExit(ps.main())\n")
    shards = tmp / "shards"
    cp = run([PY, wrapper, "--star", star, "--n", 2, "--outdir", shards])
    assert cp.returncode == 0, cp.stderr
    assert star.read_bytes() == replacement, "the replacement never happened"
    man = json.loads((shards / "shard_manifest.json").read_text())
    assert man["input_sha256"] == hashlib.sha256(original).hexdigest(), (
        "manifest digest is of the replaced file, not of the snapshot the "
        "shards were built from")


def case_real_output_suffixes_attributed(tmp: Path) -> None:
    """Every suffix the real binary emits is attributed to the right movie."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 3, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 3)

    man = json.loads((shards / "shard_manifest.json").read_text())
    owners = {r: s["index"] for s in man["shards"]
              for r in s["output_roots"]}
    # The decorations the runner actually writes: _shifts.eps (:950), .log,
    # _noDW/_DW/_DWS/_PS/_EVN/_ODD.mrc, _frames.mrcs. Drop them into the worker
    # that owns each movie, then require a clean merge.
    for root, k in owners.items():
        # .out/.err/.com and 0-Patch-Patch.log come from --use_motioncor2
        # (executeMotioncor2, getShiftsMotioncor2).
        for extra in ("_shifts.eps", ".log", "_noDW.mrc", "_PS.mrc", "_EVN.mrc",
                      "_ODD.mrc", "_DW.mrc", "_DWS.mrc", "_frames.mrcs",
                      ".out", ".err", ".com", "0-Patch-Patch.log"):
            f = dirs[k] / (root + extra)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
    # run_multi_gpu.py drops these into each worker directory
    for d in dirs:
        (d / "command.json").write_text("{}")

    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]

    # ...and the same file under the WRONG worker is still caught.
    wrong = dirs[(owners[man["shards"][0]["output_roots"][0]] + 1) % 3] / (
        man["shards"][0]["output_roots"][0] + "_shifts.eps")
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_text("x")
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged2", status,
               tmp / "report2.json")
    assert cp.returncode == 3, "a misrouted _shifts.eps was accepted"
    rep2 = json.loads((tmp / "report2.json").read_text())
    assert any(p.startswith("misrouted:") for p in rep2["problems"]), rep2["problems"]


def case_dotted_shift_plot_root(tmp: Path) -> None:
    """Actual runner plot names differ from normalized numerical roots."""
    movies = ["session.1/a.tiff", "/session.2/b.tiff"]
    star = tmp / "movies.star"
    build_star(star, [(m, 1, 0.0) for m in movies])
    shards = tmp / "shards"
    def require(ok, why):
        if not ok:
            raise AssertionError(why)
    cp = partition(star, 2, shards)
    require(cp.returncode == 0, cp.stderr)
    dirs = [tmp / "w0", tmp / "w1"]
    for movie, wdir in zip(movies, dirs):
        for suffix in (".mrc", ".star", "_shifts.eps"):
            rel = star_io.movie_output_path(movie, suffix)
            target = wdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("retained " + suffix)
    status = fake_status(tmp, [0, 0], manifest=shards / "shard_manifest.json", workers=dirs)
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status,
               extra=["--products", ".mrc,.star,_shifts.eps"])
    require(cp.returncode == 0, cp.stderr)
    for movie in movies:
        require((tmp / "merged" / star_io.shift_plot_path(movie)).exists(), "actual plot lost")
    # The same actual plot in the other worker must remain a powered refusal.
    wrong = dirs[1] / star_io.shift_plot_path(movies[0])
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_text("misrouted")
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "bad", status)
    require(cp.returncode == 3 and "misrouted" in cp.stdout + cp.stderr,
            "actual shift plot misroute was not refused")
    build_star(star, [("../outside.tiff", 1, 0.0)])
    cp = partition(star, 1, tmp / "unsafe")
    require(cp.returncode == 3 and not (tmp / "unsafe").exists(), "escaping plot staged")


def case_failed_device_witness_blocks_merge(tmp: Path) -> None:
    """A failed GPU-distinctness witness is not laundered into a merge PASS."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    assert codes == [0, 0], codes
    # Every worker exited cleanly and every file is present. The only thing
    # wrong is that both were observed on one physical GPU.
    status = fake_status(tmp, codes, verdict="FAIL", witness={
        "unwitnessed_pids": [],
        "wrong_device": [{"pid": 2, "expected": "GPU-bbbb", "observed": ["GPU-aaaa"]}],
        "shared_devices": [{"gpu_uuid": "GPU-aaaa", "pids": [1, 2]}],
        "distinct_devices_witnessed": 1,
        "all_pids_witnessed_on_intended_distinct_devices": False,
    })
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 3, "a run whose device witness failed was merged as PASS"
    rep = json.loads(report.read_text())
    assert any("launcher verdict is FAIL" in p for p in rep["problems"]), rep["problems"]
    assert any("shared_devices" in p for p in rep["problems"]), rep["problems"]

    # positive control: same files, same exit codes, witness held
    ok = fake_status(tmp, codes, verdict="PASS", name="status_ok.json")
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged_ok", ok,
               tmp / "report_ok.json")
    assert cp.returncode == 0, cp.stderr


def sha256_of(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def patched_merge(tmp: Path, patch: str, manifest: Path, workers: list[Path], out: Path,
                  status: Path, report: Path | None = None,
                  extra: list[str] | None = None):
    """merge_workers.main() run after `patch` has replaced something it calls."""
    wrapper = tmp / f"patched_{out.name}.py"
    wrapper.write_text(f"import sys\nsys.path.insert(0, {str(TOOLS)!r})\n" + patch
                       + "\nimport merge_workers\nraise SystemExit(merge_workers.main())\n")
    cmd = [PY, wrapper, "--manifest", manifest, "--out", out, "--workers"] + list(workers)
    cmd += ["--status", status] + (["--report", report] if report else [])
    return run(cmd + (extra or []))


NO_LINK = ("import os, errno\n"
           "def no_link(*a, **k):\n"
           "    raise OSError(errno.EXDEV, 'Invalid cross-device link')\n"
           "os.link = no_link\n")


def staged_pairs(rep: dict, workers: list[Path], out: Path) -> list[tuple[Path, Path]]:
    pairs = []
    for rel in rep["staged_sha256"]:
        src = [w / rel for w in workers if (w / rel).exists()]
        assert len(src) == 1, (rel, src)
        pairs.append((src[0], out / rel))
    return pairs


def case_link_staging_with_aggregate(tmp: Path) -> None:
    """Products are hardlinked by default, also when the aggregate step runs.

    Linking was refused next to --aggregate-with because a rewrite would reach
    the worker's file through the shared inode. The after-check now compares
    each staged product's stat key and the report keeps each staged sha256, so
    a rewrite is still detected and still has a reference.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    for mode, extra in (("auto", []), ("link", ["--link"]), ("link2", ["--stage", "link"])):
        report = tmp / f"report_{mode}.json"
        out = tmp / f"merged_{mode}"
        cp = merge(shards / "shard_manifest.json", dirs, out, status, report,
                   extra=extra + ["--aggregate-with", str(FAKE), "--input-star", str(star)])
        assert cp.returncode == 0, f"{mode}: rc={cp.returncode} {cp.stderr}"
        rep = json.loads(report.read_text())
        n = rep["n_files_staged"]
        assert n > 0 and rep["staging"]["staged_by"] == {"link": n}, rep["staging"]
        # a hand-written status has no exit digests, so the merge hashes once
        assert rep["staging"]["digest_source"] == {"merge": n}, rep["staging"]
        for src, dst in staged_pairs(rep, dirs, out):
            assert os.stat(src).st_ino == os.stat(dst).st_ino, f"{dst} is not a link"
            assert rep["staged_sha256"][str(dst.relative_to(out))] == sha256_of(src)

    report = tmp / "report_copy.json"
    out = tmp / "merged_copy"
    cp = merge(shards / "shard_manifest.json", dirs, out, status, report,
               extra=["--stage", "copy", "--aggregate-with", str(FAKE),
                      "--input-star", str(star)])
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report.read_text())
    assert rep["staging"]["staged_by"] == {"copy": rep["n_files_staged"]}, rep["staging"]
    for src, dst in staged_pairs(rep, dirs, out):
        assert os.stat(src).st_ino != os.stat(dst).st_ino, f"{dst} was linked under copy"
        assert src.read_bytes() == dst.read_bytes()
        assert os.stat(src).st_mtime_ns == os.stat(dst).st_mtime_ns, "copy lost mtime"


def case_link_refusal_falls_back_to_copy(tmp: Path) -> None:
    """Where the filesystem refuses a link, auto copies and link fails.

    os.link is made to raise EXDEV, as it does across filesystems. auto must
    produce the same tree by copying; --stage link must stop rather than fall
    back; an errno that does not mean "cannot link here" (EIO) is a staging
    failure under auto too, not a reason to copy.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    man = shards / "shard_manifest.json"
    agg = ["--aggregate-with", str(FAKE), "--input-star", str(star)]

    report = tmp / "report_auto.json"
    cp = patched_merge(tmp, NO_LINK, man, dirs, tmp / "merged_auto", status, report, agg)
    assert cp.returncode == 0, f"auto did not fall back to copying: {cp.stderr}"
    rep = json.loads(report.read_text())
    n = rep["n_files_staged"]
    assert rep["staging"]["staged_by"] == {"copy": n}, rep["staging"]
    assert rep["staging"]["link_fallback_errno"] == {"EXDEV": n}, rep["staging"]
    for src, dst in staged_pairs(rep, dirs, tmp / "merged_auto"):
        assert os.stat(src).st_ino != os.stat(dst).st_ino
        assert src.read_bytes() == dst.read_bytes()

    cp = patched_merge(tmp, NO_LINK, man, dirs, tmp / "merged_strict", status,
                       extra=["--stage", "link"] + agg)
    assert cp.returncode == 2, f"--stage link fell back (rc={cp.returncode})"
    assert "does not fall back" in cp.stderr, cp.stderr

    eio = NO_LINK.replace("errno.EXDEV", "errno.EIO")
    report = tmp / "report_eio.json"
    cp = patched_merge(tmp, eio, man, dirs, tmp / "merged_eio", status, report, agg)
    assert cp.returncode == 3, f"EIO from link was treated as a fallback (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any("could not be staged" in p for p in rep["problems"]), rep["problems"]
    assert not (tmp / "merged_eio" / "_workers" / "merge.log").exists(), \
        "aggregate binary ran after a staging failure"


def launch(tmp: Path, name: str, rows=DEFAULT_ROWS, extra: list[str] | None = None) -> Path:
    star = tmp / "movies.star"
    if not star.exists():
        build_star(star, rows)
    out = tmp / name
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", out,
              "--binary", FAKE, "--workers", "2", "--no-witness"] + (extra or []))
    assert cp.returncode == 0, cp.stdout + cp.stderr
    return out


def merge_launch(tmp: Path, out: Path, name: str, extra: list[str] | None = None):
    report = tmp / f"report_{name}.json"
    cp = merge(out / "shards" / "shard_manifest.json", [out / "w0", out / "w1"],
               tmp / f"merged_{name}", out / "status.json", report,
               extra=(extra or []) + ["--aggregate-with", str(FAKE),
                                      "--input-star", str(tmp / "movies.star")])
    rep = json.loads(report.read_text()) if report.exists() else None
    return cp, rep


def case_launcher_exit_digests_are_reused(tmp: Path) -> None:
    """The launcher digests each worker's outputs at exit, and the merge reuses them.

    Linked products whose stat key still equals the recorded one are not read
    again, so the whole run hashes each byte once.
    """
    out = launch(tmp, "run")
    st = json.loads((out / "status.json").read_text())
    for k, w in enumerate(st["workers"]):
        rec = w["exit_digest"]
        assert rec["status"] == "complete", rec
        wdir = out / f"w{k}"
        files = {str(f.relative_to(wdir)) for f in wdir.rglob("*") if f.is_file()}
        assert set(rec["outputs"]) == files - {"launcher.console.log", "command.json"}, \
            (sorted(rec["outputs"]), sorted(files))
        for rel, v in rec["outputs"].items():
            assert v["sha256"] == sha256_of(wdir / rel), rel
            s = os.stat(wdir / rel)
            assert v["key"] == [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns,
                                s.st_ctime_ns], rel
    cp, rep = merge_launch(tmp, out, "reuse")
    assert cp.returncode == 0, cp.stderr
    n = rep["n_files_staged"]
    assert rep["staging"]["digest_source"] == {"worker exit": n}, rep["staging"]
    for rel, sha in rep["staged_sha256"].items():
        assert sha == sha256_of(tmp / "merged_reuse" / rel), rel

    # copying reads the bytes anyway, and checks them against the record
    out = launch(tmp, "run_copy")
    cp, rep = merge_launch(tmp, out, "copy", ["--stage", "copy"])
    assert cp.returncode == 0, cp.stderr
    assert rep["staging"]["digest_source"] == {"verified": rep["n_files_staged"]}, \
        rep["staging"]


def case_change_after_worker_exit_detected(tmp: Path) -> None:
    """Outputs changed, added or removed between worker exit and the merge fail it.

    The rewrite keeps the size and restores mtime with utime, so only the
    ctime and the bytes say anything changed.
    """
    out = launch(tmp, "rewrite")
    victim = next(f for f in sorted((out / "w0").rglob("*.mrc")))
    data = bytearray(victim.read_bytes())
    data[-1] ^= 0xFF
    s = os.stat(victim)
    victim.write_bytes(bytes(data))
    os.utime(victim, ns=(s.st_atime_ns, s.st_mtime_ns))
    for mode in ("auto", "copy"):
        cp, rep = merge_launch(tmp, out, f"rewrite_{mode}", ["--stage", mode])
        assert cp.returncode == 3, f"{mode}: post-exit rewrite merged (rc={cp.returncode})"
        assert any("changed after the worker exited" in p for p in rep["problems"]), \
            rep["problems"]

    # same bytes, new stat key: re-hashed, matches, merges
    out = launch(tmp, "same")
    victim = next(f for f in sorted((out / "w0").rglob("*.mrc")))
    victim.write_bytes(victim.read_bytes())
    cp, rep = merge_launch(tmp, out, "same")
    assert cp.returncode == 0, cp.stderr
    assert rep["staging"]["digest_source"].get("verified") == 1, rep["staging"]

    out = launch(tmp, "appeared")
    (out / "w1" / "late.txt").write_text("written after exit\n")
    cp, rep = merge_launch(tmp, out, "appeared")
    assert cp.returncode == 3
    assert "worker 1: late.txt appeared after the worker exited" in rep["problems"], \
        rep["problems"]

    out = launch(tmp, "missing")
    gone = next(f for f in sorted((out / "w1").rglob("*.star")))
    rel = str(gone.relative_to(out / "w1"))
    gone.unlink()
    cp, rep = merge_launch(tmp, out, "missing")
    assert cp.returncode == 3
    assert f"worker 1: {rel} existed at worker exit and is now missing" in rep["problems"], \
        rep["problems"]


def case_preserved_aggregate_change_after_exit_detected(tmp: Path) -> None:
    """A worker's own aggregate, kept under _workers/, is checked against its exit record.

    Its path is still present at merge time, so the presence check alone cannot
    see a rewrite; size and mtime are restored, leaving ctime and the bytes.
    """
    out = launch(tmp, "agg_rewrite")
    victim = out / "w1" / "corrected_micrographs.star"
    s = os.stat(victim)
    data = bytearray(victim.read_bytes())
    data[-2] ^= 0x01
    victim.write_bytes(bytes(data))
    os.utime(victim, ns=(s.st_atime_ns, s.st_mtime_ns))
    cp, rep = merge_launch(tmp, out, "agg_rewrite")
    assert cp.returncode == 3, f"altered worker aggregate merged (rc={cp.returncode})"
    assert any(p.startswith("worker 1: corrected_micrographs.star changed after the worker "
                            "exited") for p in rep["problems"]), rep["problems"]


def case_exit_digest_records_validated(tmp: Path) -> None:
    """A malformed, failed or partial exit record fails the merge, never passes silently."""
    out = launch(tmp, "run")
    status = out / "status.json"
    original = json.loads(status.read_text())

    def with_record(name: str, edit) -> dict:
        st = json.loads(json.dumps(original))
        edit(st["workers"][0])
        status.write_text(json.dumps(st))
        cp, rep = merge_launch(tmp, out, name)
        assert cp.returncode == 3, f"{name}: merged (rc={cp.returncode}) {cp.stderr}"
        return rep

    first = sorted(original["workers"][0]["exit_digest"]["outputs"])[0]

    def bad_hex(w):
        w["exit_digest"]["outputs"][first]["sha256"] = "zz" * 32
    rep = with_record("malformed", bad_hex)
    assert "worker 0: exit digest record is malformed" in rep["problems"], rep["problems"]

    def failed(w):
        w["exit_digest"] = {"status": "error", "error": "RuntimeError: clock"}
    rep = with_record("failed", failed)
    assert any("worker 0: outputs were not digested at exit" in p
               for p in rep["problems"]), rep["problems"]

    def per_file(w):
        w["exit_digest"]["outputs"][first] = {"error": "FileChanged: moved"}
    rep = with_record("per_file", per_file)
    assert any(f"worker 0: {first} could not be digested at exit" in p
               for p in rep["problems"]), rep["problems"]

    status.write_text(json.dumps(original))
    cp, rep = merge_launch(tmp, out, "restored")
    assert cp.returncode == 0, cp.stderr


def case_timestamp_barrier_failure_fails_closed(tmp: Path) -> None:
    """If staged timestamps cannot be ordered, the aggregate does not run and the verdict is FAIL.

    The problem is added after the report was first built, which is also the
    path an input STAR changed after preflight takes; the verdict must follow
    the final problem list.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    patch = ("import output_digests\n"
             "def fail(*a, **k):\n"
             "    raise RuntimeError('probe clock did not advance')\n"
             "output_digests.ctime_barrier = fail\n")
    report = tmp / "report.json"
    cp = patched_merge(tmp, patch, shards / "shard_manifest.json", dirs, tmp / "merged",
                       status, report, ["--aggregate-with", str(FAKE),
                                        "--input-star", str(star)])
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "FAIL" and cp.returncode == 3, (rep["verdict"], cp.returncode)
    assert any("cannot order staged timestamps" in p for p in rep["problems"]), rep["problems"]
    assert not (tmp / "merged" / "_workers" / "merge.log").exists(), \
        "aggregate binary ran without the timestamp barrier"


def case_output_digest_primitives(tmp: Path) -> None:
    """hash_file, ctime_barrier and digest_tree refuse what they cannot vouch for."""
    sys.path.insert(0, str(TOOLS))
    import output_digests as od
    f = tmp / "a.bin"
    f.write_bytes(b"abc" * 1000)
    key = od.stat_key(os.stat(f))
    assert od.hash_file(f, key) == sha256_of(f)
    try:
        od.hash_file(f, key[:4] + [key[4] - 1])
        raise AssertionError("hash_file accepted a stale stat key")
    except od.FileChanged:
        pass
    assert od.ctime_barrier(tmp, key[4], {key[0]}) >= 0
    for after, devs in ((key[4] + 60 * 10**9, {key[0]}), (key[4], {key[0], key[0] + 1})):
        try:
            od.ctime_barrier(tmp, after, devs, timeout=0.2)
            raise AssertionError(f"barrier passed for after={after} devices={devs}")
        except RuntimeError:
            pass
    assert not list(tmp.glob(".ctime-probe-*")), "barrier left its probe behind"
    (tmp / "skip.txt").write_text("launcher file\n")
    calls: list = []
    barrier, hash_file = od.ctime_barrier, od.hash_file

    def spy_barrier(probe, after, devs, *a, **k):
        calls.append(("barrier", after, devs))
        return barrier(probe, after, devs, *a, **k)

    def spy_hash(path, k):
        calls.append(("hash", str(path)))
        return hash_file(path, k)
    od.ctime_barrier, od.hash_file = spy_barrier, spy_hash
    try:
        rec = od.digest_tree(tmp, tmp, skip=frozenset({"skip.txt"}))
    finally:
        od.ctime_barrier, od.hash_file = barrier, hash_file
    assert set(rec) == {"a.bin"} and rec["a.bin"]["sha256"] == sha256_of(f), rec
    # the clock must pass every listed ctime before any byte is read
    assert calls and calls[0] == ("barrier", key[4], {key[0]}), calls
    stop = threading.Event()
    stop.set()
    try:
        od.digest_tree(tmp, tmp, stop=stop)
        raise AssertionError("digest_tree returned a partial record after stop")
    except RuntimeError:
        pass


def case_missing_worker_directory(tmp: Path) -> None:
    """A worker directory that does not exist fails the merge."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    # The status must describe the directories actually merged, or the merge
    # rejects it for that instead and this case would never reach the
    # missing-directory check it exists to exercise.
    status = fake_status(tmp, codes, workers=[dirs[0], tmp / "no_such_worker"])
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", [dirs[0], tmp / "no_such_worker"],
               tmp / "merged", status, report)
    assert cp.returncode == 3, "a missing worker directory was merged"
    rep = json.loads(report.read_text())
    assert any("is not a directory" in p for p in rep["problems"]), rep["problems"]
    assert any(p.startswith("lost:") for p in rep["problems"]), rep["problems"]


def case_output_root_matches_withoutextension(tmp: Path) -> None:
    """output_root reproduces FileName::withoutExtension, dots in directories included."""
    # src/filename.cpp:272-276 is substr(0, rfind(".")) over the whole path.
    assert star_io.output_root("Movies/run.1/mov") == "Movies/run"
    assert star_io.output_root("Movies/a.tif") == "Movies/a"
    assert star_io.output_root("Movies/set.1/a.tif") == "Movies/set_1/a"
    assert star_io.output_root("Movies/plain") == "Movies/plain"
    # Two movies the binary would write to one file are therefore caught.
    rows = [("Movies/run.1/mov", 1, 0.0), ("Movies/run.2/other", 1, 1.4),
            ("Movies/c.tiff", 1, 2.8)]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, f"both write Movies/run.mrc (rc={cp.returncode})"
    assert "output-name collision" in cp.stderr, cp.stderr


def case_reserved_name_collision(tmp: Path) -> None:
    """A movie whose output collides with a fixed-name per-run artifact is refused."""
    for movie, needle in ((f"gain.tiff", "gain"),
                          ("corrected_micrographs.tiff", "corrected_micrographs")):
        star = tmp / "movies.star"
        build_star(star, [(movie, 1, 0.0), ("Movies/b.tiff", 1, 1.4)])
        cp = partition(star, 2, tmp / ("s_" + needle))
        assert cp.returncode == 3, f"{movie} accepted (rc={cp.returncode})"
        assert "reserved-name collision" in cp.stderr, cp.stderr
    build_star(tmp / "movies.star", [("Movies/gain.tiff", 1, 0.0),
                                     ("Movies/b.tiff", 1, 1.4)])
    assert partition(tmp / "movies.star", 2, tmp / "s_ok").returncode == 0


def case_short_row_refused(tmp: Path) -> None:
    """A row with fewer values than labels is refused, not silently shortened."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    text = star.read_text()
    text = text.replace("Movies/20170629_00021_frameImage.tiff 1 0.000000",
                        "Movies/20170629_00021_frameImage.tiff 1")
    star.write_text(text)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode != 0, "a short row was accepted"
    assert "fewer columns" in cp.stderr, cp.stderr
    # The two-label shape the C++ reader sometimes tolerates is refused too,
    # with the reason stated, rather than guessed at.
    star.write_text("""
data_movies

loop_
_rlnMicrographMovieName #1
_rlnOpticsGroup #2
Movies/a.tiff
Movies/b.tiff 1

""".lstrip("\n"))
    cp = partition(star, 1, tmp / "shards2")
    assert cp.returncode != 0, "the legacy two-column shape was accepted"
    assert "does not carry the EMDL type table" in cp.stderr, cp.stderr


def case_aggregate_name_shadowing(tmp: Path) -> None:
    """A per-movie output whose basename matches an aggregate is still a movie."""
    # Movies/gain.tiff writes Movies/gain.mrc. Matching the fixed-name artifact
    # list by basename alone would divert it into the per-worker stash and drop
    # it from the merged tree.
    rows = [("Movies/gain.tiff", 1, 0.0), ("Movies/run.tiff", 1, 1.4),
            ("Movies/logfile.tiff", 2, 2.8), ("Movies/ok.tiff", 2, 4.2)]
    star = tmp / "movies.star"
    build_star(star, rows)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0, "top-level names are fine " \
        "under Movies/; only the output root itself is reserved"
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]
    for name, _, _ in rows:
        root = star_io.output_root(name)
        assert (tmp / "merged" / (root + ".mrc")).exists(), \
            f"{root}.mrc was diverted instead of staged"
        assert not (tmp / "merged" / "_workers" / "w0" / (root + ".mrc")).exists()
        assert not (tmp / "merged" / "_workers" / "w1" / (root + ".mrc")).exists()


def allocation_masks():
    """Use only CPUs actually available to this required Linux test."""
    allocation = sorted(os.sched_getaffinity(0))
    if not allocation:
        raise RuntimeError("empty actual CPU allocation")
    selected = allocation[:4]
    groups = ([selected] if len(selected) == 1 else
              [selected[:len(selected)//2], selected[len(selected)//2:]])
    return allocation, groups, [",".join(map(str, group)) for group in groups]


def scheduling_require(ok, message):
    if not ok:
        raise AssertionError(message)


def case_per_worker_cpu_masks(tmp: Path) -> None:
    """Actual allocation masks work; unavailable wider arms remain explicit."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "r_bad",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--cpus", "0-1;2-3;4-5"])
    scheduling_require(cp.returncode == 2 and "3 masks for 2 worker" in cp.stderr, cp.stderr)
    if shutil.which("taskset") is None:
        cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star,
                  "--out", tmp / "r_no_taskset", "--binary", FAKE, "--workers", "2",
                  "--no-witness", "--cpus", "0-1;2-3"])
        scheduling_require(cp.returncode == 2 and "needs taskset" in cp.stderr, cp.stderr)
        print("      UNAVAILABLE Linux pinning success: taskset absent; refusal verified")
        return
    allocation, groups, masks = allocation_masks()
    if len(allocation) < 4:
        print(f"      UNAVAILABLE four-CPU success: actual allocation {allocation}; "
              f"testing {len(groups)} worker(s) on {sum(map(len, groups))} available CPU(s)")
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "r_per",
              "--binary", FAKE, "--workers", str(len(groups)), "--no-witness",
              "--cpus", ";".join(masks)])
    scheduling_require(cp.returncode == 0, cp.stdout + cp.stderr)
    status = json.loads((tmp / "r_per" / "status.json").read_text())
    scheduling_require(status["cpu_masks"] == masks, status["cpu_masks"])
    for k, mask in enumerate(masks):
        cmd = json.loads((tmp / "r_per" / f"w{k}" / "command.json").read_text())
        scheduling_require(cmd["cpu_mask"] == mask, cmd)
        scheduling_require(cmd["command"][:3] == ["taskset", "-c", mask], cmd["command"])
    if len(groups) == 1:
        print("      UNAVAILABLE two-worker disjoint success: only one CPU; one-worker pinning verified")
    shared = ",".join(map(str, allocation[:4]))
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "r_one",
              "--binary", FAKE, "--workers", "2", "--no-witness", "--cpus", shared])
    scheduling_require(cp.returncode == 0, cp.stdout + cp.stderr)
    one = json.loads((tmp / "r_one" / "status.json").read_text())
    scheduling_require(one["cpu_masks"] == [shared, shared], one["cpu_masks"])
    scheduling_require(one["cpu_masks_disjoint"] is False, one)

def case_phase_timeline_recorded(tmp: Path) -> None:
    """Per-worker setup / produce / tail is recorded and partitions the wall.

    Worker wall alone cannot distinguish a worker that spent a second in CUDA
    setup before its first movie from one that was slow on every movie. The
    phase split is what separates them, and it is the quantity a scaling study
    reads, so it has to be present and self-consistent rather than plausible.

    fake_worker is given an uneven per-movie sleep so the phases have real
    width: a timeline that is all zeros would satisfy a weaker assertion.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "ph",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--product-interval", "0.01",
              "--worker-extra=--fake_sleep_per_movie 0.05",
              "--worker-extra=--fake_sleep_per_movie 0.05"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    st = json.loads((tmp / "ph" / "status.json").read_text())

    total_products = 0
    for w in st["workers"]:
        ph = w["phases"]
        assert ph["n_products"] > 0, f"no products observed for w{w['index']}: {ph}"
        total_products += ph["n_products"]
        for key in ("setup_seconds", "produce_seconds", "tail_seconds"):
            assert ph[key] is not None and ph[key] >= 0, (key, ph)
        # the three phases must partition the worker wall, not merely coexist
        s = ph["setup_seconds"] + ph["produce_seconds"] + ph["tail_seconds"]
        assert abs(s - w["wall_seconds"]) < 0.05, (s, w["wall_seconds"], ph)
        # the sleep must be visible, or the timeline is not resolving anything
        assert ph["produce_seconds"] > 0.0, ph
        assert len(ph["product_offsets"]) == ph["n_products"], ph
        assert ph["product_offsets"] == sorted(ph["product_offsets"]), ph

    assert total_products == len(DEFAULT_ROWS), (total_products, len(DEFAULT_ROWS))

    roll = st["phase_rollup"]
    for key in ("max_setup_seconds", "max_tail_seconds", "first_product_spread"):
        assert roll[key] is not None and roll[key] >= 0, (key, roll)

    # Negative control: the sampler must be driven by the manifest, not by a
    # glob. The gain reference is an .mrc sitting in the same tree and is not a
    # product; if it were counted, n_products would exceed the shard size.
    for k, w in enumerate(st["workers"]):
        shard = json.loads((tmp / "ph" / "shards" / "shard_manifest.json").read_text())
        expect = len(shard["shards"][k]["output_roots"])
        assert w["phases"]["n_products"] == expect, (k, w["phases"]["n_products"], expect)


def case_completed_image_marker_not_mrc_creation(tmp: Path) -> None:
    """Actual open MRC write must not end production before the STAR marker."""
    import inspect
    import run_multi_gpu
    from process_ownership import ProcessTable
    source = inspect.getsource(run_multi_gpu.ProductSampler)
    scheduling_require(source.count('r + ".star"') + source.count('r + ".mrc"') == 1, "completion marker source anchor changed")
    old = source.replace('r + ".star"', 'r + ".mrc"')
    old = old.replace('class ProductSampler(', 'class EarlyMrcSampler(', 1)
    namespace = dict(vars(run_multi_gpu))
    exec(compile(old, "powered-predecessor-MRC-sampler", "exec"), namespace)
    candidate = run_multi_gpu.ProductSampler(.005)
    predecessor = namespace["EarlyMrcSampler"](.005)
    output = tmp / "worker"; output.mkdir()
    for sampler in (candidate, predecessor):
        sampler.watch(0, output, ["movie"]);sampler.start()
    script = tmp / "delayed_image_write.py"
    script.write_text('''import json,os,time,sys
from pathlib import Path
root=Path(sys.argv[1])
with (root/'movie.mrc').open('w') as image:
 image.write('partial payload');image.flush()
 (root/'image-open.ready').write_text(str(os.getpid()))
 deadline=time.monotonic()+5
 while not (root/'finish-image').exists():
  if time.monotonic()>deadline:raise RuntimeError('image-close handshake timed out')
  time.sleep(.005)
 image.write(' completed payload')
closed=time.time()
(root/'movie.star').write_text('closed image completion marker\\n')
(root/'child-receipt.json').write_text(json.dumps({'pid':os.getpid(),'image_closed_s':closed}))
''')
    child = subprocess.Popen([PY, str(script), str(output)], start_new_session=True)
    def wait_for(predicate, label):
        deadline = time.monotonic()+5
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError("phase marker handshake timed out: "+label)
            time.sleep(.005)
    identity = ProcessTable().read(child.pid)
    try:
        wait_for(lambda:(output/'image-open.ready').exists(), "MRC open")
        identity = ProcessTable().read(child.pid)
        scheduling_require(identity is not None and child.poll() is None, "actual writer identity unavailable")
        wait_for(lambda:"movie" in predecessor.seen[0], "old MRC creation timestamp")
        scheduling_require(not candidate.expect[0][0][1].exists(), "open MRC creation falsely counted as completed output")
        scheduling_require("movie" not in candidate.seen[0], "open MRC creation falsely counted as completed output")
        scheduling_require(not (output/'movie.star').exists(), "premature STAR marker in actual delayed-write child")
        (output/'finish-image').touch()
        scheduling_require(child.wait(timeout=5) == 0, "actual delayed writer failed")
        wait_for(lambda:"movie" in candidate.seen[0], "STAR after image close")
        receipt = json.loads((output/'child-receipt.json').read_text())
        scheduling_require(receipt['pid']==child.pid, "writer receipt changed identity")
        scheduling_require(predecessor.seen[0]['movie'] < receipt['image_closed_s'] <= candidate.seen[0]['movie'], "marker observation does not bracket actual image close")
        print("      powered marker receipt "+json.dumps({'pid':child.pid,'birth':identity['start'],'MRC_creation_observed_s':predecessor.seen[0]['movie'],'image_closed_s':receipt['image_closed_s'],'STAR_marker_observed_s':candidate.seen[0]['movie'],'scope':'actual delayed open-image child; no native GPU/timing claim'}))
    finally:
        (output/'finish-image').touch()
        for sampler in (candidate, predecessor):
            sampler.stop();sampler.join(timeout=5)
            if sampler.is_alive():raise RuntimeError("phase marker observer did not stop")
        if child.poll() is None:
            check = ProcessTable().read(child.pid)
            if identity is None:
                # The released handshake lets the bounded child finish naturally;
                # an unwitnessed numeric PID never authorizes a signal.
                child.wait(timeout=6)
            elif check is None:
                child.wait(timeout=5)  # disappeared original child; no numeric-PID signal
            elif check['start'] != identity['start']:
                raise RuntimeError("refusing cleanup without current writer PID/birth proof")
            else:
                child.terminate();child.wait(timeout=5)


def case_cpu_budget_gate(tmp: Path) -> None:
    """Disjoint witnessed actual budgets; resource refusals stay powered."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    def attempt(name, *extra, workers=2):
        return run([PY, TOOLS / "run_multi_gpu.py", "--star", star,
                    "--out", tmp / name, "--binary", FAKE, "--workers", str(workers),
                    "--no-witness", *extra])
    cp = attempt("b_nomask", "--cpu-budget", "4")
    scheduling_require(cp.returncode == 2 and "only means something with --cpus" in cp.stderr, cp.stderr)
    if shutil.which("taskset") is None:
        cp = attempt("b_nots", "--cpus", "0-1;2-3", "--cpu-budget", "4")
        scheduling_require(cp.returncode == 2 and "needs taskset" in cp.stderr, cp.stderr)
        print("      UNAVAILABLE Linux budget success: taskset absent; refusal verified")
        return
    allocation, groups, masks = allocation_masks()
    width = sum(map(len, groups)); shared = ",".join(map(str, allocation[:4]))
    cp = attempt("b_overlap", "--cpus", shared+";"+shared, "--cpu-budget", str(width))
    scheduling_require(cp.returncode == 2 and "masks overlap" in cp.stderr, cp.stderr)
    cp = attempt("b_wrong", "--cpus", ";".join(masks), "--cpu-budget", str(width+4), workers=len(groups))
    scheduling_require(cp.returncode == 2 and f"masks cover {width} cpu" in cp.stderr, cp.stderr)
    outside = max(allocation)+1
    cp = attempt("b_outside", "--cpus", f"{allocation[0]};{outside}", "--cpu-budget", "2")
    scheduling_require(cp.returncode == 2 and "outside this process" in cp.stderr, cp.stderr)
    if len(allocation) < 4:
        print(f"      UNAVAILABLE four-CPU budget success: allocation {allocation}; "
              f"testing actual {width}-CPU/{len(groups)}-worker partition, all refusals retained")
    cp = attempt("b_ok", "--cpus", ";".join(masks), "--cpu-budget", str(width), workers=len(groups))
    scheduling_require(cp.returncode == 0, cp.stdout + cp.stderr)
    st = json.loads((tmp / "b_ok" / "status.json").read_text())
    scheduling_require(st["cpu_masks_disjoint"] is True and st["cpu_budget_covered"] == width, st)
    scheduling_require(st["verdict"] == "PASS", st)
    import run_multi_gpu
    for k, (mask, group) in enumerate(zip(masks, groups)):
        aff = st["workers"][k]["cpu_affinity"]
        scheduling_require(aff["verdict"] == "MATCH", aff)
        scheduling_require(run_multi_gpu.parse_cpu_list(aff["witnessed_at_launch"]) == set(group), aff)
        cmd = json.loads((tmp / "b_ok" / f"w{k}" / "command.json").read_text())
        scheduling_require(cmd["omp"]["OMP_NUM_THREADS"] == str(len(group)), cmd["omp"])
        scheduling_require(cmd["cpu_mask_width"] == len(group), cmd)

def case_worker_joint_report_suppressed(tmp: Path) -> None:
    """Workers get --skip_report_pdf by default, once, and only when wanted.

    Their joint reports are staged under _workers/wK/ and never published, so
    building them only lengthens the slowest worker's tail; --skip_logfile alone
    still runs Ghostscript for the header pages. The flag must reach each worker
    exactly once -- IOParser consumes one and reports a second as an
    unrecognised argument -- and must stay off the aggregate, which refuses it.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)

    def worker_cmd(out: Path, k: int) -> list:
        return json.loads((out / f"w{k}" / "command.json").read_text())["command"]

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "jr_default",
              "--binary", FAKE, "--workers", "2", "--no-witness"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    for k in range(2):
        cmd = worker_cmd(tmp / "jr_default", k)
        assert cmd.count("--skip_report_pdf") == 1, k
        assert "--skip_logfile" not in cmd, k
        assert not (tmp / "jr_default" / f"w{k}" / "logfile.pdf").exists(), k

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "jr_keep",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--worker-joint-report"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    for k in range(2):
        assert "--skip_report_pdf" not in worker_cmd(tmp / "jr_keep", k), k
        assert (tmp / "jr_keep" / f"w{k}" / "logfile.pdf").exists(), k

    # A user who passes it explicitly must not get it twice, in either position.
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "jr_shared",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--", "--skip_report_pdf"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    for k in range(2):
        assert worker_cmd(tmp / "jr_shared", k).count("--skip_report_pdf") == 1, k

    # Naming it for one worker hands the launcher's management of it to the
    # caller for all of them, rather than giving that worker the flag twice.
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "jr_per",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--worker-extra=--skip_report_pdf", "--worker-extra=--j 2"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert worker_cmd(tmp / "jr_per", 0).count("--skip_report_pdf") == 1
    assert "--skip_report_pdf" not in worker_cmd(tmp / "jr_per", 1)


def case_per_worker_args_and_cpu_accounting(tmp: Path) -> None:
    """Per-worker arguments reach only their worker, and CPU time is reported.

    A single shared --j gives every worker the same thread count however wide
    its mask is, which is wrong as soon as the budget is partitioned unevenly.
    Accounting matters for the same reason: without cpu_seconds_total a run
    cannot say whether the budget was used, so a flat scaling curve and an idle
    machine look identical.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "x_count",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--worker-extra", "--j 2"])
    assert cp.returncode == 2 and "1 --worker-extra value(s) for 2" in cp.stderr, cp.stderr

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "x_owned",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--worker-extra", "--j 2", "--worker-extra", "--o /tmp/elsewhere"])
    assert cp.returncode == 2 and "--o" in cp.stderr, cp.stderr

    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "x_ok",
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--worker-extra", "--j 2", "--worker-extra", "--j 6",
              "--", "--j", "8"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    for k, want in enumerate(["2", "6"]):
        cmd = json.loads((tmp / "x_ok" / f"w{k}" / "command.json").read_text())["command"]
        # shared --j 8 first, per-worker override last: IOParser takes the last
        assert cmd[-2:] == ["--j", want], cmd
        assert cmd.count("--j") == 2, cmd

    # A per-worker value with no space needs the '=' form. argparse treats a
    # '-'-prefixed token as an option unless it contains a space, so '--j 2'
    # survives as a separate token by accident and a bare flag does not.
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "x_bare",
              "--binary", FAKE, "--workers", "1", "--no-witness",
              "--worker-extra", "--fake_marker"])
    assert cp.returncode == 2 and "usage:" in (cp.stderr + cp.stdout), cp.stderr
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "x_eq",
              "--binary", FAKE, "--workers", "1", "--no-witness",
              "--worker-extra=--fake_marker"])
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert json.loads((tmp / "x_eq" / "w0" / "command.json").read_text()
                      )["command"][-1] == "--fake_marker"

    st = json.loads((tmp / "x_ok" / "status.json").read_text())
    assert st["cpu_seconds_total"] is not None and st["cpu_seconds_total"] > 0, st
    assert st["mean_cores_busy"] is not None, st
    for w in st["workers"]:
        assert "cpu_seconds_sampled" in w and "mean_threads_running" in w, w


def case_sampler_lifecycle(tmp: Path) -> None:
    """The device sampler can be started, stopped and joined without raising.

    threading.Thread defines a private _stop(), and join() calls it through
    _wait_for_tstate_lock() once the thread has finished. An Event attribute
    named _stop shadows it, so every join() after the workers ran raised
    "'Event' object is not callable" -- aborting the launcher *after* the whole
    dataset had been processed, and leaving no status.json. No CPU case reached
    this path, because the sampler only runs when --devices is given.
    """
    sys.path.insert(0, str(TOOLS))
    import gpu_witness
    import run_multi_gpu

    calls = {"n": 0}

    def fake_compute_apps():
        calls["n"] += 1
        return [{"pid": "1", "gpu_uuid": "GPU-aaaa", "used_gpu_memory": "1 MiB"}]

    # Assert the invariant directly, not only through join(). CPython 3.12's
    # _wait_for_tstate_lock() calls self._stop(); 3.14's does not, so exercising
    # join() alone catches this on the validation host and silently misses it on
    # a newer interpreter.
    import inspect as _inspect
    import threading as _threading
    threads = [c for _, c in _inspect.getmembers(run_multi_gpu, _inspect.isclass)
               if issubclass(c, _threading.Thread) and c is not _threading.Thread
               and c.__module__ == run_multi_gpu.__name__]
    assert threads, "no Thread subclass found in run_multi_gpu"
    for cls in threads:
        probe = cls(0.01)
        assert not isinstance(getattr(probe, "_stop", None), _threading.Event), (
            f"{cls.__name__} shadows threading.Thread._stop with an Event; join() "
            "raises \"'Event' object is not callable\" on CPython 3.12")
    # Every Thread subclass in the module, not just the one that had the bug: a
    # later sampler would otherwise reintroduce it uncovered. Asserted
    # structurally rather than through join(), because CPython 3.12's
    # _wait_for_tstate_lock() calls self._stop() and 3.13's does not -- so
    # exercising join() alone catches this on the validation host and silently
    # misses it on a newer interpreter. Absent is fine; an Event in its place is
    # the defect, on every version.

    real = gpu_witness.compute_apps
    gpu_witness.compute_apps = fake_compute_apps
    try:
        s = run_multi_gpu.Sampler(0.01)
        s.start()
        deadline = time.time() + 5
        while calls["n"] < 2 and time.time() < deadline:
            time.sleep(0.01)
        s.stop()
        s.join(timeout=5)          # the call that used to raise
        assert not s.is_alive(), "sampler did not stop"
        assert calls["n"] >= 2, f"sampler only polled {calls['n']} time(s)"
        assert s.errors == [], s.errors
        obs = s.observations()
        assert obs and obs[0]["gpu_uuid"] == "GPU-aaaa", obs
        # joining a second time, and after the thread is long dead, must also work
        s.join(timeout=5)
    finally:
        gpu_witness.compute_apps = real

    # a sampler whose backend fails records the error and stops, rather than
    # leaving the launcher to treat an empty sample set as a clean witness
    def boom():
        raise gpu_witness.WitnessError("nvidia-smi exploded")

    gpu_witness.compute_apps = boom
    try:
        s2 = run_multi_gpu.Sampler(0.01)
        s2.start()
        s2.join(timeout=5)
        assert not s2.is_alive()
        assert s2.errors and "exploded" in s2.errors[0], s2.errors
        assert s2.observations() == []
    finally:
        gpu_witness.compute_apps = real




def _tree(base: Path, roots: list[str], failing: set[str]) -> None:
    for r in roots:
        for suffix in (".mrc", ".star"):
            f = base / (r + suffix)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("FAILME" if (r in failing and suffix == ".mrc") else "ok")



def case_absolute_movie_roots_attributed(tmp: Path) -> None:
    """Absolute movie names are matched where the runner actually writes them.

    getOutputFileNames is `fn_out + fn_root`, so an absolute name lands at
    <out>//abs/path.mrc, i.e. worker-relative `abs/path.mrc`. Matching against
    the unnormalized absolute root attributes nothing and reports every product
    lost even though the runner wrote it.
    """
    assert star_io.worker_relative_root(star_io.output_root("/data/Movies/a.tiff")) \
        == "data/Movies/a"

    rows = [("/data/Movies/m1.tiff", 1, 0.0), ("/data/Movies/m2.tiff", 2, 1.4),
            ("/data/Movies/m3.tiff", 1, 2.8), ("/data/Movies/m4.tiff", 2, 4.2)]
    star = tmp / "movies.star"
    build_star(star, rows)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0, "absolute names were refused"

    man = json.loads((shards / "shard_manifest.json").read_text())
    dirs = []
    for k, s in enumerate(man["shards"]):
        wdir = tmp / f"w{k}"
        dirs.append(wdir)
        for movie in s["movies"]:
            rel = star_io.worker_relative_root(star_io.output_root(movie))
            for suffix in (".mrc", ".star", "_shifts.eps"):
                f = wdir / (rel + suffix)
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("x")
    status = fake_status(tmp, [0, 0])
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads(report.read_text())
    assert rep["verdict"] == "PASS", rep["problems"]
    assert rep["n_files_staged"] == 12, rep
    for movie, _, _ in rows:
        rel = star_io.worker_relative_root(star_io.output_root(movie))
        assert (tmp / "merged" / (rel + ".mrc")).exists(), rel

    # completeness still fails closed when one absolute-rooted movie is absent
    (dirs[0] / (star_io.worker_relative_root(
        star_io.output_root(man["shards"][0]["movies"][0])) + ".mrc")).unlink()
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged2", status,
               tmp / "report2.json")
    assert cp.returncode == 3, "a missing absolute-rooted product was not reported lost"
    rep2 = json.loads((tmp / "report2.json").read_text())
    assert any(p.startswith("lost:") for p in rep2["problems"]), rep2["problems"]


def case_devices_with_no_witness_refused(tmp: Path) -> None:
    """A real GPU launch cannot opt out of the device witness and still PASS."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", tmp / "r",
              "--binary", FAKE, "--devices", "0,1", "--no-witness"])
    assert cp.returncode == 2, f"--devices with --no-witness accepted (rc={cp.returncode})"
    assert "certifying a device claim nothing" in cp.stderr, cp.stderr
    # The rejection must happen before any device is selected, so it also holds
    # on a host with no GPU at all.
    assert "nvidia-smi" not in cp.stderr, cp.stderr


def case_failed_staging_never_reprocesses(tmp: Path) -> None:
    """A failed merge must not hand an incomplete tree to --only_do_unfinished.

    PR55's shell merge resolved its destination relative to each worker
    directory it had cd'd into, so the copies failed while `find` still exited
    zero; the following --only_do_unfinished pass then saw an empty tree and
    silently reprocessed the entire collection, presenting a from-scratch rerun
    as a merge of the worker results. Nothing here chdirs, but the guarantee
    that matters is that the aggregate step cannot run at all once staging has
    failed -- so it is asserted rather than assumed.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    lost = DEFAULT_ROWS[0][0]
    dirs, codes = run_workers(tmp, shards, 2, per_worker={0: ["--fake_skip", lost]})
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_note=aggregate-should-not-have-run"])
    assert cp.returncode == 3, f"incomplete staging was merged (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert rep["aggregate_star"] == "not attempted: staging failed", rep["aggregate_star"]
    assert any(p.startswith("lost:") for p in rep["problems"]), rep["problems"]
    assert not (tmp / "merged" / "note.txt").exists(), \
        "the aggregate binary ran despite staging having failed"
    assert not (tmp / "merged" / "corrected_micrographs.star").exists(), \
        "an aggregate STAR was published from an incomplete tree"

    # positive control: with the movie present, the aggregate does run
    dirs2, codes2 = run_workers(tmp, shards, 2)
    cp = merge(shards / "shard_manifest.json", dirs2, tmp / "merged_ok",
               fake_status(tmp, codes2, name="status_ok.json"), tmp / "report_ok.json",
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_note=ran"])
    assert cp.returncode == 0, cp.stderr
    assert (tmp / "merged_ok" / "note.txt").read_text().strip() == "ran"


def case_merge_out_is_resolved(tmp: Path) -> None:
    """A relative --out resolves to the caller's cwd, not somewhere else."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    workdir = tmp / "cwd"
    workdir.mkdir()
    cp = subprocess.run(
        [str(PY), str(TOOLS / "merge_workers.py"),
         "--manifest", str(shards / "shard_manifest.json"),
         "--workers", *[str(d) for d in dirs],
         "--status", str(status), "--out", "relative_merged",
         "--report", str(tmp / "rel_report.json")],
        capture_output=True, text=True, cwd=workdir)
    assert cp.returncode == 0, cp.stderr
    rep = json.loads((tmp / "rel_report.json").read_text())
    assert rep["verdict"] == "PASS", rep["problems"]
    assert Path(rep["merged_into"]).is_absolute(), rep["merged_into"]
    assert (workdir / "relative_merged").is_dir(), "merged tree is not under the cwd"
    for name, _, _ in DEFAULT_ROWS:
        root = star_io.worker_relative_root(star_io.output_root(name))
        assert (workdir / "relative_merged" / (root + ".mrc")).exists(), root



def case_normalized_root_collision_refused(tmp: Path) -> None:
    """'/a/x.tif' and 'a/x.tif' collide once canonicalized, and are refused."""
    assert star_io.worker_relative_root(star_io.output_root("/a/x.tif")) == "a/x"
    assert star_io.worker_relative_root(star_io.output_root("a/x.tif")) == "a/x"

    rows = [("/a/x.tif", 1, 0.0), ("a/x.tif", 1, 1.4), ("Movies/c.tiff", 1, 2.8)]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, (
        "two movies that both write a/x.* beneath the worker directory were "
        f"accepted (rc={cp.returncode})")
    assert "output-name collision" in cp.stderr, cp.stderr

    # the decoration check must use the same canonical roots
    rows = [("/a/x.tif", 1, 0.0), ("a/x_PS.tif", 1, 1.4), ("Movies/c.tiff", 1, 2.8)]
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards_dec")
    assert cp.returncode == 3, f"decoration collision missed (rc={cp.returncode})"
    assert "decorated-output collision" in cp.stderr, cp.stderr

    # positive control
    build_star(star, [("/a/x.tif", 1, 0.0), ("b/x.tif", 1, 1.4),
                      ("Movies/c.tiff", 1, 2.8)])
    assert partition(star, 2, tmp / "shards_ok").returncode == 0

    # the manifest must publish the canonical roots the merger will use
    man = json.loads((tmp / "shards_ok" / "shard_manifest.json").read_text())
    assert "a/x" in man["canonical_output_roots"], man["canonical_output_roots"]
    assert not any(r.startswith("/") for r in man["canonical_output_roots"]), man


def case_duplicate_coverage_and_zero_pairs_rejected(tmp: Path) -> None:
    """One product pair may not satisfy two movies, and zero pairs never pass."""
    # merge: a hand-built manifest whose roots collide after normalization
    man = tmp / "dup_manifest.json"
    man.write_text(json.dumps({
        "canonical_movies": ["/a/x.tif", "a/x.tif"],
        "canonical_output_roots": ["a/x", "a/x"],
        "shards": [{"index": 0, "movies": ["/a/x.tif", "a/x.tif"],
                    "output_roots": ["a/x", "a/x"], "n_movies": 2}]}))
    w = tmp / "w0"
    (w / "a").mkdir(parents=True)
    (w / "a" / "x.mrc").write_text("one")
    (w / "a" / "x.star").write_text("one")
    report = tmp / "dup_report.json"
    cp = merge(man, [w], tmp / "merged",
               fake_status(tmp, [0], manifest=man, workers=[w]), report)
    assert cp.returncode == 3, f"one pair satisfied two movies (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any("duplicate coverage" in p for p in rep["problems"]), rep["problems"]

    # merge: an empty manifest is refused rather than trivially passing
    empty = tmp / "empty_manifest.json"
    empty.write_text(json.dumps({"canonical_movies": [], "canonical_output_roots": [],
                                 "shards": []}))
    cp = merge(empty, [w], tmp / "merged_empty",
               fake_status(tmp, [0], name="status_empty.json",
                           manifest=empty, workers=[w]))
    assert cp.returncode == 2 and "nothing to verify" in cp.stderr, cp.stderr

    # The two compare24 assertions that stood here are dropped with the tool;
    # see the module docstring. The merge-side guards above are the ones that
    # protect the products, and they are unchanged.



def case_interior_double_slash_is_the_same_product(tmp: Path) -> None:
    """'Movies//a' and 'Movies/a' are one file on disk, so they must collide.

    worker_relative_root originally only stripped leading slashes, while every
    consumer hands the value to pathlib, which also collapses interior runs.
    The two domains disagreeing reproduced both review findings through a
    different spelling: preflight passed the pair, the merge's duplicate guard
    compared distinct strings, and compare24 counted one product pair twice.
    """
    assert star_io.worker_relative_root("Movies//a") == "Movies/a"
    assert star_io.worker_relative_root("///a/x") == "a/x"
    assert star_io.worker_relative_root("a/") == "a/", "a trailing slash names a " \
        "different file and must be preserved"

    rows = [("Movies//a.tif", 1, 0.0), ("Movies/a.tif", 1, 1.4),
            ("Movies/c.tiff", 1, 2.8)]
    star = tmp / "movies.star"
    build_star(star, rows)
    cp = partition(star, 2, tmp / "shards")
    assert cp.returncode == 3, f"'Movies//a' and 'Movies/a' accepted (rc={cp.returncode})"
    assert "output-name collision" in cp.stderr, cp.stderr

    # the merge must catch it too, from a manifest it did not produce
    man = tmp / "man.json"
    man.write_text(json.dumps({
        "canonical_movies": ["Movies//a.tif", "Movies/a.tif"],
        "canonical_output_roots": ["Movies/a", "Movies/a"],
        "shards": [{"index": 0, "movies": ["Movies//a.tif"], "n_movies": 1},
                   {"index": 1, "movies": ["Movies/a.tif"], "n_movies": 1}]}))
    w0, w1 = tmp / "w0", tmp / "w1"
    (w0 / "Movies").mkdir(parents=True)
    (w0 / "Movies" / "a.mrc").write_text("one")
    (w0 / "Movies" / "a.star").write_text("one")
    w1.mkdir()
    report = tmp / "rep.json"
    cp = merge(man, [w0, w1], tmp / "merged",
               fake_status(tmp, [0, 0], manifest=man, workers=[w0, w1]), report)
    assert cp.returncode == 3, f"one pair satisfied two movies (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any("duplicate coverage" in p for p in rep["problems"]), rep["problems"]
    # and it must not invent misroutes on top of the true finding
    assert not any(p.startswith("misrouted:") for p in rep["problems"]), \
        f"phantom misroute reported alongside the real duplicate: {rep['problems']}"



def case_stale_status_is_refused(tmp: Path) -> None:
    """A launcher status may only be believed about the run it describes.

    Nothing else in the merge checks that --status belongs to this run, so a
    status left over from -- or copied out of -- a passing run supplies clean
    exit codes for workers that actually failed, and the merge reports PASS
    having never seen the current run's result.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)

    # Two runs with genuinely separate trees. run_workers() names its
    # directories w0..wN under the base it is given, so sharing one base
    # would make both runs write the same directories and the "other run"
    # in this case would not be another run at all.
    a_root, b_root = tmp / "A", tmp / "B"
    a_root.mkdir()
    b_root.mkdir()

    # run A: healthy
    shards_a = a_root / "shards"
    assert partition(star, 2, shards_a).returncode == 0
    dirs_a, codes_a = run_workers(a_root, shards_a, 2)
    good = fake_status(a_root, codes_a, name="status_a.json",
                       manifest=shards_a / "shard_manifest.json", workers=dirs_a)

    # positive control: the matching status merges cleanly, so the refusals
    # below cannot be a merge that rejects everything.
    rep_ok = tmp / "report_ok.json"
    assert merge(shards_a / "shard_manifest.json", dirs_a, tmp / "merged_ok",
                 good, rep_ok).returncode == 0
    assert json.loads(rep_ok.read_text())["verdict"] == "PASS"

    # run B: worker 0 exits non-zero. Its own status records that.
    shards_b = b_root / "shards"
    assert partition(star, 2, shards_b).returncode == 0
    dirs_b, codes_b = run_workers(b_root, shards_b, 2,
                                  per_worker={0: ["--fake_fail_rc", "9"]})
    assert codes_b[0] == 9, codes_b
    own = fake_status(b_root, codes_b, verdict="FAIL", name="status_b.json",
                      manifest=shards_b / "shard_manifest.json", workers=dirs_b)
    rep_own = tmp / "report_own.json"
    assert merge(shards_b / "shard_manifest.json", dirs_b, tmp / "merged_own",
                 own, rep_own).returncode == 3, "run B's own status must fail the merge"

    # the hazard: run A's passing status handed to run B's merge
    cp = merge(shards_b / "shard_manifest.json", dirs_b, tmp / "merged_stale", good,
               tmp / "report_stale.json")
    assert cp.returncode == 2, \
        f"a status from another run was accepted (rc={cp.returncode})"
    assert "manifest" in cp.stderr, cp.stderr

    # a status carrying no manifest at all is refused, not skipped
    bare = tmp / "bare.json"
    bare.write_text(json.dumps({"workers": [{"index": k, "returncode": 0}
                                            for k in range(2)], "verdict": "PASS"}))
    cp = merge(shards_b / "shard_manifest.json", dirs_b, tmp / "merged_bare", bare)
    assert cp.returncode == 2 and "records no manifest" in cp.stderr, cp.stderr

    # a status naming this manifest but another run's worker directories
    crossed = fake_status(b_root, [0, 0], name="status_crossed.json",
                          manifest=shards_b / "shard_manifest.json", workers=dirs_a)
    cp = merge(shards_b / "shard_manifest.json", dirs_b, tmp / "merged_crossed", crossed)
    assert cp.returncode == 2 and "worker directory" in cp.stderr, cp.stderr

    # A copy of this manifest at another path: the digest matches and the
    # worker logs are this run's, so the path check is the only thing that can
    # reject it. Without a case like this the digest and worker-log checks would
    # cover for it and its own mutation would survive.
    twin = b_root / "manifest_copy.json"
    twin.write_bytes((shards_b / "shard_manifest.json").read_bytes())
    twinned = fake_status(b_root, [0, 0], name="status_twin.json",
                          manifest=twin, workers=dirs_b)
    cp = merge(shards_b / "shard_manifest.json", dirs_b, tmp / "merged_twin", twinned)
    assert cp.returncode == 2 and "describes manifest" in cp.stderr, cp.stderr

    # a manifest edited after the run is refused by digest
    edited = shards_b / "shard_manifest.json"
    body = json.loads(edited.read_text())
    body["note"] = "tampered"
    edited.write_text(json.dumps(body))
    cp = merge(edited, dirs_b, tmp / "merged_tampered", own)
    assert cp.returncode == 2 and "has changed since" in cp.stderr, cp.stderr


def case_duplicate_movie_name_refused(tmp: Path) -> None:
    """A movie named twice is not a movie processed twice.

    canonical_movies and each shard are keyed by movie name into the owner map,
    so a repeated name collapses to one entry while n_movies_expected still
    counts it twice. One product pair then satisfies both and the merge reports
    PASS on half the coverage. The cross-shard spelling is caught by
    attribution; the same-shard spelling is invisible without an explicit check.
    """
    def one_pair(w: Path) -> None:
        (w / "Movies").mkdir(parents=True, exist_ok=True)
        (w / "Movies" / "a.mrc").write_text("one")
        (w / "Movies" / "a.star").write_text("one")

    # same shard: the spelling that used to pass
    man = tmp / "same_shard.json"
    man.write_text(json.dumps({
        "canonical_movies": ["Movies/a.tif", "Movies/a.tif"],
        "canonical_output_roots": ["Movies/a", "Movies/a"],
        "shards": [{"index": 0, "movies": ["Movies/a.tif", "Movies/a.tif"],
                    "n_movies": 2}]}))
    w = tmp / "w0"
    w.mkdir()
    one_pair(w)
    cp = merge(man, [w], tmp / "merged_same",
               fake_status(tmp, [0], manifest=man, workers=[w]))
    assert cp.returncode == 2, \
        f"one movie satisfied two expected movies (rc={cp.returncode})"
    assert "same movie more than once" in cp.stderr, cp.stderr

    # across shards: also refused, and for the same reason rather than by luck
    man2 = tmp / "cross_shard.json"
    man2.write_text(json.dumps({
        "canonical_movies": ["Movies/a.tif", "Movies/a.tif"],
        "canonical_output_roots": ["Movies/a", "Movies/a"],
        "shards": [{"index": 0, "movies": ["Movies/a.tif"], "n_movies": 1},
                   {"index": 1, "movies": ["Movies/a.tif"], "n_movies": 1}]}))
    w1 = tmp / "w1"
    w1.mkdir()
    cp = merge(man2, [w, w1], tmp / "merged_cross",
               fake_status(tmp, [0, 0], name="s2.json", manifest=man2, workers=[w, w1]))
    assert cp.returncode == 2 and "same movie more than once" in cp.stderr, cp.stderr

    # A shard that names a movie twice while the canonical list does not: the
    # canonical check cannot see this, so the per-shard check is its only
    # detector. Without this the per-shard mutation survives behind the
    # canonical one.
    man_shard = tmp / "shard_only_dupe.json"
    man_shard.write_text(json.dumps({
        "canonical_movies": ["Movies/a.tif", "Movies/b.tif"],
        "canonical_output_roots": ["Movies/a", "Movies/b"],
        "shards": [{"index": 0, "movies": ["Movies/a.tif", "Movies/a.tif",
                                           "Movies/b.tif"], "n_movies": 3}]}))
    (w / "Movies" / "b.mrc").write_text("two")
    (w / "Movies" / "b.star").write_text("two")
    cp = merge(man_shard, [w], tmp / "merged_shard_dupe",
               fake_status(tmp, [0], name="s4.json", manifest=man_shard, workers=[w]))
    assert cp.returncode == 2, \
        f"a shard naming one movie twice was accepted (rc={cp.returncode})"
    assert "same movie more than once" in cp.stderr, cp.stderr

    # positive control: distinct names over the same shape merge cleanly, so the
    # refusals above are about the duplication and not about the fixture.
    man3 = tmp / "distinct.json"
    man3.write_text(json.dumps({
        "canonical_movies": ["Movies/a.tif", "Movies/b.tif"],
        "canonical_output_roots": ["Movies/a", "Movies/b"],
        "shards": [{"index": 0, "movies": ["Movies/a.tif", "Movies/b.tif"],
                    "n_movies": 2}]}))
    (w / "Movies" / "b.mrc").write_text("two")
    (w / "Movies" / "b.star").write_text("two")
    rep = tmp / "rep_ok.json"
    cp = merge(man3, [w], tmp / "merged_distinct",
               fake_status(tmp, [0], name="s3.json", manifest=man3, workers=[w]), rep)
    assert cp.returncode == 0, cp.stderr
    assert json.loads(rep.read_text())["n_movies_expected"] == 2


def case_worker_args_may_not_override_launcher_options(tmp: Path) -> None:
    """--i, --o and --gpu belong to the launcher and cannot be overridden.

    The launcher appends worker arguments after its own, and IOParser::getOption
    returns the last occurrence (src/args.cpp), so a copied command line
    carrying --o sends every worker into one shared directory -- the collision
    distinct worker directories exist to prevent -- while the children still
    exit zero and the launcher still writes verdict PASS.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    for clash in (["--o", str(tmp / "shared")], ["--i", str(star)], ["--gpu", "0"]):
        out = tmp / ("run_" + clash[0].strip("-"))
        cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", out,
                  "--binary", FAKE, "--workers", "2", "--no-witness", "--",
                  "--use_own"] + clash)
        assert cp.returncode == 2, \
            f"{clash[0]} in worker arguments was accepted (rc={cp.returncode})"
        assert clash[0] in cp.stderr and "launcher" in cp.stderr, cp.stderr
        assert not (out / "w0").exists(), "workers started before the refusal"

    # positive control: the same command without the clash runs and passes, so
    # the refusals are about the option and not about the launcher being broken.
    out = tmp / "run_ok"
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", out,
              "--binary", FAKE, "--workers", "2", "--no-witness", "--", "--use_own"])
    assert cp.returncode == 0, cp.stderr
    assert json.loads((out / "status.json").read_text())["verdict"] == "PASS"


def case_aggregate_may_not_rewrite_staged_products(tmp: Path) -> None:
    """The aggregate pass regenerates the dataset STAR, not the movie products.

    --aggregate-with is a full --only_do_unfinished run, and isMovieComplete is
    option-dependent -- do_dose_weighting/save_noDW, even_odd_split,
    grouping_for_ps, and since PR110 the per-movie expected frame count. If
    --aggregate-args does not match what the workers ran, a movie the merge just
    certified is judged incomplete and reprocessed on top of the staged product,
    and the report then describes bytes the workers never wrote.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    before = {str(f.relative_to(d)): sha256_of(f) for d in dirs for f in d.rglob("*")
              if f.is_file()}
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_reprocess"])
    assert cp.returncode == 3, \
        ("the aggregate pass rewrote staged products and still passed "
         f"(rc={cp.returncode})")
    rep = json.loads(report.read_text())
    assert any("rewrote" in p and "staged worker product" in p
               for p in rep["problems"]), rep["problems"]
    # every movie was rewritten (.mrc, .star and .log each), so the count must
    # say so rather than reporting a single incidental file
    assert any(f"rewrote {3 * len(DEFAULT_ROWS)} staged" in p
               for p in rep["problems"]), rep["problems"]
    # the products were hardlinks, so the workers' files changed too; the
    # report's staged digests must still describe what the workers wrote
    assert any("were hardlinks" in p for p in rep["problems"]), rep["problems"]
    for rel, sha in rep["staged_sha256"].items():
        assert sha == before[rel], f"{rel}: staged digest follows the rewrite"


def case_aggregate_same_byte_rewrite_detected(tmp: Path) -> None:
    """A rewrite with identical bytes is still a rewrite of a staged product.

    It means the aggregate judged the movie incomplete and reprocessed it. A
    content hash cannot see it; the stat key, through ctime, does.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_rewrite_same"])
    assert cp.returncode == 3, f"same-byte rewrite passed (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    n = 2 * len(DEFAULT_ROWS)
    assert any(f"rewrote {n} staged" in p and "(0 with different bytes" in p
               for p in rep["problems"]), rep["problems"]



def case_aggregate_may_not_add_per_movie_products(tmp: Path) -> None:
    """A per-movie file the aggregate creates is not a worker product and fails the merge.

    The stat-key check covers only staged products, so a new _noDW.mrc would
    otherwise be published as if a worker had written it.
    """
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)
    shards = tmp / "shards"
    assert partition(star, 2, shards).returncode == 0
    dirs, codes = run_workers(tmp, shards, 2)
    status = fake_status(tmp, codes)
    report = tmp / "report.json"
    cp = merge(shards / "shard_manifest.json", dirs, tmp / "merged", status, report,
               extra=["--aggregate-with", str(FAKE), "--input-star", str(star),
                      "--aggregate-args=--fake_new_product"])
    assert cp.returncode == 3, f"aggregate-created product merged (rc={cp.returncode})"
    rep = json.loads(report.read_text())
    assert any(f"created {len(DEFAULT_ROWS)} per-movie file(s) no worker wrote" in p
               and "_noDW.mrc" in p for p in rep["problems"]), rep["problems"]



def case_launcher_verdict_follows_the_device_witness(tmp: Path) -> None:
    """The launcher's verdict must be decided by what was observed.

    Every other device case stops at an argparse refusal or reads a hand-written
    status dict, so nothing executes run_multi_gpu's witness-to-verdict wiring.
    Without this case, replacing that wiring with an unconditional
    status["verdict"] = "PASS" leaves the whole suite green -- a device claim
    certified by code no test runs.

    nvidia-smi is replaced at the gpu_witness seam: host_devices supplies the
    two UUIDs and compute_apps supplies what the sampler would have seen. The
    workers are real child processes running fake_worker.py.
    """
    import importlib.util

    def load(name: str, path: Path):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    gw = load("gpu_witness", TOOLS / "gpu_witness.py")
    rmg = load("run_multi_gpu", TOOLS / "run_multi_gpu.py")
    if sys.platform != 'linux':
        # Explicit simulated witness wiring: no GPU process is ever launched.
        # Real native device execution still refuses on this platform.
        original_owner = rmg.ProcessOwnership
        class SimulatedOwnership(original_owner):
            @staticmethod
            def native_supported():return True
            def activate(self, native_required=False):
                super().activate(native_required=False)
        rmg.ProcessOwnership = SimulatedOwnership
        print('SIMULATION: portable fake-device verdict wiring; native containment unavailable')

    UUID_A, UUID_B = "GPU-aaaaaaaa-0000-0000-0000-000000000001", \
                     "GPU-bbbbbbbb-0000-0000-0000-000000000002"
    gw.host_devices = lambda: [
        {"smi_index": "0", "uuid": UUID_A, "name": "Fake A", "memory_total": "80 MiB"},
        {"smi_index": "1", "uuid": UUID_B, "name": "Fake B", "memory_total": "80 MiB"}]

    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS)

    def launch(apps_for, out_name: str):
        """Run two 'GPU' workers; apps_for(pids) supplies each sample."""
        state = {"pids": []}

        def compute_apps():
            if not state["pids"]:
                # The launcher starts the sampler before the children exist, so
                # the first samples legitimately see nothing.
                return []
            return apps_for(state["pids"])

        gw.compute_apps = compute_apps
        real_popen = rmg.subprocess.Popen

        def popen(cmd, **kw):
            p = real_popen(cmd, **kw)
            state["pids"].append(p.pid)
            return p

        rmg.subprocess.Popen = popen
        # Most scenarios here are meant to fail, and the launcher reports that
        # on stderr; leaving it on the terminal makes a passing case look like
        # five failures.
        try:
            with contextlib.redirect_stderr(io.StringIO()), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = rmg.main(["--star", str(star), "--out", str(tmp / out_name),
                               "--binary", str(FAKE), "--devices", "0,1",
                               "--sample-interval", "0.01", "--", "--use_own"])
        finally:
            rmg.subprocess.Popen = real_popen
        status = json.loads((tmp / out_name / "status.json").read_text())
        return rc, status

    def apps(pid_to_uuid):
        return lambda pids: [{"pid": str(p), "gpu_uuid": pid_to_uuid(i, p)}
                             for i, p in enumerate(pids)]

    # correct: each worker on its own device
    rc, st = launch(apps(lambda i, p: (UUID_A, UUID_B)[i]), "ok")
    assert rc == 0 and st["verdict"] == "PASS", st
    assert st["gpu_witness"]["all_pids_witnessed_on_intended_distinct_devices"], st
    assert [w["returncode"] for w in st["workers"]] == [0, 0], st

    ok_dir = tmp / "ok"
    ok_manifest = Path(st["manifest"])
    ok_workers = [ok_dir / "w0", ok_dir / "w1"]
    ok_status = ok_dir / "status.json"
    ok_report = tmp / "merge_good_witness.json"
    cp = merge(ok_manifest, ok_workers, tmp / "merged_good_witness", ok_status,
               ok_report)
    assert cp.returncode == 0, \
        f"complete GPU witness should merge: {cp.stderr} {cp.stdout}"

    def merge_forged_witness(name: str, mutate) -> None:
        forged = json.loads(json.dumps(st))
        mutate(forged)
        status_path = tmp / f"forged_{name}.json"
        status_path.write_text(json.dumps(forged))
        cp = merge(ok_manifest, ok_workers, tmp / f"merged_forged_{name}",
                   status_path, tmp / f"report_forged_{name}.json")
        assert cp.returncode == 3, \
            f"merge accepted incomplete GPU witness {name}: {cp.stdout} {cp.stderr}"

    merge_forged_witness("missing", lambda status: status.pop("gpu_witness"))
    merge_forged_witness("missing_devices", lambda status: status.pop("devices"))
    merge_forged_witness("null_devices", lambda status: status.update(devices=None))
    merge_forged_witness("false_success", lambda status: status["gpu_witness"].update(
        all_pids_witnessed_on_intended_distinct_devices=False))
    merge_forged_witness("missing_sampler_errors", lambda status:
                         status["gpu_witness"].pop("sampler_errors"))
    merge_forged_witness("sampler_error", lambda status:
                         status["gpu_witness"].update(sampler_errors=["sample failed"]))
    merge_forged_witness("missing_pid", lambda status:
                         status["gpu_witness"]["witnessed"].pop(
                             str(status["workers"][0]["pid"])))
    merge_forged_witness("wrong_uuid", lambda status:
                         status["gpu_witness"]["witnessed"].update(
                             {str(status["workers"][0]["pid"]): [UUID_B]}))
    merge_forged_witness("shared_uuid", lambda status:
                         status["gpu_witness"]["witnessed"].update(
                             {str(status["workers"][1]["pid"]): [UUID_A]}))

    # both workers observed on ONE physical device
    rc, st = launch(apps(lambda i, p: UUID_A), "shared")
    assert rc == 3 and st["verdict"] == "FAIL", st
    assert st["gpu_witness"]["shared_devices"], st

    # each worker observed on the other's device
    rc, st = launch(apps(lambda i, p: (UUID_B, UUID_A)[i]), "swapped")
    assert rc == 3 and st["verdict"] == "FAIL", st
    assert st["gpu_witness"]["wrong_device"], st
    assert not st["gpu_witness"]["shared_devices"], st

    # nothing ever observed, although the workers exited zero
    rc, st = launch(lambda pids: [], "unwitnessed")
    assert rc == 3 and st["verdict"] == "FAIL", st
    assert st["gpu_witness"]["unwitnessed_pids"], st
    assert [w["returncode"] for w in st["workers"]] == [0, 0], \
        "the run must fail on the witness, not on an exit code"

    # the sampler dies after witnessing everything correctly: an incomplete
    # observation is not a pass, whatever it managed to see first
    for exc in (gw.WitnessError("nvidia-smi exploded"), RuntimeError("thread died")):
        calls = {"n": 0}
        correct = apps(lambda i, p: (UUID_A, UUID_B)[i])

        def dying(pids, _exc=exc, _c=calls, _ok=correct):
            _c["n"] += 1
            if _c["n"] > 2:
                raise _exc
            return _ok(pids)

        rc, st = launch(dying, "dying_" + type(exc).__name__)
        assert rc == 3 and st["verdict"] == "FAIL", (type(exc).__name__, st)
        assert st["gpu_witness"]["sampler_errors"], st

    # a merge must not launder any of those launcher FAILs into a PASS, nor
    # accept a PASS its own witness record contradicts
    rc, st = launch(apps(lambda i, p: UUID_A), "shared2")
    out = tmp / "shared2"
    (out / "status.json").write_text(json.dumps({**st, "verdict": "PASS"}))
    cp = merge(out / "shards" / "shard_manifest.json", [out / "w0", out / "w1"],
               tmp / "merged_forced", out / "status.json", tmp / "rep_forced.json")
    assert cp.returncode == 3, "a PASS contradicted by its own witness was merged"
    rep = json.loads((tmp / "rep_forced.json").read_text())
    assert any("GPU witness" in p for p in rep["problems"]), rep["problems"]


def case_ownership_cost_is_independent_of_host_processes(tmp: Path) -> None:
    """A healthy Linux launch must not enumerate every process on the host.

    The ownership observer refreshes every 50 ms and cleanup rechecks each
    group several times. When each of those read every /proc/<pid>/stat, one
    fake-worker launch took ~10 s on a ~1800-process shared host and the
    observer occupied a payload CPU. Count whole-table enumerations in an
    actual subreaper launch; the refresh count shows the observer ran.

    The bound holds only with /proc/<pid>/task/*/children. Kernels without
    CONFIG_CHECKPOINT_RESTORE use the verified-proc-ppid inventory, which must
    enumerate; the forced-fallback launch checks that this arm still succeeds
    and is not held to the bound.
    """
    if sys.platform != "linux":
        print("NOT CLAIMED: child-subreaper ownership, and so the bounded "
              "descendant walk, exists only on Linux")
        return
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:2])
    wrapper = tmp / "count_scans.py"
    wrapper.write_text(
        "import json, os, sys\n"
        f"sys.path.insert(0, {str(TOOLS)!r})\n"
        "import process_ownership as po\n"
        "import run_multi_gpu as launcher\n"
        "counts = sys.argv.pop()\n"
        "n = {'pids': 0, 'refresh': 0, 'modes': []}\n"
        "def counted(cls, name):\n"
        "    f = getattr(cls, name)\n"
        "    def g(*a, **k):\n"
        "        n[name] += 1\n"
        "        return f(*a, **k)\n"
        "    setattr(cls, name, g)\n"
        "counted(po.ProcessTable, 'pids')\n"
        "counted(po.ProcessOwnership, 'refresh')\n"
        "init = po.ProcessOwnership.__init__\n"
        "def recorded(self, *a, **k):\n"
        "    init(self, *a, **k)\n"
        "    if os.environ.get('FORCE_PPID_INVENTORY'):\n"
        "        self.child_inventory_mode = 'verified-proc-ppid'\n"
        "    n['modes'].append(self)\n"
        "po.ProcessOwnership.__init__ = recorded\n"
        "try:\n"
        "    rc = launcher.main()\n"
        "finally:\n"
        "    n['modes'] = sorted({o.child_inventory_mode for o in n['modes']})\n"
        "    open(counts, 'w').write(json.dumps(n))\n"
        "raise SystemExit(rc)\n")
    for arm in ("native", "forced-fallback"):
        out, counts = tmp / f"run-{arm}", tmp / f"counts-{arm}.json"
        env = dict(os.environ)
        if arm == "forced-fallback":
            env["FORCE_PPID_INVENTORY"] = "1"
        cp = subprocess.run([PY, wrapper, "--star", star, "--out", out, "--binary", FAKE,
                             "--workers", "2", "--no-witness", counts],
                            capture_output=True, text=True, timeout=60, env=env)
        assert cp.returncode == 0, arm + ": " + cp.stdout + cp.stderr
        n = json.loads(counts.read_text())
        status = json.loads((out / "status.json").read_text())
        assert status["process_cleanup"]["ownership_mode"] == "linux-child-subreaper", \
            status["process_cleanup"]
        assert n["refresh"] > 0, n
        if n["modes"] == ["task-children"]:
            assert arm == "native", n
            assert n["pids"] == 0, f"healthy launch enumerated the whole process table: {n}"
        else:
            assert "verified-proc-ppid" in n["modes"], n
            print(f"NOT CLAIMED ({arm}): bounded scan; this launch used the "
                  f"verified-proc-ppid inventory {n}")


def case_launcher_signal_reaps_owned_process_group(tmp: Path) -> None:
    """SIGTERM/SIGINT to the launcher must reap workers and their children."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:1])
    worker = tmp / "term_ignoring_worker.py"
    worker.write_text("""#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
out = Path(sys.argv[sys.argv.index('--o') + 1])
child_code = ("import signal,time,sys; from pathlib import Path; "
             "out=Path(sys.argv[1]); signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             "(out/'child_ready').write_text('ready'); time.sleep(300)")
child = subprocess.Popen([sys.executable, '-c', child_code, str(out)])
while not (out / 'child_ready').exists(): time.sleep(0.01)
(out / 'pids.json').write_text(json.dumps({'worker': os.getpid(),
                                          'child': child.pid, 'pgid': os.getpgrp()}))
while True: time.sleep(0.1)
""")
    worker.chmod(0o755)

    wrapper = tmp / "invoke_launcher.py"
    wrapper.write_text(
        "import ctypes, json, os, sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(TOOLS)!r})\n"
        "import run_multi_gpu as launcher\n"
        "launcher._TERMINATE_GRACE_SECONDS = 0.2\n"
        "launcher._KILL_REAP_SECONDS = 2.0\n"
        # Adopt orphan grandchildren but deliberately do not reap them while
        # main runs. This reproduces a non-reaping container init on any Linux
        # host without leaving test zombies for that host's PID 1 to collect.
        "if sys.platform == 'linux':\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    if libc.prctl(36, 1, 0, 0, 0) != 0: raise OSError(ctypes.get_errno())\n"
        "out = Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "try:\n"
        "    rc = launcher.main()\n"
        "finally:\n"
        "    if sys.platform == 'linux':\n"
        "        marker = out / 'w0' / 'pids.json'\n"
        "        if marker.exists():\n"
        "            pids = json.loads(marker.read_text())\n"
        "            stat = Path('/proc') / str(pids['child']) / 'stat'\n"
        "            if stat.exists():\n"
        "                (out / 'adopted_child_stat').write_text(stat.read_text())\n"
        "            else:\n"
        "                (out / 'adopted_child_reaped').write_text('absent after checked cleanup')\n"
        "        while True:\n"
        "            try: pid, status = os.waitpid(-1, os.WNOHANG)\n"
        "            except ChildProcessError: break\n"
        "            if pid == 0: break\n"
        "raise SystemExit(rc)\n")

    for signum in (signal.SIGTERM, signal.SIGINT):
        out = tmp / f"run_{signum}"
        proc = subprocess.Popen([PY, wrapper, "--star", star, "--out", out,
                                 "--binary", worker, "--workers", "1", "--no-witness"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        group = None
        try:
            marker = out / "w0" / "pids.json"
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not marker.exists():
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            assert marker.exists(), f"worker did not reach signal-ready state for {signum}"
            pids = json.loads(marker.read_text())
            group = int(pids["pgid"])
            assert pids["worker"] == group, pids

            proc.send_signal(signum)
            rc = proc.wait(timeout=8.0)
            stdout, stderr = proc.communicate(timeout=1.0)
            assert rc == 128 + signum, \
                f"launcher did not report signal {signum}: rc={rc}; {stdout}; {stderr}"
            status = json.loads((out / "status.json").read_text())
            assert status["verdict"] == "FAIL" and status["termination_signal"] == signum, status
            assert status["workers"][0]["returncode"] != 0, status
            if sys.platform == "linux":
                retained_stat = out / "adopted_child_stat"
                if retained_stat.exists():
                    adopted = retained_stat.read_text().rsplit(")", 1)[1].split()
                    if not (adopted[0] == "Z" and int(adopted[1]) == proc.pid and
                            int(adopted[2]) == group and int(adopted[3]) == group):
                        raise AssertionError(str(adopted))
                elif not ((out / "adopted_child_reaped").exists() and
                          status['process_cleanup']['complete'] and
                          status['process_cleanup']['ownership_mode'] == 'linux-child-subreaper'):
                    raise AssertionError('child disappearance lacks checked adoption/reaping')

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError(f"owned worker process group {group} survived signal cleanup")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)
            if group is not None:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def case_launcher_signal_reaches_cooperative_worker(tmp: Path) -> None:
    """A normal worker must receive TERM, not inherit the spawn signal mask."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:1])
    worker = tmp / "cooperative_worker.py"
    worker.write_text("""#!/usr/bin/env python3
import os, signal, sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index('--o') + 1])
def stop(signum, _frame):
    (out/'received_term').write_text(str(signum))
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
(out/'ready').write_text(str(os.getpid()))
while True: time.sleep(0.01)
""")
    worker.chmod(0o755)
    out = tmp / "run"
    proc = subprocess.Popen([PY, TOOLS / "run_multi_gpu.py", "--star", star,
                             "--out", out, "--binary", worker, "--workers", "1",
                             "--no-witness"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    group = None
    try:
        marker = out / "w0" / "ready"
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not marker.exists() and proc.poll() is None:
            time.sleep(0.02)
        assert marker.exists(), "cooperative worker did not become ready"
        group = int(marker.read_text())
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=15.0)
        stdout, stderr = proc.communicate(timeout=1.0)
        assert rc == 128 + signal.SIGTERM, (rc, stdout, stderr)
        assert (out / "w0" / "received_term").exists(), \
            "worker never received TERM; spawn must not leave it blocked across exec"
        status = json.loads((out / "status.json").read_text())
        assert status["verdict"] == "FAIL" and status["termination_signal"] == signal.SIGTERM
        assert status["workers"][0]["returncode"] == 0, status
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)
        if group is not None:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


def case_launcher_signal_during_spawn_keeps_child_owned(tmp: Path) -> None:
    """An interrupt after Popen but before bookkeeping must still reap the child."""
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:1])
    worker = tmp / "sleeping_worker.py"
    worker.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(300)\n")
    worker.chmod(0o755)
    pid_file = tmp / "spawned.pid"
    wrapper = tmp / "interrupt_spawn.py"
    wrapper.write_text(
        "import os, signal, sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(TOOLS)!r})\n"
        "import run_multi_gpu as launcher\n"
        "original = launcher.subprocess.Popen\n"
        "def spawn(*args, **kwargs):\n"
        "    child = original(*args, **kwargs)\n"
        f"    Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return child\n"
        "launcher.subprocess.Popen = spawn\n"
        "raise SystemExit(launcher.main())\n")
    out = tmp / "run"
    group = None
    try:
        cp = run([PY, wrapper, "--star", star, "--out", out, "--binary", worker,
                  "--workers", "1", "--no-witness"], timeout=15.0)
        assert pid_file.exists(), "spawn boundary was not reached"
        group = int(pid_file.read_text())
        assert cp.returncode == 128 + signal.SIGTERM, cp.stderr + cp.stdout
        status = json.loads((out / "status.json").read_text())
        assert len(status["workers"]) == 1 and status["workers"][0]["pid"] == group, \
            "interrupt discarded ownership of the newly started child"
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("child survived interruption during spawn bookkeeping")
    finally:
        if group is None and pid_file.exists():
            group = int(pid_file.read_text())
        if group is not None:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


def case_per_worker_timing_and_rss_recorded(tmp: Path) -> None:
    """Every worker gets its own start, end and resident-set figure.

    A scaling comparison cannot reconstruct these afterwards, and the launcher
    is the only thing that owns the child processes. The tail figure in
    particular has a trap: waiting on the children sequentially records
    worker 1's end as the moment worker 0 was reaped, so the tail reads as zero
    whenever the workers happen to be reaped in finishing order. This case makes
    one worker outlive the other and requires the tail to see it.
    """
    # Five movies over two shards is 3 + 2, and a per-movie delay makes worker 0
    # -- the one reaped FIRST -- also the one that finishes LAST. That ordering is
    # what discriminates: a launcher that waits on its children sequentially
    # stamps worker 1's end at the moment worker 0 was reaped, so its tail
    # collapses to zero here while the real spread is ~0.4 s.
    star = tmp / "movies.star"
    build_star(star, DEFAULT_ROWS[:5])
    out = tmp / "run"
    cp = run([PY, TOOLS / "run_multi_gpu.py", "--star", star, "--out", out,
              "--binary", FAKE, "--workers", "2", "--no-witness",
              "--sample-interval", "0.05", "--", "--use_own",
              "--fake_sleep_per_movie", "0.4"])
    assert cp.returncode == 0, cp.stderr
    st = json.loads((out / "status.json").read_text())

    assert st["started_at"] and st["ended_at"], st
    assert st["final_worker_tail_seconds"] is not None, st
    for w in st["workers"]:
        assert w["started_at"] and w["ended_at"], w
        assert w["ended_at"] >= w["started_at"], w
        assert w["wall_seconds"] >= 0, w
        assert w["wall_seconds"] <= st["wall_seconds"] + 0.5, \
            f"worker wall exceeds run wall: {w}"
        assert "rss_note" in w, w
        if sys.platform.startswith("linux"):
            # A positive figure, not "None or positive". Tolerating None here made
            # this assertion unable to observe a sampler that records nothing:
            # /proc exists, so .unavailable stays unset, rss_note keeps its normal
            # text, and a null figure satisfied the disjunction. The mutation
            # control for the recording path survived on Linux for exactly that
            # reason while passing on macOS, where the branch below catches it.
            # If a host hides VmHWM, this fails loudly and someone decides -- which
            # is the right outcome for a figure the scaling work depends on.
            assert w["rss_hwm_kib"] and w["rss_hwm_kib"] > 0, (
                "no resident-set high-water was recorded on a host with /proc; "
                "a scaling comparison cannot reconstruct it afterwards", w)
        else:
            # No /proc: the absence must be stated, not silently reported as 0.
            assert w["rss_hwm_kib"] is None, w
            assert "no /proc" in w["rss_note"], w

    import datetime as _dt
    ends = [_dt.datetime.fromisoformat(w["ended_at"]) for w in st["workers"]]
    assert len(ends) == 2, st

    # worker 0 owns three movies and worker 1 owns two, so worker 0 must be the
    # later of the two -- and it is the one reaped first
    assert ends[0] > ends[1], \
        f"the worker with the larger shard did not finish last: {st['workers']}"

    # a materially non-zero tail. Comparing the reported tail against the spread
    # of the reported ends would be tautological -- both come from the same
    # stamps -- so the discriminating assertion is the absolute magnitude.
    tail = st["final_worker_tail_seconds"]
    assert tail > 0.25, \
        (f"final-worker tail {tail}s is ~0 although the shards differ by one "
         "movie at 0.4s each; the launcher is not stamping each child's own exit")
    spread = (max(ends) - min(ends)).total_seconds()
    assert abs(spread - tail) < 0.05, f"tail {tail} vs end spread {spread}"


def case_aggregate_staging_namespace_reserved(tmp: Path) -> None:
    """A movie may not write into the namespace the merge stages aggregates in.

    merge_workers stages each worker's fixed-name aggregates under
    <out>/_workers/w<k>/. A movie whose output root is
    '_workers/w0/corrected_micrographs' is staged to the exact path worker 0's
    own aggregate is copied to, and the aggregate -- copied later -- wins. The
    per-movie metadata is destroyed while `produced` still records the path, so
    the merge reports PASS over corrupted output.

    Such a name cannot be written unquoted: the STAR reader takes a leading '_'
    as a label. Quoted, it is a legal movie name and was accepted.
    """
    star = tmp / "movies.star"
    star.write_text(OPTICS.lstrip("\n")
                    + "'_workers/w0/corrected_micrographs.tif' 1 0.000000\n"
                    + "Movies/b.tiff 1 1.400000\n\n")
    cp = partition(star, 1, tmp / "shards")
    assert cp.returncode == 3, f"_workers namespace accepted (rc={cp.returncode})"
    assert "reserved-namespace collision" in cp.stderr, cp.stderr

    # and the merge refuses it from a manifest it did not produce
    man = tmp / "man.json"
    man.write_text(json.dumps({
        "canonical_movies": ["_workers/w0/corrected_micrographs.tif"],
        "canonical_output_roots": ["_workers/w0/corrected_micrographs"],
        "shards": [{"index": 0, "movies": ["_workers/w0/corrected_micrographs.tif"],
                    "n_movies": 1}]}))
    w = tmp / "w0"
    w.mkdir()
    cp = merge(man, [w], tmp / "merged",
               fake_status(tmp, [0], manifest=man, workers=[w]))
    assert cp.returncode == 2, f"merge accepted the namespace (rc={cp.returncode})"
    assert "_workers" in cp.stderr, cp.stderr

    # positive control: '_workers' only as a leading path component is the
    # hazard, so a movie merely containing the word is still accepted
    star2 = tmp / "ok.star"
    star2.write_text(OPTICS.lstrip("\n")
                     + "Movies/_workers_notes.tif 1 0.000000\n"
                     + "Movies/b.tiff 1 1.400000\n\n")
    assert partition(star2, 1, tmp / "shards_ok").returncode == 0


def write_tomography(tmp: Path, globals_: list[tuple[str, str]],
                     tables: dict[str, list[tuple[str, float]]],
                     labels: tuple[str, ...] = ("rlnTomoName", "rlnTomoTiltSeriesStarFile")) -> Path:
    star = tmp / "tomo.star"
    star.write_text("data_global\nloop_\n"
                    + "".join(f"_{label} #{i + 1}\n" for i, label in enumerate(labels))
                    + "".join(" ".join((name, ref)[:len(labels)]) + "\n" for name, ref in globals_))
    for ref, rows in tables.items():
        name = Path(ref).stem
        (tmp / ref).parent.mkdir(parents=True, exist_ok=True)
        (tmp / ref).write_text(f"data_{name}\nloop_\n_rlnMicrographMovieName #1\n"
                               "_rlnMicrographPreExposure #2\n"
                               + "".join(f"{m} {d}\n" for m, d in rows))
    return star


def case_tomography_partition(tmp: Path) -> None:
    """Tomography shards whole tilt series and records the joint STAR the merge checks.

    The canonical order is series order, then pre-exposure within each series,
    because that is the order the runner's per-series tables are written in.
    Old-format input, a per-series table that would collide with a movie product
    or the joint STAR, and more shards than series are refused before launch.
    """
    tables = {"ts/one.star": [("Movies/b.tif", 5.0), ("Movies/a.tif", 0.0), ("Movies/e.tif", 5.0)],
              "ts/two.star": [("Movies/c.tif", 17.0), ("Movies/d.tif", 11.0)],
              "ts/three.star": [("Movies/f.tif", 1.0)]}
    star = write_tomography(tmp, [("one", "ts/one.star"), ("two", "ts/two.star"),
                                  ("three", "ts/three.star")], tables)
    cp = run([PY, TOOLS / "partition_star.py", "--star", star, "--n", 2,
              "--outdir", tmp / "shards"], cwd=tmp)
    assert cp.returncode == 0, cp.stderr
    man = json.loads((tmp / "shards" / "shard_manifest.json").read_text())
    assert man["input_type"] == "tomography", man
    # stable: b and e tie at 5.0 and keep file order
    assert man["canonical_movies"] == ["Movies/a.tif", "Movies/b.tif", "Movies/e.tif",
                                       "Movies/d.tif", "Movies/c.tif", "Movies/f.tif"], man
    assert [s["series"] for s in man["shards"]] == [["one", "two"], ["three"]], man["shards"]
    assert [s["sidecars"] for s in man["shards"]] == [["ts/one.star", "ts/two.star"],
                                                      ["ts/three.star"]], man["shards"]
    shard1 = star_io.parse(man["shards"][1]["path"])
    assert [r.values[0] for r in star_io.tomo_global_block(shard1).rows] == ["three"]

    def refused(name: str, star_path: Path, n: int, rc: int, text: str) -> None:
        cp = run([PY, TOOLS / "partition_star.py", "--star", star_path, "--n", n,
                  "--outdir", tmp / f"shards-{name}"], cwd=tmp)
        assert cp.returncode == rc and text in cp.stderr, (name, cp.returncode, cp.stderr)

    refused("too-many", star, 4, 2, "3 tilt series")
    sub = tmp / "old"; sub.mkdir()
    refused("old-format", write_tomography(sub, [("one", "")], {}, labels=("rlnTomoName",)),
            1, 3, "per-series-file format")
    for label, ref, text in [("joint", "corrected_tilt_series.star", "reserved output path"),
                             ("product", "Movies/a.star", "also a movie product path"),
                             ("escape", "../one.star", "outside the output directory")]:
        sub = tmp / label; sub.mkdir()
        (sub / "Movies").mkdir(exist_ok=True)
        st = write_tomography(sub, [("one", ref)],
                              {"src/one.star": [("Movies/a.tif", 0.0)]})
        # the table is read from the reference itself, so place it there
        target = (sub / ref)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text((sub / "src/one.star").read_text())
        cp = run([PY, TOOLS / "partition_star.py", "--star", st, "--n", 1,
                  "--outdir", sub / "shards"], cwd=sub)
        assert cp.returncode == 3 and text in cp.stderr, (label, cp.returncode, cp.stderr)

    # the merge refuses a tomography manifest whose series disagree with its
    # canonical movie list, rather than validating against either
    bad = dict(man)
    bad["canonical_movies"] = list(reversed(man["canonical_movies"]))
    bad_path = tmp / "bad_manifest.json"
    bad_path.write_text(json.dumps(bad))
    w = [tmp / "w0", tmp / "w1"]
    for d in w:
        d.mkdir()
    cp = merge(bad_path, w, tmp / "merged", fake_status(tmp, [0, 0], manifest=bad_path, workers=w))
    assert cp.returncode == 2 and "do not cover the canonical movies" in cp.stderr, cp.stderr


def case_bench_warmups_hold_arm_locks(tmp: Path) -> None:
    """bench_scaling.py holds an arm's locks around its warm-up as well as measured runs.

    A warm-up launches the same GPU workload, so without the locks it can overlap
    another holder of those GPUs. The fake launch probes each lock non-blockingly
    from its own open file description; flock(2) conflicts across descriptions
    even within one process, so the probe fails exactly when the lock is held.
    """
    import fcntl
    import importlib
    bench = importlib.import_module("bench_scaling")
    data = tmp / "data"; data.mkdir()
    (data / "w.star").write_text("x\n")
    (tmp / "binary").write_text("x\n")
    stats = tmp / "stats.py"
    stats.write_text("def quartiles(v): return (v[0], v[0], v[0])\n"
                     "def median(v): return v[0]\n"
                     "def paired(p): return {}\n")
    locks = [tmp / "bench.lock", tmp / "gpu.lock"]
    seen: dict[str, list[bool]] = {}

    def fake_launch(_a, _arm, _star, run):
        held = []
        for path in locks:
            with open(path, "a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
        seen[run.name] = held
        run.mkdir()
        run.with_suffix(".console.log").write_text("")
        return 0.0, 1.0, 0

    saved = bench.host_snapshot, bench.launch, bench.summarise_run
    bench.host_snapshot = lambda _cpus: {}
    bench.launch = fake_launch
    bench.summarise_run = lambda *_: {"rc": 0, "publication_s": 1.0, "workers": []}
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            rc = bench.main(["--binary", str(tmp / "binary"), "--data", str(data),
                             "--workload", "w=w.star", "--arm", "a=GPU-x@0",
                             "--arm-locks", "a=" + ",".join(map(str, locks)),
                             "--reps", "1", "--stats-lib", str(stats),
                             "--work", str(tmp / "work"), "--out", str(tmp / "out.json")])
    finally:
        bench.host_snapshot, bench.launch, bench.summarise_run = saved
    assert rc == 0, rc
    assert set(seen) == {"warmup-a", "r0-w-a"}, seen
    assert seen["r0-w-a"] == [True, True], seen
    assert seen["warmup-a"] == [True, True], f"warm-up ran without the arm locks: {seen}"


def case_bench_arm_tools_and_phase_pairs(tmp: Path) -> None:
    """--arm-tools runs that arm's run_dataset.py from its own directory, records its
    tool digests, and the summary pairs the aggregate and worker phases per rep."""
    import importlib
    bench = importlib.import_module("bench_scaling")
    data = tmp / "data"; data.mkdir()
    (data / "w.star").write_text("x\n")
    (tmp / "binary").write_text("x\n")
    old_tools = (tmp / "old_tools").resolve(); old_tools.mkdir()
    (old_tools / "run_dataset.py").write_text("# old\n")
    stats = tmp / "stats.py"
    stats.write_text("def quartiles(v): return (min(v), sorted(v)[len(v)//2], max(v))\n"
                     "def median(v): return sorted(v)[len(v)//2]\n"
                     "def paired(p): return {'diffs_s': [x['b'] - x['a'] for x in p]}\n")
    scripts: dict[str, str] = {}

    def fake_run(cmd, cwd=None, stdout=None, stderr=None):
        run = Path(cmd[cmd.index("--out") + 1])
        scripts[run.name] = cmd[4]
        run.mkdir()
        return subprocess.CompletedProcess(cmd, 0)

    def fake_summary(run, *_):
        old = scripts[run.name] == str(old_tools / "run_dataset.py")
        return {"rc": 0, "publication_s": 10.0, "workers": [],
                "aggregate_phase_wall_s": 5.0 if old else 2.0,
                "worker_phase_wall_s": 7.0 if old else 7.5}

    saved = bench.host_snapshot, bench.summarise_run, bench.subprocess.run
    bench.host_snapshot = lambda _cpus: {}
    bench.summarise_run = fake_summary
    bench.subprocess.run = fake_run
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            rc = bench.main(["--binary", str(tmp / "binary"), "--data", str(data),
                             "--workload", "w=w.star",
                             "--arm", "old=GPU-x@0", "--arm", "new=GPU-x@0",
                             "--arm-tools", f"old={old_tools}",
                             "--reps", "2", "--stats-lib", str(stats),
                             "--work", str(tmp / "work"), "--out", str(tmp / "out.json")])
    finally:
        bench.host_snapshot, bench.summarise_run, bench.subprocess.run = saved
    assert rc == 0, rc
    here = str(TOOLS / "run_dataset.py")
    assert scripts["r0-w-old"] == str(old_tools / "run_dataset.py"), scripts
    assert scripts["r0-w-new"] == here, scripts
    out = json.loads((tmp / "out.json").read_text())
    arms = {x["name"]: x for x in out["provenance"]["arms"]}
    assert arms["old"]["tools_sha256"] == {"run_dataset.py": sha256_of(old_tools / "run_dataset.py")}, arms
    assert arms["new"]["tools_sha256"]["run_dataset.py"] == sha256_of(TOOLS / "run_dataset.py"), arms
    new = out["summary"]["w"]["new"]
    assert new["paired_aggregate_phase_wall_s_vs_old"] == {"diffs_s": [-3.0, -3.0]}, new
    assert new["paired_worker_phase_wall_s_vs_old"] == {"diffs_s": [0.5, 0.5]}, new


def _write_minimal_mrc(path: Path, nx: int, ny: int, nz: int, mode: int = 2,
                       extra_bytes: int = 0) -> None:
    import struct
    path.parent.mkdir(parents=True, exist_ok=True)
    hdr = struct.pack("<4i", nx, ny, nz, mode) + b"\x00" * (1024 - 16)
    path.write_bytes(hdr + b"\x00" * extra_bytes)


def _write_minimal_tiff(path: Path, nx: int, ny: int, nz: int, comp: int,
                        extra_bytes: int = 0) -> None:
    import struct
    path.parent.mkdir(parents=True, exist_ok=True)
    # Classic little-endian TIFF with nz chained IFDs, IFD 0 carrying width,
    # length and compression tags.
    buf = bytearray()
    buf += struct.pack("<2sHI", b"II", 42, 8)
    for idx in range(nz):
        if idx == 0:
            entries = [
                (256, 4, 1, nx),
                (257, 4, 1, ny),
                (259, 3, 1, comp),
            ]
        else:
            entries = [(256, 4, 1, nx)]
        next_off = len(buf) + 2 + 12 * len(entries) + 4 if idx + 1 < nz else 0
        buf += struct.pack("<H", len(entries))
        for tag, ftype, count, val in entries:
            if ftype == 3:
                buf += struct.pack("<HHIHH", tag, ftype, count, val, 0)
            else:
                buf += struct.pack("<HHII", tag, ftype, count, val)
        buf += struct.pack("<I", next_off)
    if extra_bytes:
        buf += b"\x00" * extra_bytes
    path.write_bytes(bytes(buf))


def case_balanced_partition_load_and_geometry(tmp: Path) -> None:
    """Cost-balanced LPT + geometry grouping balances heterogeneous workloads
    while preserving canonical manifest order and exact STAR bytes."""
    import partition_star as ps
    movies_dir = tmp / "Movies"
    movies_dir.mkdir()
    # Clustered heavy-first STAR: 2 heavy EER, 4 medium LZW TIFFs, 6 light MRCs
    specs = [
        ("Movies/eer_0.eer", 1, 0.0, lambda p: _write_minimal_tiff(p, 4096, 4096, 1, 65001, extra_bytes=2_000_000)),
        ("Movies/eer_1.eer", 1, 1.0, lambda p: _write_minimal_tiff(p, 4096, 4096, 1, 65001, extra_bytes=2_000_000)),
        ("Movies/lzw_0.tif", 2, 0.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=500_000)),
        ("Movies/lzw_1.tif", 2, 1.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=500_000)),
        ("Movies/lzw_2.tif", 2, 2.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=500_000)),
        ("Movies/lzw_3.tif", 2, 3.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=500_000)),
    ] + [
        (f"Movies/mrc_{i}.mrcs", 1, float(i), lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2))
        for i in range(6)
    ]
    rows = []
    for rel, optics, pre, mk in specs:
        mk(tmp / rel)
        rows.append((rel, optics, pre))
    star = tmp / "het.star"
    build_star(star, rows)
    canonical = [r[0] for r in rows]

    # Contiguous baseline on the same files
    sh_c = tmp / "shards_contig"
    cp_c = run([PY, TOOLS / "partition_star.py", "--star", star, "--n", 4,
                "--outdir", sh_c, "--partition", "contiguous"], cwd=tmp)
    scheduling_require(cp_c.returncode == 0, cp_c.stderr)
    man_c = json.loads((sh_c / "shard_manifest.json").read_text())
    scheduling_require(man_c["partition"] == "contiguous", str(man_c))
    contig_max = max(man_c["estimated_shard_loads"])

    # Auto mode must select balanced and materially cut max predicted shard load
    sh_a = tmp / "shards_auto"
    cp_a = run([PY, TOOLS / "partition_star.py", "--star", star, "--n", 4,
                "--outdir", sh_a, "--partition", "auto"], cwd=tmp)
    scheduling_require(cp_a.returncode == 0, cp_a.stderr)
    man_a = json.loads((sh_a / "shard_manifest.json").read_text())
    scheduling_require(man_a["partition"] == "balanced", str(man_a))
    scheduling_require(man_a["canonical_movies"] == canonical, "balanced partition altered canonical order")
    bal_max = max(man_a["estimated_shard_loads"])
    scheduling_require(bal_max < contig_max * 0.85, str((bal_max, contig_max, man_a["estimated_shard_loads"])))
    assigned = [m for s in man_a["shards"] for m in s["movies"]]
    scheduling_require(len(assigned) == len(canonical) and set(assigned) == set(canonical), str(assigned))
    # Within every shard, identical geometries must be grouped consecutively
    for s in man_a["shards"]:
        geoms = [ps.inspect_movie(m, tmp).geometry for m in s["movies"]]
        seen_g = set()
        prev_g = object()
        for g in geoms:
            if g != prev_g:
                scheduling_require(g not in seen_g, f"geometry {g} split non-consecutively in shard {s['index']}: {geoms}")
                seen_g.add(g)
                prev_g = g

    # Full run_dataset.py through fake_worker + aggregate must publish canonical order
    out_ds = tmp / "ds_balanced"
    cp_ds = run([PY, TOOLS / "run_dataset.py", "--binary", FAKE, "--star", star,
                 "--out", out_ds, "--required-products", ".mrc,.star",
                 "--launcher-args=--workers 4 --no-witness --partition auto"], cwd=tmp)
    scheduling_require(cp_ds.returncode == 0, cp_ds.stdout + cp_ds.stderr)
    ds = json.loads((out_ds / "dataset_status.json").read_text())
    agg = json.loads((out_ds / "aggregate.json").read_text())
    ws = json.loads((out_ds / "workers/status.json").read_text())
    scheduling_require(ds["dataset_ready"] and ds["verdict"] == "PASS", str(ds))
    scheduling_require(ws["partition"] == "balanced", str(ws))
    scheduling_require(agg["aggregate_star"]["row_order"] == "canonical", str(agg))

    # Homogeneous control: identical files on disk stay contiguous under auto
    homo_rows = [(f"Movies/h_{i}.mrcs", 1, float(i)) for i in range(8)]
    for rel, _, _ in homo_rows:
        _write_minimal_mrc(tmp / rel, 2048, 2048, 16, 2)
    hstar = tmp / "homo.star"
    build_star(hstar, homo_rows)
    sh_h = tmp / "shards_homo"
    cp_h = run([PY, TOOLS / "partition_star.py", "--star", hstar, "--n", 4,
                "--outdir", sh_h, "--partition", "auto"], cwd=tmp)
    scheduling_require(cp_h.returncode == 0, cp_h.stderr)
    man_h = json.loads((sh_h / "shard_manifest.json").read_text())
    scheduling_require(man_h["partition"] == "contiguous", str(man_h))


def case_balanced_partition_nonprefix_resume(tmp: Path) -> None:
    """Balanced shards preserve deterministic non-prefix resume and canonical merge."""
    specs = [
        ("Movies/heavy_0.tif", 1, 0.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=200_000)),
        ("Movies/heavy_1.tif", 1, 1.0, lambda p: _write_minimal_tiff(p, 5760, 4092, 60, 5, extra_bytes=200_000)),
        ("Movies/light_0.mrcs", 2, 2.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
        ("Movies/light_1.mrcs", 2, 3.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
        ("Movies/light_2.mrcs", 2, 4.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
        ("Movies/light_3.mrcs", 2, 5.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
        ("Movies/light_4.mrcs", 2, 6.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
        ("Movies/light_5.mrcs", 2, 7.0, lambda p: _write_minimal_mrc(p, 1024, 1024, 8, 2)),
    ]
    rows = []
    for rel, optics, pre, mk in specs:
        mk(tmp / rel)
        rows.append((rel, optics, pre))
    star = tmp / "het_resume.star"
    build_star(star, rows)
    shards = tmp / "shards"
    cp = run([PY, TOOLS / "partition_star.py", "--star", star, "--n", 3,
              "--outdir", shards, "--partition", "balanced"], cwd=tmp)
    scheduling_require(cp.returncode == 0, cp.stderr)
    man = json.loads((shards / "shard_manifest.json").read_text())
    scheduling_require(man["partition"] == "balanced", str(man))
    # Pick a shard with >= 2 movies to kill after 1 movie
    victim = next(s["index"] for s in man["shards"] if s["n_movies"] >= 2)
    dirs, codes = run_workers(tmp, shards, 3, per_worker={victim: ["--fake_die_after", "1"]})
    scheduling_require(codes[victim] != 0, str(codes))
    cp_bad = merge(shards / "shard_manifest.json", dirs, tmp / "merged_bad",
                   fake_status(tmp, codes), tmp / "bad.json")
    scheduling_require(cp_bad.returncode == 3, str(cp_bad.returncode))

    # Resume with --only_do_unfinished against the same deterministic shards
    dirs2, codes2 = run_workers(tmp, shards, 3, resume={0, 1, 2})
    scheduling_require(codes2 == [0, 0, 0], str(codes2))
    cp_ok = merge(shards / "shard_manifest.json", dirs2, tmp / "merged_ok",
                  fake_status(tmp, codes2), tmp / "ok.json",
                  extra=["--aggregate-with", str(FAKE), "--input-star", str(star)])
    scheduling_require(cp_ok.returncode == 0, cp_ok.stderr)
    rep = json.loads((tmp / "ok.json").read_text())
    scheduling_require(rep["verdict"] == "PASS" and rep["dataset_ready"], str(rep))
    scheduling_require(rep["aggregate_star"]["row_order"] == "canonical", str(rep))


def case_balanced_tomography_partition(tmp: Path) -> None:
    """Tomography with uneven tilt series balances whole series without splitting them."""
    # 4 series with 6, 5, 1, 1 tilts: contiguous gives 11 vs 2; balanced gives 7 vs 6
    tables = {
        "ts/s0.star": [(f"Movies/s0_{i}.mrcs", float(i)) for i in range(6)],
        "ts/s1.star": [(f"Movies/s1_{i}.mrcs", float(i)) for i in range(5)],
        "ts/s2.star": [("Movies/s2_0.mrcs", 0.0)],
        "ts/s3.star": [("Movies/s3_0.mrcs", 0.0)],
    }
    for rows in tables.values():
        for rel, _ in rows:
            _write_minimal_mrc(tmp / rel, 2048, 2048, 16, 2)
    star = write_tomography(tmp, [("s0", "ts/s0.star"), ("s1", "ts/s1.star"),
                                  ("s2", "ts/s2.star"), ("s3", "ts/s3.star")], tables)
    cp = run([PY, TOOLS / "partition_star.py", "--star", star, "--n", 2,
              "--outdir", tmp / "shards", "--partition", "auto"], cwd=tmp)
    scheduling_require(cp.returncode == 0, cp.stderr)
    man = json.loads((tmp / "shards" / "shard_manifest.json").read_text())
    scheduling_require(man["input_type"] == "tomography" and man["partition"] == "balanced", str(man))
    counts = sorted(s["n_movies"] for s in man["shards"])
    scheduling_require(counts == [6, 7], str((counts, man["shards"])))
    # Canonical movie order remains global-series order, then pre-exposure
    expected_canonical = [m for k in ("ts/s0.star", "ts/s1.star", "ts/s2.star", "ts/s3.star")
                          for m, _ in tables[k]]
    scheduling_require(man["canonical_movies"] == expected_canonical, str(man))


def case_incremental_predigest_reused_and_tamper_detected(tmp: Path) -> None:
    """Incremental pre-digests avoid re-reading immutable outputs at worker exit,
    while any pre-exit tamper (even with restored mtime) forces re-hashing."""
    sys.path.insert(0, str(TOOLS))
    import output_digests as od

    wdir = tmp / "w0"
    wdir.mkdir()
    probe = tmp
    mrc = wdir / "mov.mrc"
    mrc.write_bytes(b"ORIGINAL_MRC_PAYLOAD_BYTES" * 1024)
    star = wdir / "mov.star"
    star.write_text("{}\n")

    dig = od.IncrementalDigester(probe)
    dig.start()
    try:
        dig.enqueue_movie(0, wdir, "mov")
        deadline = time.monotonic() + 5.0
        while "mov.mrc" not in dig.snapshot(0) and time.monotonic() < deadline:
            time.sleep(0.01)
        snap = dig.snapshot(0)
        scheduling_require("mov.mrc" in snap and snap["mov.mrc"]["barrier_passed"] is True, str(snap))
    finally:
        dig.stop()
        dig.join(timeout=5)

    # 1. Positive path: unchanged mov.mrc is reused without calling hash_file
    hashed: list[str] = []
    real_hash = od.hash_file
    def spy_hash(path: Path, key: list[int]) -> str:
        hashed.append(path.name)
        return real_hash(path, key)

    od.hash_file = spy_hash
    try:
        rec = od.digest_tree(wdir, probe, pre_digests=snap)
    finally:
        od.hash_file = real_hash
    scheduling_require("mov.mrc" not in hashed, f"pre-digested mov.mrc was re-hashed: {hashed}")
    scheduling_require("mov.star" in hashed, f"uncached mov.star was not hashed: {hashed}")
    scheduling_require(rec["mov.mrc"]["sha256"] == sha256_of(mrc), "sha256 mismatch")

    # 2. Negative control: missing barrier_passed MUST NOT be reused
    untrusted = {"mov.mrc": {"sha256": "00" * 32, "key": snap["mov.mrc"]["key"]}}
    rec_untrusted = od.digest_tree(wdir, probe, pre_digests=untrusted)
    scheduling_require(rec_untrusted["mov.mrc"]["sha256"] == sha256_of(mrc),
                       "pre-digest without barrier_passed was trusted")

    # 3. Negative control: tamper same size + restored mtime BEFORE worker exit
    st_before = os.stat(mrc)
    tampered = b"TAMPERED_MRC_PAYLOAD_BYTES" * 1024
    scheduling_require(len(tampered) == st_before.st_size, "fixture length mismatch")
    mrc.write_bytes(tampered)
    os.utime(mrc, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    rec_after = od.digest_tree(wdir, probe, pre_digests=snap)
    scheduling_require(rec_after["mov.mrc"]["sha256"] == sha256_of(mrc),
                       "stale pre-digest survived same-size restored-mtime rewrite before exit")
    scheduling_require(rec_after["mov.mrc"]["sha256"] != snap["mov.mrc"]["sha256"],
                       "tampered bytes matched original sha")

    # 4. End-to-end launcher + merge with sleeping fake workers still reuses exit digests
    loop = wdir / "loop"
    loop.symlink_to(wdir.resolve(), target_is_directory=True)
    try:
        od.digest_tree(wdir, probe)
    except od.FileChanged:
        pass
    else:
        raise AssertionError("worker directory symlink was accepted")
    finally:
        loop.unlink()

    out = launch(tmp, "inc_run", extra=["--product-interval", "0.01", "--", "--fake_sleep_per_movie", "0.2"])
    workers = json.loads((out / "status.json").read_text())["workers"]
    scheduling_require(sum(w["exit_digest"]["reused"] for w in workers) > 0,
                       "launcher did not reuse any pre-digested products")
    cp, rep = merge_launch(tmp, out, "inc_merge")
    scheduling_require(cp.returncode == 0, cp.stderr)
    scheduling_require(rep["staging"]["digest_source"] == {"worker exit": rep["n_files_staged"]}, str(rep["staging"]))


def case_dataset_endpoint(_tmp: Path) -> None:
    result = subprocess.run([PY, str(ROOT / "tests/test_dataset_endpoint.py")],
                            text=True, capture_output=True)
    if result.returncode != 0: raise AssertionError(result.stdout + result.stderr)


def case_pid_birth_cleanup(_tmp: Path) -> None:
    result = subprocess.run([PY, str(ROOT / "tests/test_process_ownership.py")],
                            text=True, capture_output=True)
    if result.returncode != 0: raise AssertionError(result.stdout + result.stderr)


def case_owned_tree_rss(_tmp: Path) -> None:
    result = subprocess.run([PY, str(ROOT / "tests/test_tree_rss.py")],
                            text=True, capture_output=True)
    if result.returncode != 0: raise AssertionError(result.stdout + result.stderr)

CASES = [
    case_optics_assignment,
    case_roundtrip_and_metadata,
    case_empty_required_products_refused,
    case_empty_shard_rejected,
    case_output_name_collision,
    case_duplicate_movie_in_input,
    case_collapsed_spaces_are_a_collision,
    case_decorated_output_collision,
    case_manifest_digest_binds_parsed_snapshot,
    case_real_output_suffixes_attributed,
    case_dotted_shift_plot_root,
    case_aggregate_name_shadowing,
    case_star_parser_refusals,
    case_clean_merge,
    case_lost_output,
    case_duplicate_and_misrouted_output,
    case_unassigned_movie_output,
    case_failed_worker_blocks_merge,
    case_missing_status_blocks_merge,
    case_failed_device_witness_blocks_merge,
    case_missing_worker_directory,
    case_link_staging_with_aggregate,
    case_link_refusal_falls_back_to_copy,
    case_launcher_exit_digests_are_reused,
    case_change_after_worker_exit_detected,
    case_preserved_aggregate_change_after_exit_detected,
    case_exit_digest_records_validated,
    case_timestamp_barrier_failure_fails_closed,
    case_output_digest_primitives,
    case_aggregate_same_byte_rewrite_detected,
    case_aggregate_may_not_add_per_movie_products,
    case_output_root_matches_withoutextension,
    case_reserved_name_collision,
    case_short_row_refused,
    case_killed_worker_then_nonprefix_resume,
    case_aggregate_star_canonical_order,
    case_aggregate_star_must_match_partition_content,
    case_aggregate_args_may_not_override_owned_paths,
    case_aggregate_wrong_order_rejected,
    case_failed_staging_never_reprocesses,
    case_merge_out_is_resolved,
    case_launcher_refuses_cpu_gpu_confusion,
    case_per_worker_cpu_masks,
    case_cpu_budget_gate,
    case_phase_timeline_recorded,
    case_completed_image_marker_not_mrc_creation,
    case_per_worker_args_and_cpu_accounting,
    case_worker_joint_report_suppressed,
    case_devices_with_no_witness_refused,
    case_normalized_root_collision_refused,
    case_interior_double_slash_is_the_same_product,
    case_duplicate_coverage_and_zero_pairs_rejected,
    case_absolute_movie_roots_attributed,
    case_gpu_witness_logic,
    case_sampler_lifecycle,
    case_stale_status_is_refused,
    case_duplicate_movie_name_refused,
    case_worker_args_may_not_override_launcher_options,
    case_aggregate_may_not_rewrite_staged_products,
    case_launcher_verdict_follows_the_device_witness,
    case_ownership_cost_is_independent_of_host_processes,
    case_launcher_signal_reaps_owned_process_group,
    case_launcher_signal_reaches_cooperative_worker,
    case_launcher_signal_during_spawn_keeps_child_owned,
    case_per_worker_timing_and_rss_recorded,
    case_aggregate_staging_namespace_reserved,
    case_tomography_partition,
    case_balanced_partition_load_and_geometry,
    case_balanced_partition_nonprefix_resume,
    case_balanced_tomography_partition,
    case_incremental_predigest_reused_and_tamper_detected,
    case_bench_warmups_hold_arm_locks,
    case_bench_arm_tools_and_phase_pairs,
    case_dataset_endpoint,
    case_owned_tree_rss,
    case_pid_birth_cleanup,
]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", default=None,
                    help="built motioncorr; enables the --gpu rejection case")
    ap.add_argument("--only", default=None)
    a = ap.parse_args(argv)

    cases = list(CASES)
    if a.binary:
        cases.append(lambda tmp: case_device_argument_validation(tmp, a.binary))
        cases[-1].__name__ = "case_device_argument_validation"  # type: ignore[attr-defined]
        def aggregate_control(_tmp):
            result = subprocess.run([PY, str(ROOT / "tests/test_aggregate_only.py"),
                                     "--binary", a.binary, "--fake-gs"], text=True, capture_output=True)
            if result.returncode != 0:
                raise AssertionError(result.stdout + result.stderr)
        cases.append(aggregate_control)
        def tomography_endpoint(_tmp):
            result = subprocess.run([PY, str(ROOT / "tests/test_tomography_endpoint.py"),
                                     "--binary", a.binary, "--fake-gs"], text=True, capture_output=True)
            if result.returncode != 0:
                raise AssertionError(result.stdout + result.stderr)
        cases.append(tomography_endpoint)
    else:
        print("NOTE: --binary not given; the --gpu argument validation case is "
              "NOT run and is not claimed to pass.")

    failures = []
    ran = 0
    for case in cases:
        name = getattr(case, "__name__", str(case))
        if a.only and a.only not in name:
            continue
        ran += 1
        with tempfile.TemporaryDirectory(prefix="mgpu_") as td:
            try:
                case(Path(td))
            except AssertionError as exc:
                failures.append((name, str(exc)))
                print(f"FAIL {name}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                failures.append((name, f"{type(exc).__name__}: {exc}"))
                print(f"ERROR {name}: {type(exc).__name__}: {exc}")
                continue
        print(f"ok   {name}")

    skipped = len(cases) - ran
    print(f"\n{ran - len(failures)}/{ran} passed"
          + (f" ({skipped} not selected by --only, and not claimed)" if skipped else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
