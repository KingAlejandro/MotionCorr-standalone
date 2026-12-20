import unittest
import numpy as np
from .dataset2_prepare import bin_frame

class PreparationTests(unittest.TestCase):
    def test_gain_before_bin_and_tiff_row_conversion(self):
        # Rows are distinct; a missed/doubled vertical flip changes the result.
        tiff=np.repeat(np.arange(1,9,dtype=np.float32)[:,None],8,axis=1)
        gain=np.repeat(np.array([1,1,2,2,3,3,4,4],dtype=np.float32)[:,None],8,axis=1)
        actual=bin_frame(tiff[::-1],gain)
        np.testing.assert_array_equal(actual,np.array([[148,148],[132,132]],dtype=np.float32))
    def test_geometry_rejected(self):
        with self.assertRaises(ValueError):bin_frame(np.ones((7,8)),np.ones((7,8)))
        with self.assertRaises(ValueError):bin_frame(np.ones((8,8)),np.ones((4,4)))

if __name__=='__main__':unittest.main()
