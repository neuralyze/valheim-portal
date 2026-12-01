"""Exercise the real pad stamp and its pre-write exterior-step decision."""
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from settlements import build as SB


class SettlementPadRimTests(unittest.TestCase):
    def emit(self, target, *, predecessor=None):
        place = SB.FL._fx_place("rim-pad", 0.0, 0.0, 6.0, 6.0, target)
        patches = SB.FL._fx_patches([(0, 0)])
        comps, levels = {}, {}
        stats = SB.FL.build(place, patches, [(0, 0)], SB.PAINT, SB.APRON_M, comps, levels)
        if predecessor is None:
            ledger = SB._FakeLedger([], {})
        else:
            # Real previously emitted bytes: a level shelf surrounds this pad.
            prior = SB.tcdata.Compiler(0, 0)
            for iz in range(22, 43):
                for ix in range(22, 43):
                    prior.set_height(ix, iz, predecessor - 30.0)
            blob = prior.blob()
            key = SB.sha(blob)
            ledger = SB._FakeLedger([{"op": "terrain_write", "seq": 1, "actor": "Fixture",
                                    "params": {"name": "prior-shelf", "role": "road_segment",
                                               "entries": [{"zone": [0, 0], "blob_sha256": key}]}}],
                                  {key: blob})
        builder = SimpleNamespace(led=ledger, srv=SimpleNamespace(rc=None),
                                  emit=Mock(return_value={"seq": 2}), observe=Mock())
        unit = {"id": "rim-pad", "target_y": target, "x": 0.0, "z": 0.0,
                "pad_w": 6.0, "pad_d": 6.0}
        with ExitStack() as stack:
            for owner, name, value in (
                (SB, "flatten_pad", (stats, comps, levels, patches)),
                (SB.FL, "ungenerated_zones", []),
                (SB.FL, "placed_body_cover", {"verdict": "covered"}),
                (SB, "zone_probe", {"count": 1}),
                (SB, "zone_compiler", True),
                (SB, "terrain_entries", ([], [], [])),
                (SB, "delta_gate", {"verdict": "clear"}),
                (SB, "sample_verdict", {"verdict": "clear"}),
                (SB, "terrain_record", {"params": {}, "wire": [], "requires": {},
                                        "expect": {}, "meta": {}}),
            ):
                stack.enter_context(patch.object(owner, name, return_value=value))
            try:
                report = SB.emit_pad(builder, place, unit, "fixture", None, regrade=False)
            except SystemExit:
                builder.emit.assert_not_called()
                raise
        builder.emit.assert_called_once()
        return report

    def test_pad_that_can_reach_datum_still_refuses_an_unsafe_edge(self):
        with self.assertRaisesRegex(SystemExit, "exterior rim.*step"):
            self.emit(32.0)

    def test_same_pad_clears_against_a_real_predecessor_shelf(self):
        report = self.emit(32.0, predecessor=31.6)
        self.assertEqual(report["seqs"]["terrain_write"], 2)
        self.assertEqual(report["pad_rim"]["caused"], 0)
        self.assertGreater(report["pad_rim"]["rim_pairs_judged"], 0)
