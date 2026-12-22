"""New deck choices must fit together before becoming immutable datums."""
from pathlib import Path
import sys
import unittest

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from roads import network as N


class DetectedBankLevelTests(unittest.TestCase):
    def choice(self, first, last, low, high, preferred):
        return dict(first=first, last=last, lower_y=low, upper_y=high,
                    preferred_y=preferred)

    def test_common_bank_height_requires_overlap_and_legal_interval(self):
        def road(name, z, height):
            return dict(id=name, width_m=6., crossings=[dict(
                crossing_id=name + "-span", single_H_both_banks=True,
                bank_a=dict(detected_xz=[10., 0.], xz=[10., z]), bank_b={},
                required_deck_y=height, legal_deck_y_interval=[height, 36.])])

        low, high = road("low", 0., 32.5), road("high", 4., 33.5)
        expected = {"low": {"low-span": 33.5}}
        self.assertEqual(N._shared_bank_targets([low, high]), expected)
        self.assertEqual(N._shared_bank_targets([high, low]), expected)
        self.assertEqual(N._shared_bank_targets([low, road("far", 8., 34.)]), {})
        low["crossings"][0]["legal_deck_y_interval"][1] = 33.
        self.assertEqual(N._shared_bank_targets([low, high]), {})

    def test_only_free_banks_detour_around_unrelated_fixed_landings(self):
        road = {"from": "town", "to": "ridge", "width_m": 6.,
                "crossings": [{"bank_a": {"xz": [10., 0.]}, "bank_b": {}}]}
        def landing(node, x):
            return {"width_m": 4., "terminal_owners": {
                "b": {"node": node, "root_xz": [x, 0.]}}}
        dock = landing("dock", 21.)
        others = [landing("town", 10.), landing("far", 50.), dock]
        self.assertEqual(list(N._nearby_landings(road, others)), [(dock, [21., 0.], 6.)])
        road["terminal_owners"] = landing("town", 10.)["terminal_owners"]
        self.assertEqual(list(N._nearby_landings(road, others)), [])
        road["search_trace"] = {"nodes": [[0., 0.], [10., 0.], [20., 0.]]}
        dock["terminal_owners"]["b"]["bank_xz"] = dock["terminal_owners"]["b"].pop("root_xz")
        self.assertEqual(list(N._nearby_landings(road, others)), [(dock, [21., 0.], 6.)])

    def test_adjacent_legal_decks_choose_a_joinable_full_profile(self):
        s = np.arange(6, dtype=float)
        terrain = np.array([33.7] * 3 + [32.5] * 3)
        lo, hi = terrain - 7., terrain + 7.
        held = np.zeros(6, dtype=bool)
        choices = [self.choice(0, 2, 33.3, 35., 33.7),
                   self.choice(3, 5, 32.5, 36., 32.5)]
        heights = N._choose_bank_levels(lo, hi, held, s, choices, [.08, .25])
        self.assertIsNotNone(heights)
        for choice, height in zip(choices, heights):
            self.assertGreaterEqual(height, choice['lower_y'])
            self.assertLessEqual(height, choice['upper_y'])
            N._hold_profile(lo, hi, held,
                            slice(choice['first'], choice['last'] + 1), height)
        fitted = N.routemod.fit_ladder(
            terrain, s, lo, hi, np.ones(6, dtype=bool), [.08, .25],
            pts=np.column_stack((s, np.zeros_like(s))), width_m=6.,
            grade=.625, batter_m=12., lattice_m=1., held=held)
        self.assertTrue(fitted['terrain_feasible'])
        self.assertIn(fitted['joined']['verdict'], ('CLEAR', 'JOINED'))
        np.testing.assert_allclose(fitted['y'][:3], heights[0], atol=1e-9)
        np.testing.assert_allclose(fitted['y'][3:], heights[1], atol=1e-9)
        self.assertLessEqual(float(np.max(np.abs(np.diff(fitted['y'])))), .08 + 1e-9)

    def test_declared_bank_cannot_be_replaced_by_a_new_deck_choice(self):
        s = np.arange(5, dtype=float)
        lo, hi = np.zeros(5), np.full(5, 40.)
        held = np.zeros(5, dtype=bool)
        N._hold_profile(lo, hi, held, 0, 30.6)
        before = lo.copy(), hi.copy(), held.copy()
        result = N._choose_bank_levels(
            lo, hi, held, s, [self.choice(0, 2, 33., 35., 34.)], [.25])
        self.assertIsNone(result)
        for actual, original in zip((lo, hi, held), before):
            np.testing.assert_array_equal(actual, original)

    def test_overlapping_incompatible_decks_cannot_erase_each_other(self):
        s = np.arange(5, dtype=float)
        result = N._choose_bank_levels(
            np.zeros(5), np.full(5, 40.), np.zeros(5, dtype=bool), s,
            [self.choice(0, 2, 31., 32., 31.5),
             self.choice(2, 4, 34., 35., 34.5)], [.08, .25])
        self.assertIsNone(result)

    def test_bed_floor_is_not_lowered_to_reach_a_fixed_terminal(self):
        s = np.arange(4, dtype=float)
        lo, hi = np.zeros(4), np.full(4, 40.)
        held = np.zeros(4, dtype=bool)
        N._hold_profile(lo, hi, held, 3, 30.6)
        result = N._choose_bank_levels(
            lo, hi, held, s, [self.choice(0, 2, 33., 35., 34.)], [.08, .25])
        self.assertIsNone(result)

    def test_legal_deck_at_authored_grade_beats_preferred_steeper_deck(self):
        # S2's measured bank datums require 2.004 m of rise. The observed
        # 8 m approach is impossible even at 25%; a longer approach can
        # carry the same lower legal deck at 12%, but not the preferred one.
        lo, hi = np.full(4, 28.), np.full(4, 40.)
        held = np.zeros(4, dtype=bool)
        N._hold_profile(lo, hi, held, slice(0, 2), 32.5)
        deck = [self.choice(2, 3, 34.504, 38.374, 35.5)]
        self.assertIsNone(N._choose_bank_levels(
            lo, hi, held, np.array([0., 6., 14., 20.]), deck, [.12, .25]))
        height, = N._choose_bank_levels(
            lo, hi, held, np.array([0., 6., 23., 29.]), deck, [.12, .25])
        self.assertGreaterEqual(height, 34.504)
        self.assertLessEqual((height - 32.5) / 17., .12 + 1e-9)


if __name__ == '__main__':
    unittest.main()
