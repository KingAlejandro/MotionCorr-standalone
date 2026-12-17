"""Content digests of worker outputs, bound to the file state they describe.

A digest is recorded together with the file's stat key (device, inode, size,
mtime, ctime). Any later write to the file changes its mtime and ctime, and a
replacement changes the inode, so a later reader whose stat key matches the
recorded one can reuse the digest instead of reading the bytes again. ctime
cannot be set from userspace, so restoring mtime with utimensat after a
rewrite does not restore the key.

Workers close MRC files before publishing STAR markers. Digest reuse assumes
no later writes via a shared writable mmap, which can bypass ctime updates.

Two details keep that inference sound:

* The file must not change while it is read. Every digest is taken between an
  fstat before and after the read, and both must equal the key recorded when
  the file was first listed.
* Timestamps are taken from a coarse clock. A write in the same clock tick as
  the file's last recorded change would leave ctime unchanged, so before any
  file is read, `ctime_barrier` waits until a probe on the same filesystem gets
  a ctime later than every listed file's. From then on, any write to a listed
  file produces a ctime later than the one recorded for it.

hashlib releases the GIL for large updates, so a thread pool hashes in
parallel. Pool threads inherit the creating thread's CPU affinity on Linux.
"""

from __future__ import annotations

import hashlib
import os
import queue
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CHUNK = 1 << 20
# Written into each worker directory by run_multi_gpu.py, not by the worker.
LAUNCHER_FILES = frozenset({"launcher.console.log", "command.json"})
BARRIER_TIMEOUT_S = 5.0
_HAS_FILE_DIGEST = hasattr(hashlib, "file_digest")


class FileChanged(Exception):
    """The file's stat key moved while, or since, it was listed."""


def stat_key(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def hash_file(path: Path, key: list[int]) -> str:
    """sha256 of `path`, which must still have stat key `key` before and after."""
    with open(path, "rb") as fh:
        if stat_key(os.fstat(fh.fileno())) != key:
            raise FileChanged(f"{path} changed after it was listed")
        if _HAS_FILE_DIGEST:
            digest = hashlib.file_digest(fh, "sha256")
        else:
            digest = hashlib.sha256()
            for chunk in iter(lambda: fh.read(CHUNK), b""):
                digest.update(chunk)
        if stat_key(os.fstat(fh.fileno())) != key:
            raise FileChanged(f"{path} changed while it was read")
    return digest.hexdigest()


def copy_with_digest(src: Path, dst: Path, key: list[int]) -> str:
    """Copy src to a new dst, hashing the bytes copied; then copy metadata.

    The source must keep stat key `key` for the whole copy, so the digest
    describes both the source state and the bytes written.
    """
    digest = hashlib.sha256()
    with open(src, "rb") as fin:
        if stat_key(os.fstat(fin.fileno())) != key:
            raise FileChanged(f"{src} changed after it was listed")
        with open(dst, "xb") as fout:
            for chunk in iter(lambda: fin.read(CHUNK), b""):
                digest.update(chunk)
                fout.write(chunk)
        if stat_key(os.fstat(fin.fileno())) != key:
            raise FileChanged(f"{src} changed while it was copied")
    shutil.copystat(src, dst)
    return digest.hexdigest()


def ctime_barrier(probe_dir: Path, after_ns: int, devices: set[int],
                  timeout: float = BARRIER_TIMEOUT_S) -> float:
    """Wait until a new write on probe_dir's filesystem gets ctime > after_ns.

    Returns the seconds waited. Raises RuntimeError if the files span another
    filesystem, whose clock this probe cannot order, or if the timestamp does
    not advance within `timeout` (for example a file dated in the future).
    """
    t0 = time.monotonic()
    fd, name = tempfile.mkstemp(prefix=".ctime-probe-", dir=probe_dir)
    try:
        dev = os.fstat(fd).st_dev
        if devices - {dev}:
            raise RuntimeError(f"files span filesystems {sorted(devices)}; the probe in "
                               f"{probe_dir} can only order timestamps on {dev}")
        while True:
            os.write(fd, b"x")
            if os.fstat(fd).st_ctime_ns > after_ns:
                return time.monotonic() - t0
            if time.monotonic() - t0 > timeout:
                raise RuntimeError(f"file timestamps in {probe_dir} did not advance past "
                                   f"{after_ns} within {timeout} s")
            time.sleep(0.001)
    finally:
        os.close(fd)
        os.unlink(name)


def pool_size(cpus: set[int] | None = None) -> int:
    if cpus:
        return max(1, min(32, len(cpus)))
    try:
        n = len(os.sched_getaffinity(0))
    except AttributeError:
        n = os.cpu_count() or 1
    return max(1, min(32, n))


def pin_current_thread(cpus: set[int] | None) -> None:
    if cpus and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, cpus)


def iter_files(root: Path, *, skip: frozenset[str] = frozenset(),
               skip_dirs: frozenset[str] = frozenset()) -> list[tuple[str, Path, os.stat_result]]:
    """Fast recursive os.scandir walk returning sorted (rel, path, stat) for files."""
    found: list[tuple[str, Path, os.stat_result]] = []
    root_str = str(root)
    stack = [(root_str, "")]
    while stack:
        cur_dir, prefix = stack.pop()
        # An unreadable directory must not look like a complete empty one.
        # Worker products are regular files, never links to outside trees.
        with os.scandir(cur_dir) as it:
            for entry in it:
                rel = prefix + entry.name
                if entry.is_symlink():
                    raise FileChanged(f"unexpected symlink in worker output: {rel}")
                if entry.is_dir(follow_symlinks=False):
                    if not prefix and entry.name in skip_dirs:
                        continue
                    stack.append((entry.path, rel + "/"))
                elif rel not in skip:
                    if not entry.is_file(follow_symlinks=False):
                        raise FileChanged(f"unexpected non-file in worker output: {rel}")
                    found.append((rel, Path(entry.path), entry.stat(follow_symlinks=False)))
    found.sort(key=lambda item: item[0])
    return found


