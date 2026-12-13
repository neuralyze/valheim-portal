"""Exercise the emitted rim beside a bridge bank and a farther road return."""
import math
import unittest

import ribbon
from junction import SLIDE_PER_M, step_over_limit


class BankApronTests(unittest.TestCase):
    def test_farther_batter_cannot_steal_a_near_bank_apron(self):
        road = dict(
            id='bank-apron',
            nodes=[[0, 0], [-1.748315, -.971286], [-3.496629, -1.942572],
                   [-4.5, -2.5], [-4.5, -15], [-23, -15], [-23, -13], [-23, 20]],
            profile_y=[32.5] * 5 + [43.6] * 3,
            is_bridge=[False] * 5 + [True, False, False],
            terminal_caps=[False, True], width_m=6., length_m=0.,
        )

        def ground(x, z):
            return 32.5 + max(0., 2.271 - .47 * math.hypot(x + 2, z - 4))

        zones = [(0, 0), (-1, 0), (0, -1), (-1, -1)]
        patches = {f'z_{x}_{z}': ribbon._flat_patch(x, z, ground) for x, z in zones}
        compilers, _ = ribbon.stamp(road, patches, zones, ribbon.PadKeepOut([], []))

        def applied(x, z):
            return ground(x, z) + ribbon.delta_at(compilers, float(x), float(z))

        # The old order left the rim at 34.771 m beside the 32.5 m shoulder.
        # Verify the emitted heights, not just which band won the comparison.
        self.assertAlmostEqual(applied(-2, 3), 32.5, places=5)
        step = abs(applied(-2, 4) - applied(-2, 3))
        self.assertFalse(step_over_limit(step, SLIDE_PER_M), step)
