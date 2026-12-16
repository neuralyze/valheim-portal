"""Bridge support must pass on the pieces the boardwalk will actually emit."""
import math
import unittest

import boardwalk


class BoardwalkSupportTests(unittest.TestCase):
    def test_rotated_floor_carries_its_own_lip_but_not_a_gap(self):
        for yaw in (14.2, 33.0, 71.0, 194.2):
            with self.subTest(yaw=yaw):
                dx, dz = math.sin(math.radians(yaw)), math.cos(math.radians(yaw))
                x, z = 1380.0, 1882.0
                tile = boardwalk.asm.Placed(
                    "wood_floor", x, 34.0, z, yaw, "test/deck", lateral=0.0)
                span = {"crossing_id": "rotated", "deck_y_REQUIRED": 34.0,
                        "bank_a": {"xz": [x - 10 * dx, z - 10 * dz]},
                        "bank_b": {"xz": [x, z]}}
                walking = [(tile, tile)]
                lip = boardwalk.deck_landfall(span, [tile], walking=walking)["bank_b"]
                self.assertTrue(lip["has_deck"])
                reach = dict(span, bank_a=span["bank_b"], bank_b={"xz": lip["xz"]})
                self.assertEqual(boardwalk.span_coverage_guard(
                    reach, [tile], walking=walking), [])
                lx, lz = lip["xz"]
                reach["bank_b"] = {"xz": [lx + dx * 1e-8, lz + dz * 1e-8]}
                self.assertTrue(boardwalk.span_coverage_guard(
                    reach, [tile], walking=walking))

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