def digest_tree(root: Path, probe_dir: Path, *, skip: frozenset[str] = frozenset(),
                cpus: set[int] | None = None,
                stop: threading.Event | None = None,
                pre_digests: dict[str, dict] | None = None) -> dict[str, dict]:
    """{relative path: {"sha256", "key"} or {"error"}} for every file under root.

    Pins the calling thread to `cpus` first, so the hashing pool runs there.
    Raises RuntimeError if the barrier fails or `stop` is set, because a
    partial record would read as "file appeared after exit" downstream.

    When `pre_digests` supplies an entry whose stat key matches the current
    exit-time stat key AND whose digest was taken after a ctime barrier on the
    same filesystem (`barrier_passed=True`), that sha256 is reused without
    re-reading the file. Any file that moved or was not pre-digested is hashed
    fresh here.
    """
    pin_current_thread(cpus)
    keys: dict[str, list[int]] = {}
    records: dict[str, dict] = {}
    for rel, path, st in iter_files(root, skip=skip):
        try:
            keys[rel] = stat_key(st)
        except OSError as exc:
            records[rel] = {"error": f"{type(exc).__name__}: {exc}"}
    if keys:
        ctime_barrier(probe_dir, max(k[4] for k in keys.values()),
                      {k[0] for k in keys.values()})

    to_hash: list[str] = []
    for rel in sorted(keys):
        cached = pre_digests.get(rel) if pre_digests else None
        if (cached is not None and cached.get("barrier_passed") is True
                and cached.get("key") == keys[rel]
                and isinstance(cached.get("sha256"), str)):
            records[rel] = {"sha256": cached["sha256"], "key": keys[rel], "reused": True}
        else:
            to_hash.append(rel)

    def one(rel: str) -> tuple[str, dict]:
        if stop is not None and stop.is_set():
            return rel, {"error": "stopped"}
        try:
            return rel, {"sha256": hash_file(root / rel, keys[rel]), "key": keys[rel]}
        except (OSError, FileChanged) as exc:
            return rel, {"error": f"{type(exc).__name__}: {exc}"}

    if to_hash:
        workers = min(len(to_hash), pool_size(cpus))
        if workers <= 1:
            for rel in to_hash:
                r, rec = one(rel)
                records[r] = rec
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                records.update(pool.map(one, to_hash))
    if stop is not None and stop.is_set():
        raise RuntimeError("stopped before every output was digested")
    return records


# Per-movie bulk MRC decorations already closed before <root>.star is created.
_PRE_DIGEST_SUFFIXES = (".mrc", "_noDW.mrc", "_EVN.mrc", "_ODD.mrc", "_PS.mrc")


class IncrementalDigester(threading.Thread):
    """Pre-digest completed movie outputs while workers continue processing.

    Every cached entry is taken ONLY after `ctime_barrier` proves the
    filesystem clock passed the file's ctime, and `hash_file` proves the stat
    key matched before and after the read. At worker exit `digest_tree` checks
    every file's stat key after its own exit `ctime_barrier`, reusing the
    pre-digest only on an exact stat-key match and re-hashing otherwise.
    Errors here are advisory and simply omit the cache entry so `digest_tree`
    performs the authoritative fail-closed hash at worker exit.
    """

    def __init__(self, probe_dir: Path, cpus: set[int] | None = None):
        super().__init__(daemon=True)
        self.probe_dir = probe_dir
        self.cpus = cpus
        self._queue: queue.SimpleQueue[tuple[int, Path, str] | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._cache: dict[int, dict[str, dict]] = {}
        self._exited: set[int] = set()
        self._stop_event = threading.Event()

    def enqueue_movie(self, worker_index: int, wdir: Path, output_root: str) -> None:
        if self._stop_event.is_set():
            return
        self._queue.put((worker_index, wdir, output_root))

    def mark_worker_exited(self, worker_index: int) -> None:
        with self._lock:
            self._exited.add(worker_index)

    def snapshot(self, worker_index: int) -> dict[str, dict]:
        with self._lock:
            return dict(self._cache.get(worker_index, {}))

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)

    def run(self) -> None:
        try:
            pin_current_thread(self.cpus)
        except OSError:
            pass
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None:
                break
            batch = [item]
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self._stop_event.set()
                    break
                batch.append(nxt)
            if self._stop_event.is_set():
                break

            candidates: list[tuple[int, Path, str, Path, list[int]]] = []
            with self._lock:
                exited = set(self._exited)
            for worker_index, wdir, output_root in batch:
                if worker_index in exited:
                    continue
                for suffix in _PRE_DIGEST_SUFFIXES:
                    rel = output_root + suffix
                    p = wdir / rel
                    try:
                        if p.is_symlink():
                            continue
                        st = p.stat()
                    except OSError:
                        continue
                    candidates.append((worker_index, wdir, rel, p, stat_key(st)))
            if not candidates:
                continue
            try:
                ctime_barrier(
                    self.probe_dir,
                    max(c[4][4] for c in candidates),
                    {c[4][0] for c in candidates},
                )
            except (OSError, RuntimeError):
                continue

            for worker_index, _wdir, rel, p, key in candidates:
                if self._stop_event.is_set():
                    break
                with self._lock:
                    if worker_index in self._exited:
                        continue
                try:
                    sha = hash_file(p, key)
                except (OSError, FileChanged):
                    continue
                with self._lock:
                    self._cache.setdefault(worker_index, {})[rel] = {
                        "sha256": sha,
                        "key": key,
                        "barrier_passed": True,
                    }
