"""A narrow coastal shelf can be invisible to the coarse placement search."""
import unittest

import numpy as np

import solve_placements as solve


class RenderedCoastalNominationTests(unittest.TestCase):
    def test_narrow_dry_shelf_can_nominate_without_releasing_a_protected_shelf(self):
        sf = solve.SF
        field_type = solve._crossings_survey().W.Field
        height = np.full((129, 129), 26., dtype=np.float32)
        height[62:67, 16:33] = 30.  # Protected, flatter shelf at the west end.
        height[62:67, 96:113] = np.linspace(30., 30.8, 17)
        biome = np.full(height.shape, sf.BIOME_ID['meadows'], dtype=np.uint8)
        field = field_type('measured-shelf', 0., 0., 64.5, 1., 129, height, biome)
        coarse = dict(n=16, step=8, extent=64, height=np.full((16, 16), 26.),
                      biome=np.full((16, 16), sf.BIOME_ID['meadows'], dtype=np.uint8))
        req = dict(near_xz=[0., 0.], within_m=58., coastal=True, coastal_within_m=12.,
                   biome='Meadows', footprint_m=17., footprint_xz_m=[17., 5.],
                   min_height_m=-.5, max_height_m=1., max_flat_m=.9, max_grade_pct=10.)
        avoid = np.array([[-40., 0.]])
        declared, _, _ = solve.solve_coarse(coarse, {}, avoid, req, [], True, (0., 0.))
        self.assertFalse(any(not sf.violations(site, req) for site in declared))
        nominations = solve._rendered_candidates(
            field, coarse, {}, avoid, req, [], (0., 0.), lambda *_: None)
        self.assertEqual([(p['x'], p['z'], p['_swap']) for p in nominations],
                         [(40., 0., False)])
        _, x, z, half, step = sf.patch_request(nominations, req, 'shore')[0]
        self.assertEqual((x - half + step / 2) % 1, 0.)
        self.assertEqual((z - half + step / 2) % 1, 0.)


if __name__ == '__main__':
    unittest.main()
