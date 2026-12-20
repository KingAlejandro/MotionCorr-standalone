"""Optional per-scratch dataset protocol; absent file preserves tutorial settings."""
from dataclasses import dataclass, fields
import json
from pathlib import Path
from . import common

@dataclass(frozen=True)
class Protocol:
    movie_stems: tuple = common.MOVIE_STEMS
    angpix: float = common.TUTORIAL_ANGPIX
    voltage: float = common.TUTORIAL_VOLTAGE
    cs: float = common.TUTORIAL_CS
    amplitude_contrast: float = common.TUTORIAL_AMP_CONTRAST
    extract_size: int = common.EXTRACT_SIZE_PX
    scale_size: int = common.SCALE_SIZE_PX
    bg_radius: int = common.BG_RADIUS_PX
    ini_high: float = 50.0
    diameter: float = 200
    symmetry: str = 'D2'
    reference: str = 'Class3D/job016/run_it025_class002_box256.mrc'
    mask: str = 'MaskCreate/job020/mask.mrc'
    mtf: str = 'mtf_k2_200kV.star'
    coordinates: str = 'Refine3D/job029/run_data.star'
    assets: str = ''
    band_A: tuple = common.DEFAULT_BAND_A
    defocus_min: float = 5000
    defocus_max: float = 50000

    @property
    def extracted_angpix(self):
        return self.angpix * self.extract_size / self.scale_size

    def movie_id(self, path):
        stem = Path(path).stem.removesuffix('_noDW')
        if self.movie_stems == common.MOVIE_STEMS:
            return common.movie_id_from_path(path)
        if stem not in self.movie_stems:
            raise ValueError(f'Unknown movie: {path}')
        return stem

    @property
    def movie_ids(self):
        return tuple(self.movie_id(s + '.mrc') for s in self.movie_stems)


def load_protocol(scratch: Path):
    path = scratch / 'protocol.json'
    if not path.exists():
        return Protocol()
    data = json.loads(path.read_text())
    unknown = set(data) - {f.name for f in fields(Protocol)}
    if unknown:
        raise ValueError(f'Unknown protocol keys: {sorted(unknown)}')
    for key in ('movie_stems', 'band_A'):
        if key in data:
            data[key] = tuple(data[key])
    p = Protocol(**data)
    if not p.movie_stems or len(set(p.movie_stems)) != len(p.movie_stems):
        raise ValueError('Movie stems must be nonempty and unique')
    if any(Path(s).name != s or '/' in s or s in ('.', '..') for s in p.movie_stems):
        raise ValueError('Movie stems must be basenames')
    if p.angpix <= 0 or p.scale_size <= 0 or p.extract_size < p.scale_size:
        raise ValueError('Invalid pixel size or extraction geometry')
    if not 0 < p.bg_radius < p.scale_size / 2:
        raise ValueError('Invalid background radius')
    if len(p.band_A) != 2 or not p.band_A[0] > p.band_A[1] >= 2*p.extracted_angpix:
        raise ValueError('Invalid SSNR band or band beyond Nyquist')
    return p
