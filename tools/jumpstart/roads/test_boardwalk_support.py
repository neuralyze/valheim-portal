"""Bridge support must pass on the pieces the boardwalk will actually emit."""
import unittest

import boardwalk


class BoardwalkSupportTests(unittest.TestCase):
    def test_deeper_bed_can_keep_all_guards_with_denser_bents(self):
        deck_y = 34.0
        length = 29.0
        span = {
            "crossing_id": "constructed-deep-channel",
            "segment": "constructed-trunk",
            "bank_a": {"xz": [0.0, 0.0], "ground_y": deck_y},
            "bank_b": {"xz": [length, 0.0], "ground_y": deck_y},
            "span_m": length,
            "deck_width_m": 6.0,
            "bank_level_run_m": 6.0,
            "single_H_both_banks": True,
            "deck_y_REQUIRED": deck_y,
            "legal_deck_y_interval": [deck_y, deck_y],
            "water_surface_y": 30.0,
            "terminal_banks": [],
        }
        bed = boardwalk.asm.Bed.applied(
            lambda x, _z: 23.0 if 0.0 < x < length else deck_y,
            "constructed banks and deep channel",
        )

        prepared = boardwalk.prepare_geometry(span, bed)

        self.assertEqual({key: rows for key, rows in prepared["guards"].items() if rows}, {})

    def test_high_shelf_can_land_on_level_bench_without_outer_row(self):
        deck_y = 32.5
        length = 29.0
        span = {
            "crossing_id": "level-bench-below-shelf",
            "segment": "test-road",
            "bank_a": {"xz": [0.0, 0.0], "ground_y": deck_y},
            "bank_b": {"xz": [length, 0.0], "ground_y": deck_y},
            "span_m": length,
            "deck_width_m": 4.0,
            "bank_level_run_m": 6.0,
            "single_H_both_banks": True,
            "deck_y_REQUIRED": deck_y,
            "legal_deck_y_interval": [deck_y, deck_y],
            "water_surface_y": 30.0,
            "terminal_banks": [],
        }

        def surface(x, _z, shelf_start=2.4):
            if 0.0 < x < length:
                return 29.0
            return deck_y + min(0.8, max(0.0, (-x - shelf_start) * 1.3))

        bed = boardwalk.asm.Bed.applied(surface, "level road bench below an inland shelf")
        prepared = boardwalk.prepare_geometry(span, bed)

        self.assertEqual({key: rows for key, rows in prepared["guards"].items() if rows}, {})
        self.assertTrue(prepared["verdict"]["ok"])
        land = boardwalk.deck_landfall(span, prepared["pieces"])
        self.assertLess(land["bank_a"]["outboard_of_bank_m"], 2.0)
        self.assertGreater(land["bank_b"]["outboard_of_bank_m"], 2.0)
        self.assertEqual(land["bank_a"]["deck_y"], deck_y)

        shallow_bench = boardwalk.asm.Bed.applied(
            lambda x, z: surface(x, z, shelf_start=0.5), "shelf extends to the shorter landing")
        refused = boardwalk.prepare_geometry(span, shallow_bench)
        self.assertTrue(refused["guards"]["abutment"] or refused["guards"]["seating"])
