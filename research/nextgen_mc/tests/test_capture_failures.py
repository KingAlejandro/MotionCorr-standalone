"""A failed capture is explicit and isolated from its batch neighbours."""
import importlib.util
import inspect
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from research.nextgen_mc import cli
from research.nextgen_mc.pipeline import MotionCorrConfig
from tools.mceval.refine.common import read_star_loop


def write_stack(path, frames):
    n,h,w=frames.shape;header=bytearray(1024)
    struct.pack_into('<4i',header,0,w,h,n,2)
    struct.pack_into('<3i',header,28,w,h,n)
    struct.pack_into('<3f',header,40,w*.7988,h*.7988,n*.7988)
    with path.open('wb') as file:
        file.write(header);frames.astype('<f4').tofile(file)


class TestCaptureFailures(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory();self.root=Path(self.directory.name)
        self.cli=cli
        if os.environ.get('MCEVAL_INTEGRATED_CLI'):
            spec=importlib.util.spec_from_file_location('research.nextgen_mc._integrated_cli',os.environ['MCEVAL_INTEGRATED_CLI'])
            self.cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.cli)
        rng=np.random.default_rng(5005)
        noise=rng.poisson(1.5,size=(20,256,256)).astype(np.float32)
        self.noise=self.root/'noise.mrcs';write_stack(self.noise,noise)
        f=np.fft.rfft2(rng.standard_normal((256,256)))
        ky=np.fft.fftfreq(256)[:,None];kx=np.fft.rfftfreq(256)[None,:]
        f*=np.exp(-(kx*kx+ky*ky)/(.06**2*2));scene=np.fft.irfft2(f,s=(256,256));scene/=scene.std()
        self.good=[]
        for label,sign in [('first',1),('last',-1)]:
            frames=np.stack([np.fft.irfft2(np.fft.rfft2(scene)*np.exp(-2j*np.pi*(kx*t*.2+ky*t*.1)*sign),s=(256,256))+.2*rng.standard_normal((256,256)) for t in range(20)]).astype(np.float32)
            movie=self.root/(label+'.mrcs');write_stack(movie,frames);self.good.append(movie)

    def tearDown(self):
        self.directory.cleanup()

    def call_cpu(self, source, output):
        with patch.object(sys,'argv',['nextgen_mc','--i',str(source),'--o',str(output),
                          '--no_cuda','--skip_defect','--angpix','.7988','--dose_per_frame',str(69/76),
                          '--dose_weighting','--save_noDW','--write_relion_star']):
            self.cli.main()

    def check_failure(self, output):
        record=json.loads((output/'noise_nextgen.json').read_text())
        self.assertEqual(record['stage0_capture'],'incoherent')
        self.assertEqual(record['status'],'failed')
        self.assertGreaterEqual(len(record['stage0_diagnostics']['attempts']),2)
        failed=json.loads((output/'failed_movies.json').read_text())
        self.assertEqual([r['movie'] for r in failed],[str(self.noise)])
        self.assertFalse((output/'noise.mrc').exists())
        self.assertFalse((output/'noise.star').exists())

    def test_noise_only_cli_records_failure_and_exits_nonzero(self):
        output=self.root/'noise_only';output.mkdir()
        # Previous results must not survive as apparently valid current output.
        (output/'noise.mrc').write_text('stale')
        (output/'noise.star').write_text('stale')
        (output/'corrected_micrographs.star').write_text('stale')
        with self.assertRaises(SystemExit) as caught:self.call_cpu(self.noise,output)
        self.assertEqual(caught.exception.code,1);self.check_failure(output)
        self.assertFalse((output/'corrected_micrographs.star').exists())
        self.assertEqual(len(list((output/'failed_outputs').rglob('*.*'))),3)

    def check_neighbours(self, output, singles, relion):
        self.check_failure(output)
        self.assertEqual(len(json.loads((output/'run_summary.json').read_text())),3)
        for movie in self.good:
            for suffix in (['.mrc','_noDW.mrc'] if relion else ['.mrc','_DW.mrc']):
                a=np.fromfile(output/(movie.stem+suffix),dtype='<f4',offset=1024)
                b=np.fromfile(singles/movie.stem/(movie.stem+suffix),dtype='<f4',offset=1024)
                self.assertLess(float(np.linalg.norm(a-b)/np.linalg.norm(b)),3e-5)
        if relion:
            columns,rows=read_star_loop(output/'corrected_micrographs.star','micrographs')
            self.assertEqual(len(rows),2)
            for row in rows:
                for field in ('_rlnMicrographName','_rlnMicrographMetadata'):
                    path=Path(row[columns.index(field)]);path=path if path.is_absolute() else output/path
                    self.assertTrue(path.exists());self.assertNotIn('noise',path.stem)
            self.assertIn('failed_movies.json',(output/'corrected_micrographs.star').read_text())

    def test_cpu_three_movie_batch_retains_neighbours_and_star_census(self):
        source=self.root/'movies.star'
        source.write_text('data_movies\n\nloop_\n_rlnMicrographMovieName #1\n'+ '\n'.join(str(p) for p in [self.good[0],self.noise,self.good[1]])+'\n')
        singles=self.root/'singles'
        for movie in self.good:self.call_cpu(movie,singles/movie.stem)
        output=self.root/'batch';self.call_cpu(source,output)
        self.check_neighbours(output,singles,True)

    def test_native_prefetched_batch_retains_neighbours(self):
        from research.nextgen_mc.cuda.wrapper import get_cuda_backend
        if get_cuda_backend(0) is None:self.skipTest('native CUDA library unavailable')
        cfg=MotionCorrConfig(do_dose_weighting=True,tile_size=128,recon_fft_size=128,recon_pad=16)
        kwargs=dict(cfg=cfg,apix=.7988,voltage=300,dose_per_frame=69/76,skip_defect=True,save_noDW=True,quiet=True)
        integrated='write_relion_star' in inspect.signature(self.cli.run_movie_batch_cuda).parameters
        if integrated:kwargs['write_relion_star']=True
        singles=self.root/'native_singles'
        for movie in self.good:self.cli.run_movie_batch_cuda([movie],singles/movie.stem,**kwargs)
        output=self.root/'native_batch'
        self.cli.run_movie_batch_cuda([self.good[0],self.noise,self.good[1]],output,**kwargs)
        self.check_neighbours(output,singles,integrated)
        alone=self.root/'native_noise'
        records=self.cli.run_movie_batch_cuda([self.noise],alone,**kwargs)
        self.check_failure(alone)
        self.assertEqual(len(records),1)
        with self.assertRaises(SystemExit):self.cli._exit_if_all_failed(records)


if __name__=='__main__':unittest.main()
