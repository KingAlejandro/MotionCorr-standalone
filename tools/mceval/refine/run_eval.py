#!/usr/bin/env python3
"""Engine-agnostic RELION 5 real-refinement benchmark runner and analyzer.

Primary tier (unbiased per-arm refinement):
  1. CTFFIND 4.1 on each arm's 24 unweighted (_noDW.mrc) micrographs (job003 params).
  2. Re-extract DW micrographs (.mrc) at job029 coordinates only (job018 box/rescale/norm;
     all v1 origins, Euler angles, CTFs, and CtfRefine optics aberrations stripped).
  3. relion_refine_mpi --auto_refine --split_random_halves from the shared Class3D
     reference (low-passed to --ini_high, default 50 A, --firstiter_cc) with an explicit
     --random_seed identical across arms.
  4. relion_postprocess with MaskCreate/job020/mask.mrc, mtf_k2_200kV.star, --auto_bfac.
  5. 24-fold leave-one-movie-out (LOMO) jackknife using each arm's OWN refined poses
     (fixed-pose relion_reconstruct --ctf --sym D2 --pad 2 per fold).

Secondary tier (cheaper fixed-pose screening, biased toward v1):
  - Fixed Refine3D/job029/run_data.star + CtfFind/job003/micrographs_ctf.star,
    evaluated both unregistered and with smooth 6-parameter quadratic micrograph-only
    origin registration (no micrograph pixel edits).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .common import (
    BG_RADIUS_PX,
    DEFAULT_BAND_A,
    DEFAULT_FSC_FLOOR,
    EXTRACT_SIZE_PX,
    EXTRACTED_ANGPIX,
    FSC_BANDS_A,
    MOVIE_IDS,
    MOVIE_STEMS,
    PROBE_RES_A,
    SCALE_SIZE_PX,
    TUTORIAL_AMP_CONTRAST,
    TUTORIAL_ANGPIX,
    TUTORIAL_CS,
    TUTORIAL_VOLTAGE,
    movie_id_from_path,
    read_mrc_2d,
    read_star_loop,
    rewrite_ctf_micrograph_suffix,
    sha256_file,
    strip_v1_priors_and_aberrations,
    validate_arm_dir,
    write_star_table,
)
from .protocol import load_protocol

from .metrics import (
    FSC_COL,
    RES_COL,
    compute_rho,
    evaluate_controls,
    extract_endpoints,
    jackknife_stats,
    paired_seed_stats,
    parse_postprocess_star,
)

DEFAULT_PRE = Path("/home/alex/relion-container-tests/data/spa-relion50-precalculated/extracted")
DEFAULT_RELION_BASE = Path("/home/alex/relion-container-tests")
DEFAULT_STOCK_SIF = Path(
    "/home/alex/relion-container-tests/sifs/relion-5.1.0-cuda12.8-sm80-full-plus-tomo-r2.sif"
)
DEFAULT_REFERENCE = "Class3D/job016/run_it025_class002_box256.mrc"
DEFAULT_MASK = "MaskCreate/job020/mask.mrc"
DEFAULT_MTF = "mtf_k2_200kV.star"


def _resolve_sif(sif: Optional[Path] = None) -> Path:
    if sif is not None:
        return sif
    env_sif = os.environ.get("RELION_CONTAINER_IMAGE")
    if env_sif:
        return Path(env_sif)
    return DEFAULT_STOCK_SIF


def _apptainer_cmd(
    scratch: Path,
    inner_cmd: Sequence[str],
    sif: Optional[Path] = None,
    relion_base: Path = DEFAULT_RELION_BASE,
    pwd: Optional[Path] = None,
    env_extra: Optional[Dict[str, str]] = None,
) -> List[str]:
    resolved = _resolve_sif(sif)
    binds = [f"{relion_base}:{relion_base}", f"{scratch}:{scratch}"]
    # Ensure apptainer exec --cleanenv receives explicit --env overrides (e.g. CUDA_VISIBLE_DEVICES).
    cmd = [
        "apptainer", "exec", "--cleanenv", "--nv",
        *(arg for b in binds for arg in ("--bind", b)),
        "--env", f"TORCH_HOME={relion_base}/cache/torch",
        "--env", f"XDG_CACHE_HOME={relion_base}/cache/xdg",
        "--env", f"MPLCONFIGDIR={relion_base}/cache/matplotlib",
        "--env", f"HOME={relion_base}/cache/home",
        "--env", f"TMPDIR={relion_base}/tmp/alex/manual",
    ]
    if env_extra:
        for k, v in env_extra.items():
            cmd.extend(["--env", f"{k}={v}"])
    if pwd is not None:
        cmd.extend(["--pwd", str(pwd)])
    cmd.append(str(resolved))
    cmd.extend(inner_cmd)
    return cmd


def _run_in_container(
    scratch: Path,
    proj: Path,
    inner_cmd: Sequence[str],
    log_path: Path,
    sif: Optional[Path] = None,
    env_extra: Optional[Dict[str, str]] = None,
    lock_file: Optional[Path] = None,
    cpu_range: Optional[str] = None,
) -> Tuple[int, float]:
    quiet = os.environ.get('MCEVAL_QUIET_REQUEST')
    while quiet and Path(quiet).exists():
        time.sleep(10)
    cmd = _apptainer_cmd(scratch, inner_cmd, sif=sif, pwd=proj, env_extra=env_extra)
    if cpu_range:
        cmd = ["taskset", "-c", cpu_range, *cmd]
    if lock_file is not None:
        cmd = ["flock", str(lock_file), *cmd]
    env = os.environ.copy()
    tmp_dir = scratch / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env["APPTAINER_TMPDIR"] = str(tmp_dir)
    if env_extra:
        env.update(env_extra)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    with open(log_path, "w") as fh:
        proc = subprocess.Popen(cmd, cwd=proj, env=env, stdout=fh, stderr=subprocess.STDOUT)
        observed = []
        gpu = (env_extra or {}).get('CUDA_VISIBLE_DEVICES')
        expected = None
        expected_cpus = None
        if cpu_range:
            expected_cpus = set()
            for part in cpu_range.split(','):
                bounds = part.split('-')
                expected_cpus.update(range(int(bounds[0]), int(bounds[-1])+1))
        if gpu is not None:
            expected = subprocess.check_output(['nvidia-smi', '-i', gpu,
                '--query-gpu=uuid', '--format=csv,noheader'], text=True).strip()
        while proc.poll() is None:
            if gpu is not None:
                snapshot = subprocess.check_output(['nvidia-smi',
                    '--query-compute-apps=pid,gpu_uuid,process_name', '--format=csv,noheader'], text=True)
                for row in snapshot.splitlines():
                    parts = row.split(',')
                    if len(parts) < 2:
                        continue
                    pid = int(parts[0].strip())
                    ancestor = pid
                    while ancestor > 1 and ancestor != proc.pid:
                        try:
                            status = Path(f'/proc/{ancestor}/status').read_text()
                            ancestor = int(re.search(r'^PPid:\s+(\d+)', status, re.M).group(1))
                        except (OSError, AttributeError):
                            ancestor = 0
                    if ancestor == proc.pid:
                        try:
                            actual_cpus = sorted(os.sched_getaffinity(pid))
                        except ProcessLookupError:
                            continue
                        record = {'pid': pid, 'gpu_uuid': parts[1].strip(),
                                  'cpu_allowed': actual_cpus}
                        if record not in observed:
                            observed.append(record)
            try:
                proc.wait(timeout=1 if gpu is not None else 10)
            except subprocess.TimeoutExpired:
                pass
        if gpu is not None:
            log_path.with_suffix('.gpu.json').write_text(json.dumps(
                {'expected_uuid': expected, 'expected_cpus': sorted(expected_cpus) if expected_cpus else None, 'compute_apps': observed}, indent=2) + '\n')
            if proc.returncode == 0 and (not observed or any(r['gpu_uuid'] != expected for r in observed)):
                raise RuntimeError(f'GPU execution not verified for {log_path}: {observed}')
            if proc.returncode == 0 and expected_cpus is not None and any(
                not set(record['cpu_allowed']).issubset(expected_cpus) for record in observed
            ):
                raise RuntimeError(f'CPU affinity escaped the allocation for {log_path}: {observed}')
    wall = time.monotonic() - t0
    return int(proc.returncode), wall


def _link(dst: Path, target: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    dst.symlink_to(target)


def setup_project(scratch: Path, arm: str, arm_dir: Path, pre_dir: Path = DEFAULT_PRE) -> Path:
    """Create an isolated RELION project dir where only micrograph symlinks differ."""
    protocol = load_protocol(scratch)

    # Hash-verify so the images refined are the ones provenance.json describes.
    validate_arm_dir(arm_dir, verify_hashes=True, movie_stems=protocol.movie_stems)
    if (scratch / 'protocol.json').exists():
        proj = scratch / 'proj' / arm
        proj.mkdir(parents=True, exist_ok=True)
        for stem in protocol.movie_stems:
            for suffix in ('.mrc', '_noDW.mrc'):
                _link(proj / 'MotionCorr/job002/Movies' / (stem + suffix), arm_dir / (stem + suffix))
        assets = Path(protocol.assets)
        for rel in (protocol.reference, protocol.mask, protocol.mtf):
            if rel:
                _link(proj / rel, assets / rel)
        strip_v1_priors_and_aberrations(assets / protocol.coordinates,
            proj / 'job029_coords_only.star', pixel_size_out=protocol.extracted_angpix)
        # Custom protocols describe one common microscope/optics group. Rebuild
        # its optics instead of retaining deposited group names or calibration.
        coords_path = proj / 'job029_coords_only.star'
        cols, rows = read_star_loop(coords_path, 'particles')
        if '_rlnOpticsGroup' not in cols:
            cols.append('_rlnOpticsGroup')
            rows = [row + ['1'] for row in rows]
        else:
            gi = cols.index('_rlnOpticsGroup')
            for row in rows:
                row[gi] = '1'
        opt_cols = ['_rlnOpticsGroupName', '_rlnOpticsGroup',
            '_rlnMicrographOriginalPixelSize', '_rlnVoltage',
            '_rlnSphericalAberration', '_rlnAmplitudeContrast',
            '_rlnImagePixelSize', '_rlnImageSize', '_rlnImageDimensionality']
        opt_row = ['opticsGroup1', '1', str(protocol.angpix), str(protocol.voltage),
            str(protocol.cs), str(protocol.amplitude_contrast),
            str(protocol.extracted_angpix), str(protocol.scale_size), '2']
        coords_path.write_text(write_star_table('optics', opt_cols, [opt_row]) +
            '\n' + write_star_table('particles', cols, rows))
        return proj
    proj = scratch / "proj" / arm
    for sub in (
        "MotionCorr/job002/Movies",
        "CtfFind/job003",
        "Refine3D/job019",
        "Refine3D/job029",
        "MaskCreate/job020",
        "Class3D/job016",
    ):
        (proj / sub).mkdir(parents=True, exist_ok=True)
    for stem in protocol.movie_stems:
        _link(proj / "MotionCorr/job002/Movies" / f"{stem}.mrc", arm_dir / f"{stem}.mrc")
        _link(proj / "MotionCorr/job002/Movies" / f"{stem}_noDW.mrc", arm_dir / f"{stem}_noDW.mrc")
    for rel in (
        "CtfFind/job003/micrographs_ctf.star",
        "Refine3D/job019/run_data.star",
        "Refine3D/job029/run_data.star",
        "MaskCreate/job020/mask.mrc",
        "Class3D/job016/run_it025_class002_box256.mrc",
        "mtf_k2_200kV.star",
    ):
        _link(proj / rel, pre_dir / rel)
    # Strip v1 priors & CtfRefine optics aberrations once per project.
    strip_v1_priors_and_aberrations(
        pre_dir / "Refine3D/job029/run_data.star",
        proj / "job029_coords_only.star",
        pixel_size_out=protocol.extracted_angpix,
    )
    return proj


def _write_mics_star(proj: Path, out_star: Path, suffix: str) -> None:
    """Write dataset micrographs and optics."""
    protocol = load_protocol(proj.parent.parent)

    lines = [
        "",
        "# version 30001",
        "",
        "data_optics",
        "",
        "loop_",
        "_rlnOpticsGroupName #1",
        "_rlnOpticsGroup #2",
        "_rlnMtfFileName #3",
        "_rlnMicrographOriginalPixelSize #4",
        "_rlnVoltage #5",
        "_rlnSphericalAberration #6",
        "_rlnAmplitudeContrast #7",
        "_rlnMicrographPixelSize #8",
        f"opticsGroup1 1 {protocol.mtf or 'None'} {protocol.angpix:.6f} {protocol.voltage:.6f} "
        f"{protocol.cs:.6f} {protocol.amplitude_contrast:.6f} {protocol.angpix:.6f}",
        "",
        "# version 30001",
        "",
        "data_micrographs",
        "",
        "loop_",
        "_rlnMicrographName #1",
        "_rlnOpticsGroup #2",
    ]
    for stem in protocol.movie_stems:
        lines.append(f"MotionCorr/job002/Movies/{stem}{suffix} 1")
    out_star.write_text("\n".join(lines) + "\n")


def run_ctffind(
    scratch: Path,
    arm: str,
    cpu_range: str = "96-119",
    ctf_threads: int = 8,
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run CTFFIND 4.1 on each arm's 24 unweighted (_noDW.mrc) micrographs."""
    protocol = load_protocol(scratch)

    proj = scratch / "proj" / arm
    logs = scratch / "logs" / arm
    _write_mics_star(proj, proj / "mics_noDW.star", suffix="_noDW.mrc")

    ctf_dir = proj / "CtfFind_arm"
    if ctf_dir.exists():
        shutil.rmtree(ctf_dir)
    ctf_dir.mkdir(parents=True)

    ctf_rc, ctf_s = _run_in_container(
        scratch, proj,
        [
            "relion_run_ctffind",
            "--i", "mics_noDW.star",
            "--o", "CtfFind_arm/",
            "--Box", "512",
            "--ResMin", "30",
            "--ResMax", "5",
            "--dFMin", str(protocol.defocus_min),
            "--dFMax", str(protocol.defocus_max),
            "--FStep", "500",
            "--dAst", "100",
            "--ctffind_exe", "/usr/local/bin/ctffind",
            "--ctfWin", "-1",
            "--is_ctffind4",
            "--fast_search",
            "--j", str(ctf_threads),
        ],
        logs / "ctffind.log",
        sif=sif,
        cpu_range=cpu_range,
    )
    if ctf_rc != 0:
        raise RuntimeError(f"[{arm}] ctffind failed rc={ctf_rc}; see {logs / 'ctffind.log'}")

    n_rewritten = rewrite_ctf_micrograph_suffix(
        ctf_dir / "micrographs_ctf.star",
        ctf_dir / "micrographs_ctf_DW.star",
        old_suffix="_noDW.mrc",
        new_suffix=".mrc",
    )
    if n_rewritten != len(protocol.movie_stems):
        raise RuntimeError(f"[{arm}] Expected {len(protocol.movie_stems)} CTF rows, rewrote {n_rewritten}")

    info = {
        "arm": arm,
        "ctffind_rc": ctf_rc,
        "ctffind_wall_s": round(ctf_s, 2),
        "n_mics": n_rewritten,
    }
    print(f"[ctffind] {arm}: {n_rewritten} mics (wall={ctf_s:.1f}s)", flush=True)
    return info


