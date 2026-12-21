"""A full-size district can fit between the coarse grid's outer blocks."""
import unittest

import numpy as np

from settlements import sites as S


class TownDistrictTests(unittest.TestCase):
    def test_exact_dry_district_and_one_missing_row(self):
        n = 512
        heights = np.full((n, n), 25., np.float32)
        heights[168:344, 168:344] = 35.
        terrain = S.T.Field('coast', 0., 0., n/2, 1., n, heights,
                            np.full((n, n), S.T.BIOME_CODE['Meadows'], np.uint8))
        picker = S.Picker.__new__(S.Picker)
        picker.fields = {'coast': terrain}
        picker.installations = []
        picker.loc = S.clearance.Locations(
            np.array([[500., 500.]]), ['spawn'], ['StartTemple'], np.array([10.]),
            np.array([True]), np.array([40.]), (500., 500.), {})

        def candidates():
            picker.blocks = {'coast': S.decimate(terrain)}
            picker.wdist = {}
            return picker.town(patches=('coast',))

        self.assertEqual([(s.x, s.z) for s in candidates()], [(0., 0.)])
        heights[168, :] = 25.
        self.assertEqual(candidates(), [])
