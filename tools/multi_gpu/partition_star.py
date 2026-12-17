#!/usr/bin/env python3
"""Split a movies STAR into N disjoint shards without re-serializing any metadata.

Each shard is the original file's bytes with the movie block's data rows replaced
by a subsequence of the original row bytes. The optics block, the version
comment, the loop header, the label lines and every column value are therefore
byte-identical to the input in every shard -- optics group, pixel size, voltage
and pre-exposure are preserved structurally rather than by a serializer.

Preflight, all fail-closed:

  * the input parses under the C++ reader's own semantics (see star_io.py);
  * no movie name appears twice in the input;
  * no two movies collapse to the same output root, which
    getOutputFileNames() would silently overwrite -- 'Movies/a.b/x.tif' and
    'Movies/a_b/x.tif' both become 'Movies/a_b/x.mrc';
  * every shard is non-empty;
  * the shards partition the input exactly: every row exactly once, in order;
  * each written shard re-parses to exactly the rows it was given.

Tomography input (data_global with rlnTomoTiltSeriesStarFile) is sharded by
whole tilt series: each shard keeps the global block's header and a contiguous
slice of its rows, and the per-series tables stay where they are. The manifest
records each series' table, the joint-STAR sidecar the runner will write for it,
and its movies in pre-exposure order, which is the canonical order the merge
validates against. Old-format input, a sidecar that would land on a reserved
name, a movie product or outside the output directory, and more shards than
series are refused.

By default assignments are contiguous. --balance-optics spreads each SPA
optics group across workers, preserving input order within each worker.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import posixpath
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import star_io  # noqa: E402


# Approximate cost penalty (in seconds-equivalent) for each additional distinct
# movie geometry in one worker shard, reflecting retained GPU geometry/cuFFT
# plan rebuilds and host buffer reallocations on geometry changes.
GEOM_SWITCH_COST = 0.30

_COMPRESSED_MRC_RATES = (
    (".mrc.xz", 85.0),
    (".mrcs.xz", 85.0),
    (".mrc.gz", 25.0),
    (".mrcs.gz", 25.0),
    (".mrc.bz2", 20.0),
    (".mrcs.bz2", 20.0),
    (".mrc.zst", 10.0),
    (".mrcs.zst", 10.0),
)
_MRC_MODES = frozenset({0, 1, 2, 6, 12, 101})
_EER_COMPRESSIONS = frozenset({65000, 65001, 65002})
_MAX_TIFF_IFD_WALK = 512


@dataclasses.dataclass(frozen=True)
class MovieProfile:
    known: bool
    cost: float
    geometry: tuple | None
    frame_group: tuple | None
    fmt: str
    size_bytes: int | None = None


def _resolve_movie_file(movie_name: str, star_dir: Path | None = None) -> Path | None:
    """Resolve a movie path read-only as MotionCorr does (cwd first)."""
    p = Path(movie_name)
    try:
        if p.is_file():
            return p
    except OSError:
        pass
    if star_dir is not None and not p.is_absolute():
        alt = star_dir / p
        try:
            if alt.is_file():
                return alt
        except OSError:
            pass
    return None


def _read_mrc_header(fh) -> tuple[int, int, int, int] | None:
    raw = fh.read(16)
    if len(raw) < 16:
        return None
    for endian in ("<", ">"):
        nx, ny, nz, mode = struct.unpack(endian + "4i", raw)
        if 1 <= nx <= 65536 and 1 <= ny <= 65536 and 1 <= nz <= 65536 and mode in _MRC_MODES:
            return nx, ny, nz, mode
    return None


def _read_tiff_header(fh, is_eer_ext: bool) -> tuple[int, int, int | None, int | None] | None:
    """Read (nx, ny, nz_or_None, compression) from a TIFF/BigTIFF/EER header."""
    hdr = fh.read(16)
    if len(hdr) < 8:
        return None
    if hdr[:2] == b"II":
        endian = "<"
    elif hdr[:2] == b"MM":
        endian = ">"
    else:
        return None
    magic = struct.unpack(endian + "H", hdr[2:4])[0]
    if magic == 42:
        big = False
        ifd_off = struct.unpack(endian + "I", hdr[4:8])[0]
    elif magic == 43 and len(hdr) >= 16:
        big = True
        off_size, zero = struct.unpack(endian + "HH", hdr[4:8])
        if off_size != 8 or zero != 0:
            return None
        ifd_off = struct.unpack(endian + "Q", hdr[8:16])[0]
    else:
        return None

    def _tag_int(ftype: int, count: int, val_bytes: bytes) -> int | None:
        if count != 1:
            return None
        if ftype == 3:  # SHORT
            return struct.unpack(endian + "H", val_bytes[:2])[0]
        if ftype == 4:  # LONG
            return struct.unpack(endian + "I", val_bytes[:4])[0]
        if ftype == 16 and len(val_bytes) >= 8:  # LONG8
            return struct.unpack(endian + "Q", val_bytes[:8])[0]
        return None

    nx = ny = comp = None
    nz = 0
    seen_offs: set[int] = set()
    while ifd_off and ifd_off not in seen_offs and nz < _MAX_TIFF_IFD_WALK:
        seen_offs.add(ifd_off)
        fh.seek(ifd_off)
        if big:
            cnt_raw = fh.read(8)
            if len(cnt_raw) < 8:
                break
            n_entries = struct.unpack(endian + "Q", cnt_raw)[0]
            if n_entries > 4096:
                break
            if nz == 0:
                entries = fh.read(n_entries * 20)
                if len(entries) < n_entries * 20:
                    break
                for i in range(n_entries):
                    tag, ftype, count = struct.unpack(
                        endian + "HHQ", entries[i * 20 : i * 20 + 12])
                    val = entries[i * 20 + 12 : i * 20 + 20]
                    if tag == 256:
                        nx = _tag_int(ftype, count, val)
                    elif tag == 257:
                        ny = _tag_int(ftype, count, val)
                    elif tag == 259:
                        comp = _tag_int(ftype, count, val)
            else:
                fh.seek(n_entries * 20, os.SEEK_CUR)
            nxt_raw = fh.read(8)
            if len(nxt_raw) < 8:
                break
            next_off = struct.unpack(endian + "Q", nxt_raw)[0]
        else:
            cnt_raw = fh.read(2)
            if len(cnt_raw) < 2:
                break
            n_entries = struct.unpack(endian + "H", cnt_raw)[0]
            if n_entries > 4096:
                break
            if nz == 0:
                entries = fh.read(n_entries * 12)
                if len(entries) < n_entries * 12:
                    break
                for i in range(n_entries):
                    tag, ftype, count = struct.unpack(
                        endian + "HHI", entries[i * 12 : i * 12 + 8])
                    val = entries[i * 12 + 8 : i * 12 + 12]
                    if tag == 256:
                        nx = _tag_int(ftype, count, val)
                    elif tag == 257:
                        ny = _tag_int(ftype, count, val)
                    elif tag == 259:
                        comp = _tag_int(ftype, count, val)
            else:
                fh.seek(n_entries * 12, os.SEEK_CUR)
            nxt_raw = fh.read(4)
            if len(nxt_raw) < 4:
                break
            next_off = struct.unpack(endian + "I", nxt_raw)[0]
        nz += 1
        # EER files store thousands of raw electron-event frames; skip walking
        # every IFD and estimate decode cost from compressed bytes + frame size.
        if is_eer_ext or comp in _EER_COMPRESSIONS:
            return (nx or 0, ny or 0, None, comp)
        ifd_off = next_off

    if not nx or not ny:
        return None
    return (nx, ny, nz if nz > 0 else None, comp)


def inspect_movie(movie_name: str, star_dir: Path | None = None) -> MovieProfile:
    """Fast read-only movie header/size cost estimate for load balancing."""
    path = _resolve_movie_file(movie_name, star_dir)
    if path is None:
        return MovieProfile(False, 1.0, None, None, "unknown")
    try:
        size_bytes = path.stat().st_size
    except OSError:
        return MovieProfile(False, 1.0, None, None, "unknown")
    file_gb = size_bytes / 1e9
    lower = movie_name.lower()

    for suffix, rate in _COMPRESSED_MRC_RATES:
        if lower.endswith(suffix):
            cost = max(0.05, 0.20 + rate * file_gb)
            geom = ("cmrc", suffix)
            return MovieProfile(True, cost, geom, geom, suffix, size_bytes)

    is_eer_ext = lower.endswith(".eer")
    if lower.endswith((".tif", ".tiff", ".eer")):
        try:
            with path.open("rb") as fh:
                info = _read_tiff_header(fh, is_eer_ext)
        except (OSError, OverflowError):
            info = None
        if info is not None:
            nx, ny, nz, comp = info
            frame_mpix = (nx * ny) / 1e6 if nx and ny else 16.0
            if is_eer_ext or comp in _EER_COMPRESSIONS:
                # Bucket EER size roughly by 128 MB so EER stacks of similar
                # frame count (e.g. 58 vs 144 grouped frames) stay grouped for
                # geometry retention while distinct-length stacks separate.
                size_bucket = int(size_bytes // (128 * 1024 * 1024))
                cost = max(0.05, 0.95 + 1.05 * file_gb + 0.012 * frame_mpix)
                geom = ("eer", nx, ny, size_bucket)
                return MovieProfile(True, cost, geom, (nx, ny), "eer", size_bytes)
            gpix = (nx * ny * (nz or 1)) / 1e9
            if comp == 5:  # Native 8-bit LZW is faster than the earlier LibTIFF baseline.
                cost = max(0.05, 0.10 + 0.50 * gpix + 0.008 * frame_mpix + 0.40 * file_gb)
                fmt = "tiff_lzw"
            elif comp in (8, 32946):  # Deflate
                cost = max(0.05, 0.10 + 0.70 * gpix + 0.012 * frame_mpix + 0.50 * file_gb)
                fmt = "tiff_deflate"
            else:
                cost = max(0.05, 0.08 + 0.55 * gpix + 0.012 * frame_mpix + 0.08 * file_gb)
                fmt = "tiff_raw"
            geom = (fmt, nx, ny, nz)
            return MovieProfile(True, cost, geom, (nx, ny), fmt, size_bytes)

    if lower.endswith((".mrc", ".mrcs")):
        try:
            with path.open("rb") as fh:
                mrc = _read_mrc_header(fh)
        except OSError:
            mrc = None
        if mrc is not None:
            nx, ny, nz, mode = mrc
            gpix = (nx * ny * nz) / 1e9
            frame_mpix = (nx * ny) / 1e6
            cost = max(0.05, 0.08 + 0.55 * gpix + 0.012 * frame_mpix + 0.08 * file_gb)
            geom = ("mrc", nx, ny, nz)
            return MovieProfile(True, cost, geom, (nx, ny), f"mrc_m{mode}", size_bytes)

    cost = max(0.05, 0.10 + 0.50 * file_gb)
    return MovieProfile(True, cost, None, None, "file", size_bytes)


def contiguous_slices(total: int, n: int) -> list[tuple[int, int]]:
    """Blocks differing by at most one, mirroring divide_equally()."""
    base, extra = divmod(total, n)
    out, start = [], 0
    for k in range(n):
        size = base + (1 if k < extra else 0)
        out.append((start, start + size))
        start += size
    return out


def _shard_load(items: list[int], costs: list[float],
                geoms: list[frozenset]) -> float:
    if not items:
        return 0.0
    base = sum(costs[i] for i in items)
    distinct: set = set()
    for i in items:
        distinct.update(geoms[i])
    switches = max(0, len(distinct) - 1)
    return base + GEOM_SWITCH_COST * switches


def _order_shard_by_geometry(indices: list[int],
                             frame_groups: list[tuple | None],
                             primary_geoms: list[tuple | None]) -> list[int]:
    """Group items within one shard by (frame_group, geometry) to maximise GPU
    geometry retention across consecutive movies. Larger frame areas run first
    so larger output MRCs finish earlier and can be pre-digested before exit,
    preserving canonical order within each identical geometry."""
    ordered = sorted(indices)
    fg_rank: dict[tuple | None, int] = {}
    gm_rank: dict[tuple | None, int] = {}
    for i in ordered:
        fg_rank.setdefault(frame_groups[i], len(fg_rank))
        gm_rank.setdefault(primary_geoms[i], len(gm_rank))

    def fg_area(fg: tuple | None) -> int:
        if isinstance(fg, tuple) and len(fg) == 2 and all(type(x) is int for x in fg):
            return fg[0] * fg[1]
        return 0

    return sorted(ordered, key=lambda i: (-fg_area(frame_groups[i]),
                                          fg_rank[frame_groups[i]],
                                          gm_rank[primary_geoms[i]], i))


def balanced_assignments(costs: list[float],
                         geom_sets: list[frozenset],
                         frame_groups: list[tuple | None],
                         primary_geoms: list[tuple | None],
                         n: int) -> tuple[list[list[int]], list[float]]:
    """Deterministic LPT + geometry-aware local search bin packing.

    Every shard is guaranteed non-empty (requires len(costs) >= n).
    """
    total = len(costs)
    if n == 1:
        ordered = _order_shard_by_geometry(list(range(total)), frame_groups, primary_geoms)
        return [ordered], [_shard_load(ordered, costs, geom_sets)]

    shards: list[list[int]] = [[] for _ in range(n)]
    order = sorted(range(total), key=lambda i: (-costs[i], i))
    # Incremental loads keep assignment linear in movie count per worker.
    base = [0.0] * n
    geometry = [set() for _ in shards]
    for idx in order:
        def score(k):
            count = len(geometry[k]) + len(geom_sets[idx] - geometry[k])
            load = base[k] + costs[idx] + GEOM_SWITCH_COST * max(0, count - 1)
            return bool(shards[k]), load, len(shards[k]), k

        best_k = min(range(n), key=score)
        shards[best_k].append(idx)
        base[best_k] += costs[idx]
        geometry[best_k].update(geom_sets[idx])

    # Bounded deterministic local refinement: 1-moves and 1-to-1 swaps from the
    # bottleneck shard to lighter shards, minimising (max_load, spread, sum).
    eps = 1e-9
    # Exhaustive swaps rescore whole shards. Keep large datasets on LPT.
    for _ in range(200 if total <= 128 else 0):
        loads = [_shard_load(s, costs, geom_sets) for s in shards]
        hi_k = max(range(n), key=lambda k: (loads[k], -k))
        cur_obj = (max(loads), max(loads) - min(loads), sum(loads))
        best_move = None
        best_obj = cur_obj

        # 1-item move out of hi_k (keep every shard non-empty)
        if len(shards[hi_k]) > 1:
            for pos_a, item_a in enumerate(shards[hi_k]):
                cand_hi = shards[hi_k][:pos_a] + shards[hi_k][pos_a + 1 :]
                load_hi = _shard_load(cand_hi, costs, geom_sets)
                for lo_k in range(n):
                    if lo_k == hi_k or loads[lo_k] >= loads[hi_k] - eps:
                        continue
                    cand_lo = shards[lo_k] + [item_a]
                    load_lo = _shard_load(cand_lo, costs, geom_sets)
                    new_loads = list(loads)
                    new_loads[hi_k], new_loads[lo_k] = load_hi, load_lo
                    obj = (max(new_loads), max(new_loads) - min(new_loads), sum(new_loads))
                    if (obj[0] < best_obj[0] - eps
                            or (abs(obj[0] - best_obj[0]) <= eps and obj[1] < best_obj[1] - eps)
                            or (abs(obj[0] - best_obj[0]) <= eps and abs(obj[1] - best_obj[1]) <= eps
                                and obj[2] < best_obj[2] - eps)):
                        best_obj = obj
                        best_move = ("move", hi_k, pos_a, lo_k)

        # 1-to-1 swap between hi_k and any other shard
        for pos_a, item_a in enumerate(shards[hi_k]):
            for lo_k in range(n):
                if lo_k == hi_k:
                    continue
                for pos_b, item_b in enumerate(shards[lo_k]):
                    if costs[item_a] == costs[item_b] and geom_sets[item_a] == geom_sets[item_b]:
                        continue
                    cand_hi = shards[hi_k][:pos_a] + [item_b] + shards[hi_k][pos_a + 1 :]
                    cand_lo = shards[lo_k][:pos_b] + [item_a] + shards[lo_k][pos_b + 1 :]
                    load_hi = _shard_load(cand_hi, costs, geom_sets)
                    load_lo = _shard_load(cand_lo, costs, geom_sets)
                    new_loads = list(loads)
                    new_loads[hi_k], new_loads[lo_k] = load_hi, load_lo
                    obj = (max(new_loads), max(new_loads) - min(new_loads), sum(new_loads))
                    if (obj[0] < best_obj[0] - eps
                            or (abs(obj[0] - best_obj[0]) <= eps and obj[1] < best_obj[1] - eps)
                            or (abs(obj[0] - best_obj[0]) <= eps and abs(obj[1] - best_obj[1]) <= eps
                                and obj[2] < best_obj[2] - eps)):
                        best_obj = obj
                        best_move = ("swap", hi_k, pos_a, lo_k, pos_b)

        # Geometry-group swap across any pair of shards: swaps all items of
        # geometry g_a in shard k1 with all items of geometry g_b in shard k2
        # (when both shards stay non-empty). This escapes 1-item local minima
        # where splitting two geometries across two workers cannot be unwound
        # one movie at a time.
        by_geom: list[dict[object, list[int]]] = []
        for s in shards:
            gmap: dict[object, list[int]] = {}
            for item in s:
                gmap.setdefault(primary_geoms[item], []).append(item)
            by_geom.append(gmap)
        for k1 in range(n):
            for k2 in range(k1 + 1, n):
                for ga, items_a in by_geom[k1].items():
                    for gb, items_b in by_geom[k2].items():
                        if ga == gb:
                            continue
                        set_a, set_b = set(items_a), set(items_b)
                        cand_1 = [x for x in shards[k1] if x not in set_a] + items_b
                        cand_2 = [x for x in shards[k2] if x not in set_b] + items_a
                        if not cand_1 or not cand_2:
                            continue
                        new_loads = list(loads)
                        new_loads[k1] = _shard_load(cand_1, costs, geom_sets)
                        new_loads[k2] = _shard_load(cand_2, costs, geom_sets)
                        obj = (max(new_loads), max(new_loads) - min(new_loads), sum(new_loads))
                        if (obj[0] < best_obj[0] - eps
                                or (abs(obj[0] - best_obj[0]) <= eps and obj[1] < best_obj[1] - eps)
                                or (abs(obj[0] - best_obj[0]) <= eps and abs(obj[1] - best_obj[1]) <= eps
                                    and obj[2] < best_obj[2] - eps)):
                            best_obj = obj
                            best_move = ("gswap", k1, ga, k2, gb)

        if best_move is None:
            break
        if best_move[0] == "move":
            _, hk, pa, lk = best_move
            item = shards[hk].pop(pa)
            shards[lk].append(item)
        elif best_move[0] == "swap":
            _, hk, pa, lk, pb = best_move
            shards[hk][pa], shards[lk][pb] = shards[lk][pb], shards[hk][pa]
        else:
            _, k1, ga, k2, gb = best_move
            items_a = by_geom[k1][ga]
            items_b = by_geom[k2][gb]
            set_a, set_b = set(items_a), set(items_b)
            shards[k1] = [x for x in shards[k1] if x not in set_a] + items_b
            shards[k2] = [x for x in shards[k2] if x not in set_b] + items_a

    # Stable deterministic shard ordering (heaviest-first tie-broken by min index)
    # keeps worker 0 carrying the largest shard when counts differ by one.
    ordered_shards = [_order_shard_by_geometry(s, frame_groups, primary_geoms) for s in shards]
    shard_loads = [_shard_load(s, costs, geom_sets) for s in ordered_shards]
    perm = sorted(range(n), key=lambda k: (-shard_loads[k], -len(ordered_shards[k]),
                                           ordered_shards[k][0]))
    return [ordered_shards[k] for k in perm], [round(shard_loads[k], 4) for k in perm]


def choose_partition(mode: str, known_any: bool, costs: list[float],
                     geom_sets: list[frozenset],
                     frame_groups: list[tuple | None],
                     primary_geoms: list[tuple | None],
                     n: int) -> tuple[str, list[list[int]], list[float]]:
    """Select contiguous or cost-balanced partitioning.

    In 'auto' mode, keeps contiguous slices when inputs are absent on disk
    (e.g. device-free fixtures) or already homogeneous and well-balanced, and
    switches to cost-balanced LPT + geometry grouping whenever heterogeneity
    materially improves predicted makespan or geometry retention.
    """
    total = len(costs)
    contig = [list(range(lo, hi)) for lo, hi in contiguous_slices(total, n)]
    contig_loads = [_shard_load(s, costs, geom_sets) for s in contig]
    if mode == "contiguous" or (mode == "auto" and not known_any):
        return "contiguous", contig, [round(x, 4) for x in contig_loads]

    bal, bal_loads = balanced_assignments(costs, geom_sets, frame_groups, primary_geoms, n)
    if mode == "balanced":
        return "balanced", bal, bal_loads

    # Auto: adopt balanced if it materially reduces predicted max shard load or
    # eliminates redundant geometry switches on a heterogeneous dataset.
    contig_max = max(contig_loads) if contig_loads else 0.0
    bal_max = max(bal_loads) if bal_loads else 0.0
    all_geoms = set().union(*geom_sets) if geom_sets else set()
    cost_ratio = (max(costs) / min(costs)) if costs and min(costs) > 0 else 1.0
    if bal_max < contig_max * 0.97 or (len(all_geoms) > 1 and bal_max < contig_max - 0.05) \
            or (cost_ratio > 1.15 and bal_max < contig_max - 1e-6):
        return "balanced", bal, bal_loads
    # Even if contiguous shard assignments are already balanced across GPUs,
    # if mixed geometries appear interleaved within shards, grouping within
    # each shard reduces geometry-retention thrashing without moving shards.
    if len(all_geoms) > 1:
        reordered = [_order_shard_by_geometry(s, frame_groups, primary_geoms) for s in contig]
        if reordered != contig:
            return "contiguous-reordered", reordered, [round(x, 4) for x in contig_loads]
    return "contiguous", contig, [round(x, 4) for x in contig_loads]


def preflight(names: list[str]) -> list[str]:
    problems = []
    seen: dict[str, int] = {}
    for i, name in enumerate(names):
        if name in seen:
            problems.append(
                f"duplicate movie in input: {name!r} at rows {seen[name] + 1} and {i + 1}"
            )
        else:
            seen[name] = i

    # Fixed-name artifacts the runner writes into --o. A movie whose output root
    # plus a decoration lands on one of these is overwritten by, or overwrites,
    # a per-run product.
    reserved = {"gain", "corrected_micrographs", "corrected_tilt_series", "logfile",
                "header", "batch", "all_batches"}

    # Canonicalize exactly as the runner and the merger do, BEFORE any collision
    # or decoration check. '/a/x.tif' and 'a/x.tif' have different raw roots but
    # both land at 'a/x.*' beneath the worker output directory, so a raw-root
    # check passes them, the second silently overwrites the first, and the merge
    # then sees one surviving pair satisfying two movies -- PASS on corrupted
    # coverage.
    roots: dict[str, str] = {}
    for name in names:
        root = star_io.worker_relative_root(star_io.output_root(name))
        prior = roots.get(root)
        if prior is not None and prior != name:
            problems.append(
                f"output-name collision: {prior!r} and {name!r} both write {root}.mrc "
                "beneath the worker output directory (getOutputFileNames replaces '.' "
                "with '_' and concatenates onto --o, src/motioncorr_runner.cpp:553)"
            )
        roots.setdefault(root, name)

    plots = {}
    for name in names:
        try:
            plot = star_io.shift_plot_path(name)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if plot.startswith("_workers/"):
            problems.append(f"reserved-namespace collision: {name!r} writes {plot}")
        prior = plots.setdefault(plot, name)
        if prior != name:
            problems.append(f"shift-plot collision: {prior!r} and {name!r} both write {plot}")

    # merge_workers.py stages each worker's fixed-name aggregates under
    # <out>/_workers/w<k>/. A movie whose output root enters that namespace --
    # '_workers/w0/corrected_micrographs' -- is staged to the exact path worker
    # 0's own aggregate is copied to, and the aggregate wins, destroying the
    # per-movie metadata while `produced` still records the path and the merge
    # reports PASS. Such a name cannot be written unquoted, because the STAR
    # reader treats a leading '_' as a label, but a quoted one is accepted.
    for root, name in roots.items():
        if root == "_workers" or root.startswith("_workers/"):
            problems.append(
                f"reserved-namespace collision: {name!r} writes {root}.* into "
                "_workers/, which is where the merge stages each worker's "
                "fixed-name aggregates; the aggregate would overwrite it"
            )

    for root, name in roots.items():
        for decoration in star_io.OUTPUT_DECORATIONS:
            if (root + decoration) in reserved:
                problems.append(
                    f"reserved-name collision: {name!r} writes "
                    f"{root + decoration}.* into the output root, which is a "
                    "fixed-name per-run artifact"
                )

    # One movie's decorated output can be another movie's main output: with
    # --grouping_for_ps, movie 'a' writes a_PS.mrc, which is exactly movie
    # 'a_PS''s corrected image. Whichever runs second wins, silently.
    for root, name in roots.items():
        for decoration in star_io.OUTPUT_DECORATIONS:
            if not decoration:
                continue
            other = roots.get(root + decoration)
            if other is not None and other != name:
                problems.append(
                    f"decorated-output collision: {name!r} writes "
                    f"{root + decoration}.mrc under some options, which is "
                    f"{other!r}'s own output root"
                )
    return problems


def tomography_series(global_block: star_io.Block) -> tuple[list[dict], list[str]]:
    """Expand a tomography global table into per-series movie lists.

    Mirrors what each worker will do with its shard: TomogramSet::read resolves
    every rlnTomoTiltSeriesStarFile against the process cwd and reads block
    data_<rlnTomoName> (src/jaz/tomography/tomogram_set.cpp:84-99), and
    generateSingleMetaDataTable stable-sorts each table by pre-exposure
    (:797-803). The expanded order is therefore the order the joint per-series
    tables must list the corrected images in.
    """
    problems: list[str] = []
    try:
        name_col = global_block.column(star_io.TOMO_NAME_LABEL)
        ref_col = global_block.column(star_io.TOMO_STAR_LABEL)
    except star_io.StarFormatError as exc:
        # Without rlnTomoTiltSeriesStarFile the runner converts the old
        # relion-4.0 layout in memory; nothing here models that conversion.
        return [], [f"tomography input is not in the per-series-file format: {exc}"]

    series = []
    sidecars: dict[str, str] = {}
    for row in global_block.rows:
        name, ref = row.values[name_col], row.values[ref_col]
        post = star_io.pipeline_post(ref)
        sidecar = posixpath.normpath(post.lstrip("/")) if post.strip("/") else ""
        if not sidecar or sidecar == "." or sidecar == ".." or sidecar.startswith("../"):
            problems.append(f"tilt series {name!r}: per-series table {ref!r} would be "
                            "written outside the output directory")
            continue
        prior = sidecars.setdefault(sidecar, name)
        if prior != name:
            problems.append(f"tilt series {prior!r} and {name!r} both write {sidecar}")
            continue
        if sidecar == "corrected_tilt_series.star" or sidecar.startswith("_workers/") \
                or sidecar == "_workers":
            problems.append(f"tilt series {name!r}: {sidecar} is a reserved output path")
            continue
        try:
            # Workers and the aggregate step each reopen this table, and its
            # dose/tilt metadata reaches the published STAR without any
            # cross-check, so the merge revalidates this digest.
            ref_sha256 = hashlib.sha256(Path(ref).read_bytes()).hexdigest()
            table = star_io.parse(ref).block(name)
            movie_col = table.column(star_io.MOVIE_LABEL)
            pre_col = table.column(star_io.PRE_EXPOSURE_LABEL)
            if hashlib.sha256(Path(ref).read_bytes()).hexdigest() != ref_sha256:
                raise OSError("changed while it was being read")
        except (OSError, star_io.StarFormatError) as exc:
            problems.append(f"tilt series {name!r}: cannot read data_{name} from "
                            f"{ref!r} relative to {Path.cwd()}: {exc}")
            continue
        if not table.rows:
            problems.append(f"tilt series {name!r}: {ref!r} has no images")
            continue
        try:
            keyed = [(float(r.values[pre_col]), r.values[movie_col]) for r in table.rows]
        except ValueError as exc:
            problems.append(f"tilt series {name!r}: unreadable pre-exposure: {exc}")
            continue
        if any(not math.isfinite(k) for k, _ in keyed):
            problems.append(f"tilt series {name!r}: non-finite pre-exposure")
            continue
        # std::stable_sort with MdDoubleComparator: ties keep file order.
        movies = [m for _, m in sorted(keyed, key=lambda kv: kv[0])]
        series.append({"name": name, "ref": ref, "ref_path": str(Path(ref).resolve()),
                       "ref_sha256": ref_sha256, "sidecar": sidecar, "movies": movies})
    return series, problems


def sidecar_collisions(series: list[dict], names: list[str]) -> list[str]:
    """A per-series table written over a movie product, in a worker or the merge."""
    roots = {star_io.worker_relative_root(star_io.output_root(m)) for m in names}
    plots = {star_io.shift_plot_path(m) for m in names}
    problems = []
    for s in series:
        if s["sidecar"] in plots or star_io.split_output_path(s["sidecar"], roots):
            problems.append(f"tilt series {s['name']!r}: per-series table {s['sidecar']} "
                            "is also a movie product path")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--star", required=True, help="input movies STAR")
    ap.add_argument("--n", type=int, required=True, help="number of shards")
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--balance-optics", action="store_true")
    ap.add_argument("--prefix", default="shard")
    ap.add_argument("--manifest", default=None,
                    help="where to write the assignment manifest "
                         "(default <outdir>/<prefix>_manifest.json)")
    ap.add_argument("--partition", choices=("auto", "contiguous", "balanced"),
                    default=None,
                    help="how to assign items to shards: contiguous (input order "
                         "slices), balanced (header/size cost LPT + geometry grouping), "
                         "or auto (balanced when heterogeneous inputs are present on "
                         "disk, contiguous otherwise)")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing shard whose content differs; without "
                         "it, a differing shard is refused")
    a = ap.parse_args(argv)

    if a.balance_optics and a.partition:
        ap.error("--partition and --balance-optics are mutually exclusive")
    if a.n < 1:
        print(f"FAIL: --n must be >= 1, got {a.n}", file=sys.stderr)
        return 2

    src = Path(a.star)
    try:
        # One read: the manifest digest, the round-trip check and every shard
        # all describe this snapshot, even if the file is replaced meanwhile.
        data = src.read_bytes()
        star = star_io.parse(src, data)
        tomo = star_io.tomo_global_block(star)
        block = tomo if tomo is not None else star_io.movie_block(star)
    except star_io.StarFormatError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2

    a.input_sha256 = hashlib.sha256(data).hexdigest()
    if star.render() != data.decode():
        print("FAIL: parser did not round-trip the input byte for byte", file=sys.stderr)
        return 2
    return (partition_tomography(a, src, star, block) if tomo is not None
            else partition_movies(a, src, star, block))


def write_shard(a, outdir: Path, k: int, star: star_io.StarFile,
                block: star_io.Block, chunk: list) -> tuple[Path, str] | int:
    target = outdir / f"{a.prefix}_{a.n}way_{k}.star"
    content = star.render_with_rows(block, chunk)
    if target.exists() and target.read_bytes().decode() != content and not a.force:
        print(f"FAIL: {target} exists and differs from the shard this input "
              "produces; refusing to overwrite", file=sys.stderr)
        return 4
    target.write_text(content)

    # Round-trip: the shard the worker will read must parse back to exactly
    # the rows assigned to it, with the same bytes and the same tokens.
    back = star_io.parse(target)
    back_block = (star_io.tomo_global_block(back) if block.name == star_io.TOMO_GLOBAL_BLOCK
                  else star_io.movie_block(back))
    if back_block is None:
        print(f"FAIL: {target} lost its data_global rows", file=sys.stderr)
        return 5
    if [r.raw for r in back_block.rows] != [r.raw for r in chunk] or \
       [r.values for r in back_block.rows] != [r.values for r in chunk]:
        print(f"FAIL: {target} did not round-trip its assigned rows", file=sys.stderr)
        return 5
    if back_block.labels != block.labels:
        print(f"FAIL: {target} label set differs from the input", file=sys.stderr)
        return 5
    return target, content


def report_preflight(problems: list[str]) -> int:
    print(f"FAIL: {len(problems)} preflight problem(s):", file=sys.stderr)
    for p in problems:
        print(f"  {p}", file=sys.stderr)
    return 3


def roots_of(movies: list[str]) -> list[str]:
    return [star_io.worker_relative_root(star_io.output_root(m)) for m in movies]


def finish(a, src: Path, block: star_io.Block, canonical: list[str], shards: list[dict],
           extra: dict, partition_mode: str = "contiguous") -> int:
    assigned = [m for s in shards for m in s["movies"]]
    if partition_mode != "contiguous" and extra.get("input_type") == "spa":
        # Restore input order by original row index, checking the complete
        # permutation independently of the order in which shards were written.
        indexed = sorted((i, movie) for shard in shards
                         for i, movie in zip(shard["input_rows"], shard["movies"]))
        if (len(assigned) != len(canonical) or
                [i for i, _ in indexed] != list(range(len(canonical)))):
            print("FAIL: invalid input row assignment", file=sys.stderr)
            return 5
        assigned = [movie for _, movie in indexed]
    if partition_mode == "contiguous" or extra.get("input_type") == "spa":
        if assigned != canonical:
            print("FAIL: shards do not reproduce the canonical movie order exactly",
                  file=sys.stderr)
            return 5
    else:
        if len(assigned) != len(canonical) or set(assigned) != set(canonical):
            print("FAIL: balanced shards do not form an exact disjoint partition of canonical movies",
                  file=sys.stderr)
            return 5
    outdir = Path(a.outdir)
    manifest = {
        "input_star": str(src),
        "input_sha256": a.input_sha256,
        "movie_block": block.name,
        "labels": block.labels,
        "n_movies": len(canonical),
        "n_shards": a.n,
        "partition": partition_mode,
        "canonical_movies": canonical,
        "canonical_output_roots": roots_of(canonical),
        "shards": shards,
        **extra,
    }
    mpath = Path(a.manifest) if a.manifest else outdir / f"{a.prefix}_manifest.json"
    mpath.write_text(json.dumps(manifest, indent=2) + "\n")

    for s in shards:
        print(f"{s['path']}\t{s['n_movies']}")
    print(f"manifest\t{mpath}")
    print(f"TOTAL\t{len(canonical)}", file=sys.stderr)
    return 0


def partition_tomography(a, src: Path, star: star_io.StarFile,
                         block: star_io.Block) -> int:
    """Shard whole tilt series without splitting any series.

    A tilt series cannot be split, because each worker regenerates its
    per-series table from the series it was given. The manifest's canonical
    movie order is series order, then pre-exposure within each series.
    """
    if a.n > len(block.rows):
        print(f"FAIL: {a.n} shards requested for {len(block.rows)} tilt series; an "
              "empty shard would make a worker claim a device and process nothing",
              file=sys.stderr)
        return 2
    series, problems = tomography_series(block)
    if problems:
        return report_preflight(problems)
    canonical = [m for s in series for m in s["movies"]]
    problems = preflight(canonical) or sidecar_collisions(series, canonical)
    if problems:
        return report_preflight(problems)

    if a.partition is None:
        assignments = [list(range(lo, hi)) for lo, hi in contiguous_slices(len(block.rows), a.n)]
        part_mode = "contiguous"
        shard_loads = None
    else:
        star_dir = src.resolve().parent
        series_costs: list[float] = []
        series_geoms: list[frozenset] = []
        series_fgs: list[tuple | None] = []
        series_prim: list[tuple | None] = []
        known_any = False
        for s in series:
            profs = [inspect_movie(m, star_dir) for m in s["movies"]]
            if any(p.known for p in profs):
                known_any = True
            geoms = frozenset(p.geometry for p in profs if p.geometry is not None)
            cost = sum(p.cost for p in profs) + GEOM_SWITCH_COST * max(0, len(geoms) - 1)
            series_costs.append(cost)
            series_geoms.append(geoms)
            series_fgs.append(profs[0].frame_group if profs else None)
            series_prim.append(profs[0].geometry if profs else None)

        part_mode, assignments, shard_loads = choose_partition(
            a.partition, known_any, series_costs, series_geoms, series_fgs, series_prim, a.n)

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    shards = []
    for k, indices in enumerate(assignments):
        chunk = [block.rows[i] for i in indices]
        written = write_shard(a, outdir, k, star, block, chunk)
        if isinstance(written, int):
            return written
        target, content = written
        mine = [series[i] for i in indices]
        movies = [m for s in mine for m in s["movies"]]
        shards.append({
            "index": k,
            "path": str(target),
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "n_movies": len(movies),
            "first_input_row": min(indices),
            **({"input_rows": indices} if part_mode != "contiguous" or shard_loads else {}),
            **({"estimated_cost": shard_loads[k]} if shard_loads else {}),
            "movies": movies,
            "output_roots": roots_of(movies),
            "series": [s["name"] for s in mine],
            "sidecars": [s["sidecar"] for s in mine],
        })
    return finish(a, src, block, canonical, shards,
                  {"input_type": "tomography", "tomography": {"series": series},
                   **({"estimated_shard_loads": shard_loads} if shard_loads else {})},
                  partition_mode=part_mode)


def partition_movies(a, src: Path, star: star_io.StarFile, block: star_io.Block) -> int:
    rows = block.rows
    if not rows:
        print(f"FAIL: {src} has no movie rows", file=sys.stderr)
        return 2
    if a.n > len(rows):
        print(f"FAIL: {a.n} shards requested for {len(rows)} movies; an empty shard "
              "would make a worker claim a device and process nothing", file=sys.stderr)
        return 2

    names_col = block.column(star_io.MOVIE_LABEL)
    canonical = [r.values[names_col] for r in rows]
    problems = preflight(canonical)
    if problems:
        return report_preflight(problems)

    if a.partition is None:
        groups: dict[str, list[int]] = {}
        if a.balance_optics and star_io.OPTICS_GROUP_LABEL in block.labels:
            col = block.column(star_io.OPTICS_GROUP_LABEL)
            for i, row in enumerate(rows):
                groups.setdefault(row.values[col], []).append(i)
        balanced = len(groups) > 1 and a.n > 1
        if balanced:
            # Carry the cursor between groups so even many small groups cannot
            # leave a worker empty or overload the first worker with remainders.
            assignments = [[] for _ in range(a.n)]
            cursor = 0
            for group in groups.values():
                for i in group:
                    assignments[cursor].append(i)
                    cursor = (cursor + 1) % a.n
            for indices in assignments:
                indices.sort()
        else:
            assignments = [list(range(lo, hi)) for lo, hi in contiguous_slices(len(rows), a.n)]
        part_mode = "balanced-optics" if balanced else "contiguous"
        shard_loads = None
    else:
        star_dir = src.resolve().parent
        profs = [inspect_movie(m, star_dir) for m in canonical]
        known_any = any(p.known for p in profs)
        costs = [p.cost for p in profs]
        geom_sets = [frozenset((p.geometry,)) if p.geometry is not None else frozenset()
                     for p in profs]
        frame_groups = [p.frame_group for p in profs]
        primary_geoms = [p.geometry for p in profs]
        part_mode, assignments, shard_loads = choose_partition(
            a.partition, known_any, costs, geom_sets, frame_groups, primary_geoms, a.n)

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    shards = []
    for k, indices in enumerate(assignments):
        chunk = [rows[i] for i in indices]
        written = write_shard(a, outdir, k, star, block, chunk)
        if isinstance(written, int):
            return written
        target, content = written
        movies = [r.values[names_col] for r in chunk]
        shards.append({
            "index": k,
            "path": str(target),
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "n_movies": len(chunk),
            "first_input_row": min(indices),
            **({"input_rows": indices} if part_mode != "contiguous" or shard_loads else {}),
            **({"estimated_cost": shard_loads[k]} if shard_loads else {}),
            "movies": movies,
            "output_roots": roots_of(movies),
        })
    return finish(a, src, block, canonical, shards,
                  {"input_type": "spa", **({"estimated_shard_loads": shard_loads} if shard_loads else {})},
                  partition_mode=part_mode)


if __name__ == "__main__":
    sys.exit(main())