def run_extract(
    scratch: Path,
    arm: str,
    cpu_range: str = "96-119",
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Re-extract DW micrographs (.mrc) at stripped job029 coordinates."""
    protocol = load_protocol(scratch)

    proj = scratch / "proj" / arm
    logs = scratch / "logs" / arm
    ext_dir = proj / "Extract_arm"
    if ext_dir.exists():
        shutil.rmtree(ext_dir)
    ext_dir.mkdir(parents=True)

    coordinate_columns, _ = read_star_loop(proj / 'job029_coords_only.star', 'particles')
    ext_rc, ext_s = _run_in_container(
        scratch, proj,
        [
            "relion_preprocess",
            "--i", "CtfFind_arm/micrographs_ctf_DW.star",
            "--reextract_data_star", "job029_coords_only.star",
            "--part_star", "Extract_arm/particles.star",
            "--pick_star", "Extract_arm/extractpick.star",
            "--part_dir", "Extract_arm/",
            "--extract",
            "--extract_size", str(protocol.extract_size),
            *(["--minimum_pick_fom", "-3"] if "_rlnAutopickFigureOfMerit" in coordinate_columns else []),
            "--scale", str(protocol.scale_size),
            "--norm",
            "--bg_radius", str(protocol.bg_radius),
            "--white_dust", "-1",
            "--black_dust", "-1",
            "--invert_contrast",
        ],
        logs / "extract.log",
        sif=sif,
        cpu_range=cpu_range,
    )
    if ext_rc != 0:
        raise RuntimeError(f"[{arm}] extract failed rc={ext_rc}; see {logs / 'extract.log'}")

    _, p_rows = read_star_loop(ext_dir / "particles.star", "particles")
    info = {
        "arm": arm,
        "extract_rc": ext_rc,
        "extract_wall_s": round(ext_s, 2),
        "n_particles": len(p_rows),
    }
    print(f"[extract] {arm}: {len(p_rows)} parts (wall={ext_s:.1f}s)", flush=True)
    return info


def run_ctffind_and_extract(
    scratch: Path,
    arm: str,
    cpu_range: str = "96-119",
    ctf_threads: int = 8,
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Primary tier: CTFFIND4 on _noDW.mrc, then extract DW .mrc at job029 coordinates."""
    c = run_ctffind(scratch, arm, cpu_range=cpu_range, ctf_threads=ctf_threads, sif=sif)
    e = run_extract(scratch, arm, cpu_range=cpu_range, sif=sif)
    return {**c, **e}


def run_refine_seed(
    scratch: Path,
    arm: str,
    seed: int,
    gpu_index: int = 3,
    lock_file: Path = Path("/tmp/motioncorr-gpu3-correctness.lock"),
    cpu_range: str = "72-119",
    threads: int = 6,
    ini_high: Optional[float] = None,
    pad: int = 2,
    healpix_order: int = 2,
    auto_local_healpix_order: int = 4,
    cleanup_iter_maps: bool = True,
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run one 3D auto-refine + postprocess with explicit --random_seed."""
    protocol = load_protocol(scratch)
    ini_high = protocol.ini_high if ini_high is None else ini_high

    proj = scratch / "proj" / arm
    tag = f"seed{seed}"
    ref_dir = proj / f"Refine_{tag}"
    pp_dir = proj / f"PostProcess_{tag}"
    logs = scratch / "logs" / arm
    if ref_dir.exists():
        shutil.rmtree(ref_dir)
    if pp_dir.exists():
        shutil.rmtree(pp_dir)
    ref_dir.mkdir(parents=True)
    pp_dir.mkdir(parents=True)

    refine_cmd = [
        # Preserve the outer taskset allocation; Open MPI otherwise rebinds
        # ranks to whole sockets outside the requested CPU range.
        "mpirun", "--bind-to", "none", "-n", "3", "relion_refine_mpi",
        "--o", f"Refine_{tag}/run",
        "--auto_refine",
        "--split_random_halves",
        "--i", "Extract_arm/particles.star",
        "--ref", protocol.reference,
        "--firstiter_cc",
        "--ini_high", str(ini_high),
        "--dont_combine_weights_via_disc",
        "--preread_images",
        "--pool", "30",
        "--pad", str(pad),
        "--auto_ignore_angles",
        "--auto_resol_angles",
        "--ctf",
        "--particle_diameter", str(protocol.diameter),
        "--flatten_solvent",
        "--zero_mask",
        "--oversampling", "1",
        "--healpix_order", str(healpix_order),
        "--auto_local_healpix_order", str(auto_local_healpix_order),
        "--offset_range", "5",
        "--offset_step", "2",
        "--sym", protocol.symmetry,
        "--low_resol_join_halves", "40",
        "--norm",
        "--scale",
        "--j", str(threads),
        "--gpu", "0",
        "--random_seed", str(seed),
    ]
    env_extra = {
        "CUDA_VISIBLE_DEVICES": str(gpu_index),
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    }
    rc, ref_s = _run_in_container(
        scratch, proj, refine_cmd, logs / f"refine_{tag}.log",
        sif=sif, env_extra=env_extra, lock_file=lock_file, cpu_range=cpu_range,
    )
    if rc != 0:
        raise RuntimeError(f"[{arm}/{tag}] refine failed rc={rc}; see {logs / f'refine_{tag}.log'}")

    pp_cmd = [
        "relion_postprocess",
        "--i", f"Refine_{tag}/run_half1_class001_unfil.mrc",
        "--o", f"PostProcess_{tag}/postprocess",
        "--mask", protocol.mask,
        "--angpix", f"{protocol.extracted_angpix:.6f}",
        "--mtf", protocol.mtf,
        "--mtf_angpix", f"{protocol.angpix:.6f}",
        "--auto_bfac",
        "--autob_lowres", "10",
    ]
    if not protocol.mtf:
        i = pp_cmd.index("--mtf")
        del pp_cmd[i:i+4]
    pp_rc, pp_s = _run_in_container(
        scratch, proj, pp_cmd, logs / f"postprocess_{tag}.log",
        sif=sif, cpu_range=cpu_range,
    )
    if pp_rc != 0:
        raise RuntimeError(f"[{arm}/{tag}] postprocess failed rc={pp_rc}; see {logs / f'postprocess_{tag}.log'}")

    if cleanup_iter_maps:
        # RELION's final backprojection buffers are unnecessary once the final
        # half-maps exist; retaining them costs ~1.5 GB per seed at this box size.
        for pattern in ('run_half*_class001_data_*.mrc', 'run_half*_class001_weight.mrc'):
            for p in ref_dir.glob(pattern):
                p.unlink(missing_ok=True)
        for p in ref_dir.glob("run_it*.mrc"):
            p.unlink(missing_ok=True)
        for p in ref_dir.glob("run_it*_data.star"):
            p.unlink(missing_ok=True)

    pp = parse_postprocess_star(pp_dir / "postprocess.star")
    ep = extract_endpoints(pp)
    try:
        gpu_uuid = subprocess.check_output(
            ["nvidia-smi", "-i", str(gpu_index), "--query-gpu=uuid", "--format=csv,noheader"],
            text=True,
        ).strip().splitlines()[0].strip()
    except Exception:
        gpu_uuid = "unknown"
    meta = {
        "arm": arm,
        "seed": int(seed),
        "gpu_index": int(gpu_index),
        "gpu_uuid": gpu_uuid,
        "cpu_range": cpu_range,
        "threads": int(threads),
        "ini_high": float(ini_high),
        "pad": int(pad),
        "refine_rc": rc,
        "refine_wall_s": round(ref_s, 2),
        "postprocess_rc": pp_rc,
        "postprocess_wall_s": round(pp_s, 2),
    }
    (ref_dir / "refine_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(
        f"[refine] {arm} seed={seed} gpu={gpu_index} ({gpu_uuid[:12]}): "
        f"d143={ep['d143_A']:.4f} A  B={ep['bfactor_A2']:.2f} A^2  "
        f"FSC[4-2.8]={ep['fsc_band_4_2p8A']:.4f}  wall={ref_s:.1f}s",
        flush=True,
    )
    return {**meta, "endpoints": ep}


def _write_filtered_star(src_star: Path, dst_star: Path, exclude_mid: str, movie_id=movie_id_from_path) -> int:
    lines = src_star.read_text().splitlines()
    out: List[str] = []
    in_p = False
    cols: List[str] = []
    kept = 0
    for line in lines:
        s = line.strip()
        if s == "data_particles":
            in_p = True
            out.append(line)
            continue
        if in_p and s.startswith("data_"):
            in_p = False
            out.append(line)
            continue
        if in_p and s.startswith("_rln"):
            cols.append(s.split()[0])
            out.append(line)
            continue
        if in_p and s and not s.startswith("#") and s != "loop_" and cols:
            vals = s.split()
            im = cols.index("_rlnMicrographName")
            if movie_id(vals[im]) == exclude_mid:
                continue
            kept += 1
            out.append(line)
            continue
        out.append(line)
    dst_star.write_text("\n".join(out) + "\n")
    return kept


def run_lomo_for_arm(
    scratch: Path,
    arm: str,
    data_star_rel: str,
    out_subdir: str,
    cpu_range: str = "96-119",
    workers: int = 20,
    keep_fold_stars: bool = False,
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Leave-one-movie-out jackknife using fixed poses in data_star_rel."""
    protocol = load_protocol(scratch)

    proj = scratch / "proj" / arm
    src_star = proj / data_star_rel
    work = proj / out_subdir
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    logs = scratch / "logs" / arm / out_subdir
    logs.mkdir(parents=True, exist_ok=True)

    # Full all24 reconstruction with same relion_reconstruct path so fold deltas are exact.
    jobs: List[Tuple[str, Optional[str], Path]] = [("all24", None, src_star)]
    for mid in protocol.movie_ids:
        fstar = work / f"lomo_{mid}.star"
        _write_filtered_star(src_star, fstar, mid, protocol.movie_id)
        jobs.append((f"lomo_{mid}", mid, fstar))

    def _run_rec_task(item: Tuple[str, int, Path]) -> Tuple[str, int, int, float]:
        name, half, star_p = item
        out_mrc = work / f"{name}_half{half}_class001_unfil.mrc"
        rc, dt = _run_in_container(
            scratch, proj,
            [
                "relion_reconstruct",
                "--i", str(star_p.relative_to(proj)),
                "--o", str(out_mrc.relative_to(proj)),
                "--ctf",
                "--sym", protocol.symmetry,
                "--subset", str(half),
                "--pad", "2",
            ],
            logs / f"rec_{name}_h{half}.log",
            sif=sif,
            cpu_range=cpu_range,
        )
        return name, half, rc, dt

    t0 = time.monotonic()
    rec_items = [(name, h, sp) for name, _, sp in jobs for h in (1, 2)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        rec_res = list(ex.map(_run_rec_task, rec_items))
    bad_rec = [r for r in rec_res if r[2] != 0]
    if bad_rec:
        raise RuntimeError(f"[{arm}/{out_subdir}] relion_reconstruct failures: {bad_rec[:3]}")

    def _run_pp_task(name: str) -> Tuple[str, int]:
        pp_d = work / f"pp_{name}"
        pp_d.mkdir(exist_ok=True)
        h1 = work / f"{name}_half1_class001_unfil.mrc"
        rc, _ = _run_in_container(
            scratch, proj,
            [
                "relion_postprocess",
                "--i", str(h1.relative_to(proj)),
                "--o", str((pp_d / "postprocess").relative_to(proj)),
                "--mask", protocol.mask,
                "--angpix", f"{protocol.extracted_angpix:.6f}",
                *(["--mtf", protocol.mtf, "--mtf_angpix", f"{protocol.angpix:.6f}"] if protocol.mtf else []),
                "--auto_bfac",
                "--autob_lowres", "10",
            ],
            logs / f"pp_{name}.log",
            sif=sif,
            cpu_range=cpu_range,
        )
        if rc == 0:
            # Each fold is independent. Release its maps immediately after its
            # FSC STAR is safely written, avoiding a second full map census.
            for half in (1, 2):
                (work / f"{name}_half{half}_class001_unfil.mrc").unlink(missing_ok=True)
            if name != 'all24':
                for path in pp_d.glob('postprocess*.mrc'):
                    path.unlink(missing_ok=True)
        return name, rc

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, 12)) as ex:
        pp_res = list(ex.map(_run_pp_task, [j[0] for j in jobs]))
    bad_pp = [r for r in pp_res if r[1] != 0]
    if bad_pp:
        raise RuntimeError(f"[{arm}/{out_subdir}] relion_postprocess failures: {bad_pp[:3]}")

    # Clean up bulky half-maps and fold postprocess maps after retaining postprocess.star files.
    for p in work.glob("*_half*_class001_unfil.mrc"):
        p.unlink(missing_ok=True)
    for p in work.glob("pp_lomo_*/postprocess*.mrc"):
        p.unlink(missing_ok=True)
    if not keep_fold_stars:
        for p in work.glob("lomo_*.star"):
            p.unlink(missing_ok=True)
    wall = time.monotonic() - t0
    print(f"[lomo] {arm}/{out_subdir}: completed full data + {len(protocol.movie_ids)} folds in {wall:.1f}s", flush=True)
    return {"arm": arm, "subdir": out_subdir, "wall_s": round(wall, 2)}


def _fit_smooth_micrograph_offset(
    v1_arm_dir: Path,
    arm_dir: Path,
    patch_size: int = 640,
    grid_n: int = 5,
) -> Tuple[Dict[str, Tuple[np.ndarray, np.ndarray, int, int]], float]:
    """Fit a smooth 6-param 2D quadratic offset between v1 and arm DW micrographs (PR #317)."""
    poly: Dict[str, Tuple[np.ndarray, np.ndarray, int, int]] = {}
    rms_list: List[float] = []
    win = np.outer(np.hanning(patch_size), np.hanning(patch_size))
    ky = np.fft.fftfreq(patch_size)[:, None]
    kx = np.fft.rfftfreq(patch_size)[None, :]
    k = np.hypot(kx, ky)
    bp = (k >= 0.005) & (k <= 0.14)

    for stem in MOVIE_STEMS:
        a, _, _ = read_mrc_2d(v1_arm_dir / f"{stem}.mrc")
        b, _, _ = read_mrc_2d(arm_dir / f"{stem}.mrc")
        a64 = a.astype(np.float64)
        b64 = b.astype(np.float64)
        ny, nx = a64.shape
        pts_u, pts_v, dxs, dys = [], [], [], []
        for y0 in np.linspace(128, ny - patch_size - 128, grid_n, dtype=int):
            for x0 in np.linspace(128, nx - patch_size - 128, grid_n, dtype=int):
                pa = a64[y0 : y0 + patch_size, x0 : x0 + patch_size]
                pb = b64[y0 : y0 + patch_size, x0 : x0 + patch_size]
                Fa = np.fft.rfft2((pa - pa.mean()) * win)
                Fb = np.fft.rfft2((pb - pb.mean()) * win)
                cc = np.fft.irfft2(Fb * np.conj(Fa) * bp, s=(patch_size, patch_size))
                py, px = divmod(int(np.argmax(cc)), patch_size)
                ym, yp = (py - 1) % patch_size, (py + 1) % patch_size
                xm, xp = (px - 1) % patch_size, (px + 1) % patch_size
                pk = float(cc[py, px])
                dy = 0.5 * (cc[ym, px] - cc[yp, px]) / min(-1e-12, cc[ym, px] - 2 * pk + cc[yp, px])
                dx = 0.5 * (cc[py, xm] - cc[py, xp]) / min(-1e-12, cc[py, xm] - 2 * pk + cc[py, xp])
                sy = (py - patch_size if py > patch_size // 2 else py) + float(np.clip(dy, -0.5, 0.5))
                sx = (px - patch_size if px > patch_size // 2 else px) + float(np.clip(dx, -0.5, 0.5))
                pts_u.append((x0 + patch_size / 2.0) / nx - 0.5)
                pts_v.append((y0 + patch_size / 2.0) / ny - 0.5)
                dxs.append(sx)
                dys.append(sy)
        u = np.asarray(pts_u, dtype=np.float64)
        v = np.asarray(pts_v, dtype=np.float64)
        A = np.column_stack([np.ones_like(u), u, v, u * u, u * v, v * v])
        cx, _, _, _ = np.linalg.lstsq(A, np.asarray(dxs, dtype=np.float64), rcond=None)
        cy, _, _, _ = np.linalg.lstsq(A, np.asarray(dys, dtype=np.float64), rcond=None)
        poly[stem] = (cx, cy, nx, ny)
        rms_list.append(float(np.sqrt(np.mean(np.asarray(dxs) ** 2 + np.asarray(dys) ** 2))))
    return poly, float(np.mean(rms_list))


def _apply_origin_offset_star(
    src_star: Path,
    dst_star: Path,
    poly: Dict[str, Tuple[np.ndarray, np.ndarray, int, int]],
    apix: float = TUTORIAL_ANGPIX,
    sign: float = -1.0,
) -> None:
    lines = src_star.read_text().splitlines()
    out: List[str] = []
    in_p = False
    cols: List[str] = []
    for line in lines:
        s = line.strip()
        if s == "data_particles":
            in_p = True
            out.append(line)
            continue
        if in_p and s.startswith("data_"):
            in_p = False
            out.append(line)
            continue
        if in_p and s.startswith("_rln"):
            cols.append(s.split()[0])
            out.append(line)
            continue
        if in_p and s and not s.startswith("#") and s != "loop_" and cols:
            vals = s.split()
            ix = cols.index("_rlnCoordinateX")
            iy = cols.index("_rlnCoordinateY")
            iox = cols.index("_rlnOriginXAngst")
            ioy = cols.index("_rlnOriginYAngst")
            im = cols.index("_rlnMicrographName")
            stem = Path(vals[im]).stem
            cx, cy, nx, ny = poly[stem]
            u = float(vals[ix]) / nx - 0.5
            v = float(vals[iy]) / ny - 0.5
            feat = np.array([1.0, u, v, u * u, u * v, v * v], dtype=np.float64)
            dx, dy = float(feat @ cx), float(feat @ cy)
            vals[iox] = f"{float(vals[iox]) + sign * dx * apix:.6f}"
            vals[ioy] = f"{float(vals[ioy]) + sign * dy * apix:.6f}"
            out.append(" ".join(vals))
            continue
        out.append(line)
    dst_star.write_text("\n".join(out) + "\n")


def run_secondary_fixed_pose(
    scratch: Path,
    arm: str,
    v1_arm_dir: Path,
    arm_dir: Path,
    cpu_range: str = "96-119",
    workers: int = 20,
    register_origins: bool = False,
    sif: Optional[Path] = None,
) -> Dict[str, Any]:
    """Secondary screening tier: fixed Refine3D/job029 poses (biased toward v1)."""
    if (scratch / "protocol.json").exists():
        raise ValueError("The secondary fixed-pose tier supports the tutorial only; use independent refinement for custom protocols")
    proj = scratch / "proj" / arm
    mode = "sec_job029_origreg" if register_origins else "sec_job029_unreg"
    ext_dir = proj / f"Extract_{mode}"
    if ext_dir.exists():
        shutil.rmtree(ext_dir)
    ext_dir.mkdir(parents=True)
    logs = scratch / "logs" / arm
    logs.mkdir(parents=True, exist_ok=True)

    mean_off_px = 0.0
    in_star_rel = "Refine3D/job029/run_data.star"
    if register_origins:
        poly, mean_off_px = _fit_smooth_micrograph_offset(v1_arm_dir, arm_dir)
        reg_star = proj / f"{mode}_input.star"
        _apply_origin_offset_star(proj / "Refine3D/job029/run_data.star", reg_star, poly, sign=-1.0)
        in_star_rel = reg_star.name

    ext_rc, _ = _run_in_container(
        scratch, proj,
        [
            "relion_preprocess",
            "--i", "CtfFind/job003/micrographs_ctf.star",
            "--reextract_data_star", in_star_rel,
            "--part_star", f"Extract_{mode}/particles.star",
            "--part_dir", f"Extract_{mode}/",
            "--extract",
            "--extract_size", str(EXTRACT_SIZE_PX),
            "--scale", str(SCALE_SIZE_PX),
            "--norm",
            "--bg_radius", str(BG_RADIUS_PX),
            "--white_dust", "-1",
            "--black_dust", "-1",
            "--invert_contrast",
        ],
        logs / f"extract_{mode}.log",
        sif=sif,
        cpu_range=cpu_range,
    )
    if ext_rc != 0:
        raise RuntimeError(f"[{arm}/{mode}] extract failed rc={ext_rc}")

    info = run_lomo_for_arm(
        scratch, arm,
        data_star_rel=f"Extract_{mode}/particles.star",
        out_subdir=f"LOMO_{mode}",
        cpu_range=cpu_range,
        workers=workers,
        sif=sif,
    )
    # Remove extracted particle stacks immediately to stay under scratch budget.
    shutil.rmtree(ext_dir, ignore_errors=True)
    info["mode"] = mode
    info["mean_micrograph_offset_px"] = round(mean_off_px, 4)
    return info


def _load_fsc_curve(pp: Dict[str, Any]) -> Dict[str, List[float]]:
    d = np.asarray(pp["fsc"][RES_COL], dtype=np.float64)
    f = np.asarray(pp["fsc"][FSC_COL], dtype=np.float64)
    return {
        "resolution_A": [None if not np.isfinite(x) else round(float(x), 5) for x in d],
        "fsc_corrected": [round(float(x), 6) for x in f],
    }


def _summarize_ctffind(proj: Path, movie_id=movie_id_from_path) -> Optional[Dict[str, Any]]:
    p = proj / "CtfFind_arm" / "micrographs_ctf.star"
    if not p.is_file():
        return None
    cols, rows = read_star_loop(p, "micrographs")
    im = cols.index("_rlnMicrographName")
    ir = cols.index("_rlnCtfMaxResolution")
    ifom = cols.index("_rlnCtfFigureOfMerit")
    per_movie = {}
    for r in rows:
        mid = movie_id(r[im])
        per_movie[mid] = {"maxres_A": float(r[ir]), "fom": float(r[ifom])}
    mrs = np.array([v["maxres_A"] for v in per_movie.values()])
    foms = np.array([v["fom"] for v in per_movie.values()])
    return {
        "n": len(per_movie),
        "maxres_mean_A": float(mrs.mean()),
        "maxres_median_A": float(np.median(mrs)),
        "fom_mean": float(foms.mean()),
        "fom_median": float(np.median(foms)),
        "per_movie": per_movie,
    }


def analyze_results(
    scratch: Path,
    arms: List[str],
    ref_arm: str,
    arm_seeds: Dict[str, List[int]],
    lomo_seed: int,
    out_json: Path,
    out_md: Path,
    arm_dirs: Optional[Dict[str, Path]] = None,
    relion_sif_label: str = "RELION 5.x accelerated build",
    relion_sif_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate primary multi-seed refinement, LOMO jackknife, secondary tier, and controls."""
    protocol = load_protocol(scratch)

    def _rho(a, b):
        return compute_rho(a, b, band_A=protocol.band_A)
    results: Dict[str, Any] = {
        "schema_version": 1,
        "dataset": {"n_movies": len(protocol.movie_stems), "movie_stems": list(protocol.movie_stems),
                    "symmetry": protocol.symmetry, "angpix": protocol.angpix},
        "reference_arm": ref_arm,
        "relion_build": {
            "label": relion_sif_label,
            "sif_sha256": relion_sif_sha256,
            "ctffind_build": "CTFFIND 4.1.14 (stock relion-container-bin-r2)",
        },
        "arms": arms,
        "arm_seeds": arm_seeds,
        "lomo_seed": lomo_seed,
        "band_rho_A": list(protocol.band_A),
        "fsc_floor": DEFAULT_FSC_FLOOR,
        "fsc_bands_A": {k: list(v) for k, v in FSC_BANDS_A.items()},
        "probes_A": list(PROBE_RES_A),
        "provenance": {},
        "primary": {"per_seed": {}, "refine_meta": {}, "summary": {}, "paired_vs_ref": {}, "fsc_curves_lomo_seed": {}},
        "secondary": {"unregistered": {}, "origin_registered": {}},
        "ctffind": {},
        "controls": {},
    }

    # Provenance & CTFFIND
    for arm in arms:
        if arm_dirs and arm in arm_dirs:
            prov_p = arm_dirs[arm] / "provenance.json"
        else:
            prov_p = scratch / "arms" / arm / "provenance.json"
        if prov_p.is_file():
            p = json.loads(prov_p.read_text())
            # Keep compact provenance (summary hashes instead of bloating JSON? Keep full per-movie hashes).
            results["provenance"][arm] = p
        ctf = _summarize_ctffind(scratch / "proj" / arm, protocol.movie_id)
        if ctf is not None:
            results["ctffind"][arm] = ctf

    # Primary: per-seed refinement PostProcess
    # Fail closed on an incomplete census: silently dropping a failed seed would
    # average the survivors and could bias the paired comparison.
    missing = [
        f"{arm}/seed{s}"
        for arm in arms
        for s in arm_seeds[arm]
        if not (scratch / "proj" / arm / f"PostProcess_seed{s}" / "postprocess.star").is_file()
    ]
    if missing:
        raise RuntimeError(f"Missing refinement postprocess for requested seeds: {missing}")

    pp_seed: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for arm in arms:
        pp_seed[arm] = {}
        results["primary"]["per_seed"][arm] = {}
        results["primary"]["refine_meta"][arm] = {}
        for s in arm_seeds[arm]:
            p = scratch / "proj" / arm / f"PostProcess_seed{s}" / "postprocess.star"
            if not p.is_file():
                continue
            pp = parse_postprocess_star(p)
            pp_seed[arm][s] = pp
            results["primary"]["per_seed"][arm][str(s)] = extract_endpoints(pp)
            mp = scratch / "proj" / arm / f"Refine_seed{s}" / "refine_meta.json"
            if mp.is_file():
                results["primary"]["refine_meta"][arm][str(s)] = json.loads(mp.read_text())
            if s == lomo_seed:
                results["primary"]["fsc_curves_lomo_seed"][arm] = _load_fsc_curve(pp)

        seeds_done = sorted(pp_seed[arm].keys())
        if seeds_done:
            ep_keys = list(results["primary"]["per_seed"][arm][str(seeds_done[0])].keys())
            results["primary"]["summary"][arm] = {
                k: paired_seed_stats([results["primary"]["per_seed"][arm][str(s)][k] for s in seeds_done])
                for k in ep_keys
            }

    # Primary: paired-by-seed + own-pose LOMO jackknife vs ref_arm
    ref_lomo_dir = scratch / "proj" / ref_arm / f"LOMO_seed{lomo_seed}"
    ref_lomo_all = parse_postprocess_star(ref_lomo_dir / "pp_all24" / "postprocess.star") if (ref_lomo_dir / "pp_all24" / "postprocess.star").is_file() else None
    ref_lomo_folds = (
        {mid: parse_postprocess_star(ref_lomo_dir / f"pp_lomo_{mid}" / "postprocess.star") for mid in protocol.movie_ids}
        if ref_lomo_all is not None
        else {}
    )

    for arm in arms:
        if arm == ref_arm:
            continue
        shared_seeds = sorted(set(pp_seed[arm].keys()) & set(pp_seed[ref_arm].keys()))
        comp: Dict[str, Any] = {"shared_seeds": shared_seeds}
        if shared_seeds:
            rhos = [_rho(pp_seed[arm][s], pp_seed[ref_arm][s]) for s in shared_seeds]
            if all(r is not None for r in rhos):
                comp["rho_by_seed"] = paired_seed_stats([float(r) for r in rhos if r is not None])
            ep_keys = list(extract_endpoints(pp_seed[arm][shared_seeds[0]]).keys())
            comp["delta_by_seed"] = {
                k: paired_seed_stats(
                    [
                        extract_endpoints(pp_seed[arm][s])[k] - extract_endpoints(pp_seed[ref_arm][s])[k]
                        for s in shared_seeds
                    ]
                )
                for k in ep_keys
            }

        arm_lomo_dir = scratch / "proj" / arm / f"LOMO_seed{lomo_seed}"
        if ref_lomo_all is not None and (arm_lomo_dir / "pp_all24" / "postprocess.star").is_file():
            arm_all = parse_postprocess_star(arm_lomo_dir / "pp_all24" / "postprocess.star")
            arm_folds = {
                mid: parse_postprocess_star(arm_lomo_dir / f"pp_lomo_{mid}" / "postprocess.star")
                for mid in protocol.movie_ids
            }
            full_rho = _rho(arm_all, ref_lomo_all)
            fold_rhos = [_rho(arm_folds[mid], ref_lomo_folds[mid]) for mid in protocol.movie_ids]
            if full_rho is not None and all(r is not None for r in fold_rhos):
                comp["rho_lomo"] = jackknife_stats(
                    full_rho, [float(r) for r in fold_rhos if r is not None], null_value=1.0
                )
            full_arm_ep = extract_endpoints(arm_all)
            full_ref_ep = extract_endpoints(ref_lomo_all)
            delta_lomo: Dict[str, Any] = {}
            for k in full_arm_ep:
                fvals = [
                    extract_endpoints(arm_folds[mid])[k] - extract_endpoints(ref_lomo_folds[mid])[k]
                    for mid in protocol.movie_ids
                ]
                delta_lomo[k] = jackknife_stats(full_arm_ep[k] - full_ref_ep[k], fvals, null_value=0.0)
            comp["delta_lomo"] = delta_lomo
        results["primary"]["paired_vs_ref"][arm] = comp

    # Secondary fixed-pose tier
    def _analyze_secondary(subdir_prefix: str, key: str, ref_subdir: Optional[str] = None) -> None:
        r_dir = scratch / "proj" / ref_arm / subdir_prefix
        if ref_subdir and not (r_dir / "pp_all24" / "postprocess.star").is_file():
            r_dir = scratch / "proj" / ref_arm / ref_subdir
        if not (r_dir / "pp_all24" / "postprocess.star").is_file():
            return
        r_all = parse_postprocess_star(r_dir / "pp_all24" / "postprocess.star")
        r_folds = {
            mid: parse_postprocess_star(r_dir / f"pp_lomo_{mid}" / "postprocess.star")
            for mid in protocol.movie_ids
        }
        r_ep = extract_endpoints(r_all)
        results["secondary"][key][ref_arm] = {"endpoints": r_ep}
        for arm in arms:
            if arm == ref_arm:
                continue
            a_dir = scratch / "proj" / arm / subdir_prefix
            if not (a_dir / "pp_all24" / "postprocess.star").is_file():
                continue
            a_all = parse_postprocess_star(a_dir / "pp_all24" / "postprocess.star")
            a_folds = {
                mid: parse_postprocess_star(a_dir / f"pp_lomo_{mid}" / "postprocess.star")
                for mid in protocol.movie_ids
            }
            a_ep = extract_endpoints(a_all)
            entry: Dict[str, Any] = {"endpoints": a_ep}
            full_rho = _rho(a_all, r_all)
            fold_rhos = [_rho(a_folds[mid], r_folds[mid]) for mid in protocol.movie_ids]
            if full_rho is not None and all(r is not None for r in fold_rhos):
                entry["rho_lomo"] = jackknife_stats(
                    full_rho, [float(r) for r in fold_rhos if r is not None], null_value=1.0
                )
            entry["delta_lomo"] = {
                k: jackknife_stats(
                    a_ep[k] - r_ep[k],
                    [
                        extract_endpoints(a_folds[mid])[k] - extract_endpoints(r_folds[mid])[k]
                        for mid in protocol.movie_ids
                    ],
                    null_value=0.0,
                )
                for k in a_ep
            }
            results["secondary"][key][arm] = entry

    _analyze_secondary("LOMO_sec_job029_unreg", "unregistered")
    _analyze_secondary("LOMO_sec_job029_origreg", "origin_registered", ref_subdir="LOMO_sec_job029_unreg")

    # Controls check
    results["controls"] = evaluate_controls(results["primary"]["paired_vs_ref"])

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(results, indent=2) + "\n")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(render_scoreboard_md(results, scratch))
    return results


def render_scoreboard_md(res: Dict[str, Any], scratch: Path) -> str:
    ref = res["reference_arm"]
    n_movies = res.get("dataset", {}).get("n_movies", len(MOVIE_IDS))
    rb = res.get("relion_build", {})
    rb_line = rb.get("label", "RELION 5.x")
    if rb.get("sif_sha256"):
        rb_line += f" (SIF sha256 `{rb['sif_sha256']}`)"
    lines = [
        "# RELION 5 Real-Refinement Benchmark Scoreboard",
        "",
        f"Reference arm: `{ref}`. LOMO jackknife seed: `{res['lomo_seed']}` ({n_movies} folds, own refined poses). "
        f"RELION build: {rb_line}. Scratch: `{scratch}`.",
        "",
        "## Primary Endpoint (per-arm CTFFIND4 + re-extract + `relion_refine_mpi`)",
        "",
        "| Arm | Seeds | ρ (LOMO vs v1) ± SE (z vs 1) | ρ (paired seeds mean ± SD) | d0.143 (Å) mean [min, max] | B (Å²) mean [min, max] | ΔFSC 8–5 Å | ΔFSC 5–3.5 Å | ΔFSC 4–2.8 Å |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in res["arms"]:
        sm = res["primary"]["summary"].get(arm)
        if not sm:
            continue
        seeds_n = sm["d143_A"]["n"]
        d143 = sm["d143_A"]
        bfac = sm["bfactor_A2"]
        d143_str = f"{d143['mean']:.3f} [{d143['min']:.3f}, {d143['max']:.3f}]"
        bfac_str = f"{bfac['mean']:.1f} [{bfac['min']:.1f}, {bfac['max']:.1f}]"
        if arm == ref:
            lines.append(f"| `{arm}` | {seeds_n} | 1.0000 (ref) | 1.0000 (ref) | {d143_str} | {bfac_str} | — | — | — |")
            continue
        comp = res["primary"]["paired_vs_ref"].get(arm, {})
        rl = comp.get("rho_lomo")
        rs = comp.get("rho_by_seed")
        dl = comp.get("delta_lomo", {})
        rl_str = f"{rl['value']:.4f} ± {rl['jackknife_se']:.4f} ({rl['z']:+.2f})" if rl and rl["z"] is not None else "—"
        rs_str = f"{rs['mean']:.4f} ± {rs['sd']:.4f}" if rs else "—"
        def _df(band: str) -> str:
            x = dl.get(f"fsc_band_{band}")
            return f"{x['value']:+.4f} ± {x['jackknife_se']:.4f}" if x else "—"
        lines.append(
            f"| `{arm}` | {seeds_n} | {rl_str} | {rs_str} | {d143_str} | {bfac_str} | "
            f"{_df('8_5A')} | {_df('5_3p5A')} | {_df('4_2p8A')} |"
        )

    lines.extend(["", "## Controls", ""])
    ctrl = res["controls"]
    lines.append(f"All required controls pass: **{ctrl.get('all_required_pass')}**")
    lines.append("")
    lines.append("| Control | Criterion | ρ ± SE | z vs 1 | Status |")
    lines.append("|---|---|---:|---:|---|")
    for cname, cv in ctrl.get("controls", {}).items():
        if "rho" in cv:
            zstr = f"{cv['z_vs_1']:+.2f}" if cv["z_vs_1"] is not None else "—"
            status = "PASS" if cv["pass"] else "FAIL"
            criterion = cv['criterion'].replace('|', r'\|')
            lines.append(f"| `{cname}` | {criterion} | {cv['rho']:.4f} ± {cv['se']:.4f} | {zstr} | {status} |")
        else:
            lines.append(f"| `{cname}` | — | — | — | FAIL ({cv.get('error', 'missing')}) |")

    if res["secondary"]["unregistered"] or res["secondary"]["origin_registered"]:
        lines.extend([
            "",
            "## Secondary Tier (Fixed `job029` Poses — biased toward v1)",
            "",
            "| Arm | Mode | ρ (LOMO vs v1) ± SE | d0.143 (Å) | B (Å²) | ΔFSC 4–2.8 Å |",
            "|---|---|---:|---:|---:|---:|",
        ])
        for mode_key, label in (("unregistered", "unreg"), ("origin_registered", "origreg")):
            bucket = res["secondary"].get(mode_key, {})
            for arm in res["arms"]:
                if arm not in bucket:
                    continue
                ep = bucket[arm]["endpoints"]
                if arm == ref:
                    lines.append(f"| `{arm}` | {label} | 1.0000 (ref) | {ep['d143_A']:.3f} | {ep['bfactor_A2']:.1f} | — |")
                else:
                    rl = bucket[arm].get("rho_lomo")
                    df = bucket[arm].get("delta_lomo", {}).get("fsc_band_4_2p8A")
                    rl_s = f"{rl['value']:.4f} ± {rl['jackknife_se']:.4f}" if rl else "—"
                    df_s = f"{df['value']:+.4f} ± {df['jackknife_se']:.4f}" if df else "—"
                    lines.append(f"| `{arm}` | {label} | {rl_s} | {ep['d143_A']:.3f} | {ep['bfactor_A2']:.1f} | {df_s} |")

    if res["ctffind"]:
        lines.extend([
            "",
            "## CTFFIND4 Summary (Secondary, `_noDW.mrc`)",
            "",
            "| Arm | MaxRes mean (Å) | MaxRes median (Å) | FOM mean |",
            "|---|---:|---:|---:|",
        ])
        for arm in res["arms"]:
            c = res["ctffind"].get(arm)
            if c:
                lines.append(
                    f"| `{arm}` | {c['maxres_mean_A']:.3f} | {c['maxres_median_A']:.3f} | {c['fom_mean']:.4f} |"
                )
    lines.append("")
    return "\n".join(lines)


def _parse_arm_seeds(spec: str) -> Dict[str, List[int]]:
    out: Dict[str, List[int]] = {}
    for part in spec.split(";"):
        part = part.strip()
        if not part:
            continue
        arm, seeds_s = part.split(":")
        out[arm.strip()] = [int(x) for x in seeds_s.split(",") if x.strip()]
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="RELION 5 refinement benchmark orchestrator.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("setup")
    ps.add_argument("--scratch", type=Path, required=True)
    ps.add_argument("--arm", required=True)
    ps.add_argument("--arm-dir", type=Path, required=True)

    pctf = sub.add_parser("ctffind")
    pctf.add_argument("--scratch", type=Path, required=True)
    pctf.add_argument("--arms", nargs="+", required=True)
    pctf.add_argument("--cpu-range", default="96-119")
    pctf.add_argument("--ctf-threads", type=int, default=8)
    pctf.add_argument("--relion-sif", type=Path, default=None)

    pext = sub.add_parser("extract")
    pext.add_argument("--scratch", type=Path, required=True)
    pext.add_argument("--arms", nargs="+", required=True)
    pext.add_argument("--cpu-range", default="96-119")
    pext.add_argument("--relion-sif", type=Path, default=None)

    pc = sub.add_parser("ctffind_extract")
    pc.add_argument("--scratch", type=Path, required=True)
    pc.add_argument("--arms", nargs="+", required=True)
    pc.add_argument("--cpu-range", default="96-119")
    pc.add_argument("--ctf-threads", type=int, default=8)
    pc.add_argument("--relion-sif", type=Path, default=None)

    pr = sub.add_parser("refine")
    pr.add_argument("--scratch", type=Path, required=True)
    pr.add_argument("--arm", required=True)
    pr.add_argument("--seed", type=int, required=True)
    pr.add_argument("--gpu", type=int, default=3)
    pr.add_argument("--lock", type=Path, default=Path("/tmp/motioncorr-gpu3-correctness.lock"))
    pr.add_argument("--cpu-range", default="72-119")
    pr.add_argument("--j", type=int, default=6)
    pr.add_argument("--ini-high", type=float, default=None, help="Initial resolution (default: dataset protocol)")
    pr.add_argument("--pad", type=int, default=2)
    pr.add_argument("--relion-sif", type=Path, default=None)

    pl = sub.add_parser("lomo")
    pl.add_argument("--scratch", type=Path, required=True)
    pl.add_argument("--arms", nargs="+", required=True)
    pl.add_argument("--seed", type=int, required=True)
    pl.add_argument("--cpu-range", default="96-119")
    pl.add_argument("--workers", type=int, default=20)
    pl.add_argument("--relion-sif", type=Path, default=None)

    psec = sub.add_parser("secondary")
    psec.add_argument("--scratch", type=Path, required=True)
    psec.add_argument("--arms", nargs="+", required=True)
    psec.add_argument("--ref-arm", default="v1")
    psec.add_argument("--register-origins", action="store_true")
    psec.add_argument("--cpu-range", default="96-119")
    psec.add_argument("--workers", type=int, default=20)
    psec.add_argument("--relion-sif", type=Path, default=None)

    pa = sub.add_parser("analyze")
    pa.add_argument("--scratch", type=Path, required=True)
    pa.add_argument("--arms", nargs="+", required=True)
    pa.add_argument("--ref-arm", default="v1")
    pa.add_argument("--arm-seeds", required=True, help='e.g. "v1:101,202,303;v1_rerun:101,202"')
    pa.add_argument("--lomo-seed", type=int, required=True)
    pa.add_argument("--out-json", type=Path, required=True)
    pa.add_argument("--out-md", type=Path, required=True)
    pa.add_argument("--relion-sif", type=Path, default=None)
    pa.add_argument("--relion-label", default="RELION 5.x accelerated build")

    args = ap.parse_args()
    if args.cmd == "setup":
        p = setup_project(args.scratch, args.arm, args.arm_dir)
        print(f"Prepared project {p}")
    elif args.cmd == "ctffind":
        for arm in args.arms:
            run_ctffind(
                args.scratch, arm, cpu_range=args.cpu_range,
                ctf_threads=args.ctf_threads, sif=args.relion_sif,
            )
    elif args.cmd == "extract":
        for arm in args.arms:
            run_extract(
                args.scratch, arm, cpu_range=args.cpu_range, sif=args.relion_sif,
            )
    elif args.cmd == "ctffind_extract":
        for arm in args.arms:
            run_ctffind_and_extract(
                args.scratch, arm, cpu_range=args.cpu_range,
                ctf_threads=args.ctf_threads, sif=args.relion_sif,
            )
    elif args.cmd == "refine":
        run_refine_seed(
            args.scratch, args.arm, args.seed,
            gpu_index=args.gpu, lock_file=args.lock,
            cpu_range=args.cpu_range, threads=args.j,
            ini_high=args.ini_high, pad=args.pad,
            sif=args.relion_sif,
        )
    elif args.cmd == "lomo":
        for arm in args.arms:
            run_lomo_for_arm(
                args.scratch, arm,
                data_star_rel=f"Refine_seed{args.seed}/run_data.star",
                out_subdir=f"LOMO_seed{args.seed}",
                cpu_range=args.cpu_range, workers=args.workers,
                sif=args.relion_sif,
            )
    elif args.cmd == "secondary":
        v1_dir = args.scratch / "arms" / args.ref_arm
        for arm in args.arms:
            run_secondary_fixed_pose(
                args.scratch, arm, v1_dir, args.scratch / "arms" / arm,
                cpu_range=args.cpu_range, workers=args.workers,
                register_origins=args.register_origins,
                sif=args.relion_sif,
            )
    elif args.cmd == "analyze":
        sif_path = _resolve_sif(args.relion_sif)
        sif_sha = sha256_file(sif_path) if sif_path.is_file() else None
        res = analyze_results(
            args.scratch, args.arms, args.ref_arm,
            _parse_arm_seeds(args.arm_seeds), args.lomo_seed,
            args.out_json, args.out_md,
            relion_sif_label=args.relion_label,
            relion_sif_sha256=sif_sha,
        )
        print(f"Wrote {args.out_json} and {args.out_md}")
        print(f"Controls all_required_pass={res['controls']['all_required_pass']}")


if __name__ == "__main__":
    main()
