"""Local detour stationing must not cut through protected ground."""
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import field
import north_detour
import route
from shore_road_preview import NativeShorePreview


class LocalBendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The mask uses only the supplied terrain, not the generated world spec.
        with patch.dict(sys.modules, {"spec": ModuleType("spec")}):
            cls.net = NativeShorePreview()._prepare()

    def setUp(self):
        heights = np.full((8, 8), 40.0)
        terrain = field.Field('bend', 3.5, 3.5, 4., 1., 8, heights,
                              np.ones((8, 8), dtype=np.uint8))
        self.corr = route.Corridor(terrain, cell_m=1.)
        self.corr.forbid = np.zeros((8, 8), dtype=bool)
        self.vertices = [(0., .45), (3., .45), (3., 3.)]

    def test_stationing_keeps_a_legal_bend_when_the_uniform_chord_is_blocked(self):
        self.corr.forbid[1, 2] = True
        uniform, _ = route.resample(self.vertices, self.net.STATION_M)
        self.assertFalse(self.net._bank_path_allowed(self.corr, uniform, None))

        stations = north_detour._local_bend_stations(self.net, self.corr, self.vertices)
        self.assertIsNotNone(stations)
        self.assertTrue(self.net._bank_path_allowed(self.corr, stations, None))
        self.assertEqual((stations[0], stations[-1]), (self.vertices[0], self.vertices[-1]))
        self.assertIn(self.vertices[1], stations)

    def test_stationing_cannot_bypass_a_block_on_the_bend_itself(self):
        self.corr.forbid[1, 2] = True
        self.corr.forbid[0, 3] = True
        self.assertIsNone(north_detour._local_bend_stations(self.net, self.corr, self.vertices))


if __name__ == '__main__':
    unittest.main()
