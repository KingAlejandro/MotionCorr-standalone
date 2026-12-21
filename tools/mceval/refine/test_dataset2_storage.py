import unittest
from .dataset2_storage import projected_workspace_bytes


class StorageProjectionTests(unittest.TestCase):
    def test_allocated_maps_are_not_reserved_twice(self):
        # 50GB includes9GB of the11GB LOMO peak; a2GB movie operation needs54.
        self.assertEqual(projected_workspace_bytes(50,2,9,11),54)

    def test_unwritten_map_peak_is_reserved(self):
        self.assertEqual(projected_workspace_bytes(43,2,0,11),56)
        self.assertGreater(projected_workspace_bytes(43,2,0,11),55)

    def test_completed_maps_cannot_reduce_the_measured_total(self):
        self.assertEqual(projected_workspace_bytes(50,2,12,11),52)

if __name__=='__main__':unittest.main()
