"""Dataset protocol regression tests, including command construction."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from .common import MOVIE_STEMS, write_mrc_2d, write_provenance, validate_arm_dir
from .protocol import load_protocol
from . import run_eval
import numpy as np

class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.config=dict(movie_stems=['detector_A','detector_B'],angpix=.8,extract_size=320,
                         scale_size=256,bg_radius=90,symmetry='O',diameter=140,
                         mtf='',reference='reference.mrc',mask='mask.mrc',band_A=[8,2.5])
    def write(self,**changes):
        (self.root/'protocol.json').write_text(json.dumps({**self.config,**changes}))
    def test_tutorial_defaults(self):
        p=load_protocol(self.root)
        self.assertEqual(p.movie_stems,MOVIE_STEMS)
        self.assertEqual(p.symmetry,'D2')
        self.assertEqual(p.extracted_angpix,1.24453125)
    def test_invalid_protocol(self):
        for change in (dict(movie_stems=[]),dict(movie_stems=['a','a']),dict(movie_stems=['../a']),
                       dict(band_A=[8,1]),dict(bg_radius=128),dict(typo=True)):
            with self.subTest(change=change):
                self.write(**change)
                with self.assertRaises(ValueError):load_protocol(self.root)
    def test_dataset_optics_and_movie_identity(self):
        self.write();p=load_protocol(self.root)
        self.assertEqual(p.movie_id('/path/detector_A.mrc'),'detector_A')
        with self.assertRaises(ValueError):p.movie_id('/path/missing.mrc')
        proj=self.root/'proj/v2';proj.mkdir(parents=True)
        out=proj/'mics.star';run_eval._write_mics_star(proj,out,'_noDW.mrc')
        text=out.read_text()
        self.assertIn('opticsGroup1 1 None 0.800000 200.000000',text)
        self.assertIn('detector_B_noDW.mrc',text)
        self.assertNotIn('20170629',text)
    def test_arm_hash_census(self):
        self.write();arm=self.root/'arm';arm.mkdir()
        for stem in self.config['movie_stems']:
            for suffix in ('.mrc','_noDW.mrc'):
                write_mrc_2d(arm/(stem+suffix),np.ones((8,8)),.8)
        meta=dict(arm='test',engine='test',commit='test',binary_sha256='test',command=[],exit_codes=[0],gpu_uuid='test')
        write_provenance(arm,meta,movie_stems=self.config['movie_stems'])
        validate_arm_dir(arm,True,movie_stems=self.config['movie_stems'])
        (arm/'detector_B.mrc').unlink()
        with self.assertRaises(FileNotFoundError):validate_arm_dir(arm,True,movie_stems=self.config['movie_stems'])
    def test_refine_uses_dataset_and_explicit_gpu(self):
        self.write();(self.root/'proj/v2').mkdir(parents=True)
        commands=[]
        def run(*args,**kwargs):commands.append((args[2],kwargs));return 0,1
        with patch.object(run_eval,'_run_in_container',side_effect=run),patch.object(run_eval,'parse_postprocess_star',return_value={}),patch.object(run_eval,'extract_endpoints',return_value=dict(d143_A=3.,bfactor_A2=-20.,fsc_band_4_2p8A=.5)),patch.object(run_eval.subprocess,'check_output',return_value='GPU-test'):
            run_eval.run_refine_seed(self.root,'v2',101,gpu_index=1)
        refine,opts=commands[0];pp,_=commands[1]
        self.assertEqual(refine[refine.index('--sym')+1],'O')
        self.assertEqual(refine[refine.index('--particle_diameter')+1],'140')
        self.assertEqual(opts['env_extra']['CUDA_VISIBLE_DEVICES'],'1')
        self.assertEqual(pp[pp.index('--angpix')+1],'1.000000')
        self.assertNotIn('--mtf',pp)

if __name__=='__main__':unittest.main()
