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
