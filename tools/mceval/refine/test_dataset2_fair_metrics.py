import unittest
from pathlib import Path
import numpy as np
from .dataset2_fair_metrics import compare


class FairMetricsTests(unittest.TestCase):
    def test_primary_contrast_uses_grouped_reference(self):
        def reader(path):
            arm=path.parts[path.parts.index('proj')+1]
            snr={'v1':1.,'v1_grouped':2.,'v2_capture_fix':2.2}[arm]
            parent=path.parent.name
            if parent.startswith('PostProcess_seed') and arm=='v2_capture_fix':
                snr+={'101':-.02,'202':0.,'303':.02}[parent.removeprefix('PostProcess_seed')]
            if parent.startswith('pp_lomo_') and arm=='v2_capture_fix':
                snr*=1+{'a':-.01,'b':0.,'c':.01}[parent.removeprefix('pp_lomo_')]
            return {'general':{'_rlnFinalResolution':'2.3','_rlnBfactorUsedForSharpening':'-50'},
                    'fsc':{'_rlnAngstromResolution':np.linspace(8,2.5,30),
                           '_rlnFourierShellCorrelationCorrected':np.full(30,snr/(2+snr))}}
        result=compare(Path('/unused'),'v2_capture_fix','v1_grouped',[101,202,303],['a','b','c'],reader=reader)
        self.assertAlmostEqual(result['rho_by_seed']['mean'],1.1)
        self.assertAlmostEqual(result['rho_lomo']['value'],1.1)
        self.assertGreater(result['rho_lomo']['jackknife_se'],0)
        self.assertAlmostEqual(result['rho_seed_ci95'][0],1.1-4.3027*.01/np.sqrt(3))
        default=compare(Path('/unused'),'v2_capture_fix','v1',[101,202,303],['a','b','c'],reader=reader)
        self.assertAlmostEqual(default['rho_by_seed']['mean'],2.2)

    def test_missing_paired_seed_is_not_a_pass(self):
        for seeds in [[101,202],[101,101,202],[101,101,202,303]]:
            with self.assertRaisesRegex(ValueError,'three paired'):
                compare(Path('/unused'),'v2_capture_fix','v1_grouped',seeds,['a','b'])

if __name__=='__main__':unittest.main()
