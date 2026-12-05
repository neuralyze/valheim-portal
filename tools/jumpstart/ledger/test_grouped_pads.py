"""Grouped foundations exercised at ledger append with native compiler bytes."""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import writer
from terraform import tcdata


class GroupedPadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = writer.Ledger.open(
            world="fixture", actor="grouped-pad-test", root=Path(temp.name),
            manifest={"schema_version": writer.schema.SCHEMA_VERSION,
                      "world": "fixture", "seed_name": "fixture", "seed": 1,
                      "world_version": 1, "world_gen_version": 1,
                      "game_build_anchor": "0" * 64, "modifiers": {},
                      "mods": {}, "tool": {}})
        self.samples = {(-2, 0): 1.0, (2, 0): 2.0, (8, 0): 0.5}
        self.group = {
            "name": "cohort", "role": "site_pad", "target_y": 20.0,
            "apron_m": 0.0,
            "pad_members": [
                {"site_id": "west", "centre": [-2, 0], "pad_w": 4, "pad_d": 4},
                {"site_id": "east", "centre": [2, 0], "pad_w": 4, "pad_d": 4},
            ],
        }

    def terrain(self, shape, samples, *, merged_from=None):
        comp = tcdata.Compiler(0, 0)
        for (x, z), delta in samples.items():
            comp.set_height(x + 32, z + 32, delta)
        sha = self.ledger.blob(comp.blob(20.0))
        entry = {"zone": [0, 0], "centre": [0, 0], "data_entry": "fixture",
                 "blob_sha256": sha, "generated_heights_sha256": "1" * 64,
                 "zone_generated_before": True,
                 "zone_generated_probe": "objects_count id=_ZoneCtrl pos=0,0 max=1",
                 "op_record": {"operations": comp.operations,
                               "last_op_point": [0, 20.0, 0],
                               "last_op_radius": comp.op_record()[3]}}
        if merged_from is not None:
            entry.update(merged_from=merged_from, merge_policy="union")
        return self.ledger.append(
            "terrain_write", params={
                **shape, "paint": "paved_cleared", "datum": "fixture ground",
                "entries": [entry],
                "location_check": {"dump": "fixture", "method": "MEASURED fixture",
                                   "nearest": None, "standoff_m": 0, "verdict": "clear"},
            }, wire=["deleteObjects -zone 0 0 -prefab _TerrainCompiler -force",
                     "spawn_object _TerrainCompiler from=0,0,0 data=fixture"],
            expect={"terrain_compiler": 1})

    def footprint(self, site, x):
        self.ledger.append(
            "zones_generate", params={"site_id": site, "pos": [x, 0],
                                       "max_m": 1, "zones": [[0, 0]]},
            wire=[f"zones_generate pos={x},0 max=1"], expect={"zone_ctrl": 1})

    def test_group_claims_use_exact_centres_and_update_members_independently(self):
        self.footprint("east", 27)
        cohort = self.terrain(self.group, self.samples)
        feet = writer._pad_claims(self.ledger.records())
        self.assertEqual([(f["name"], f["x"], f["datum_y"], f["seq"]) for f in feet],
                         [("west", -2, 20.0, cohort["seq"]),
                          ("east", 2, 20.0, cohort["seq"])])
        single = {"name": "east-reseat", "site_id": "east", "role": "site_pad",
                  "centre": [2, 0], "pad_w": 4, "pad_d": 4, "target_y": 22.0}
        later = self.terrain(single, self.samples, merged_from=[cohort["seq"]])
        feet = writer._pad_claims(self.ledger.records())
        self.assertEqual([(f["name"], f["x"], f["datum_y"], f["seq"]) for f in feet],
                         [("west", -2, 20.0, cohort["seq"]),
                          ("east-reseat", 2, 22.0, later["seq"])])

    def test_single_foundation_protects_its_recorded_footprint_without_sibling(self):
        single = {"name": "solo", "site_id": "solo", "role": "site_pad",
                  "centre": [2, 0], "pad_w": 4, "pad_d": 4, "target_y": 20.0}
        pad = self.terrain(single, {(2, 0): 1.0})
        road = {"name": "road", "role": "road_segment",
                "profile": {"nodes": [[2, 0, 20], [8, 0, 20]], "half_width_m": 1,
                            "shoulder_m": 0, "interp": "linear"}}
        with self.assertRaisesRegex(writer.LedgerError, "solo#"):
            self.terrain(road, {(2, 0): 2.0}, merged_from=[pad["seq"]])
        self.terrain(road, {(2, 0): 1.0, (5, 0): 2.0}, merged_from=[pad["seq"]])

    def test_road_must_name_and_preserve_both_members_and_group_transition(self):
        cohort = self.terrain(self.group, self.samples)
        road = {"name": "cohort", "role": "road_segment", "site_id": "west",
                "profile": {"nodes": [[-2, 0, 20], [8, 0, 20]], "half_width_m": 1,
                            "shoulder_m": 0, "interp": "linear"}}
        with self.assertRaisesRegex(writer.LedgerError, "would DESTROY"):
            self.terrain(road, self.samples)
        for point, owner in [((-2, 0), "west#"), ((2, 0), "east#"),
                             ((8, 0), "group transition")]:
            with self.subTest(point=point), self.assertRaisesRegex(writer.LedgerError, owner):
                self.terrain(road, {**self.samples, point: 4.0},
                             merged_from=[cohort["seq"]])
        without_east = {k: v for k, v in self.samples.items() if k != (2, 0)}
        with self.assertRaisesRegex(writer.LedgerError, "east#"):
            self.terrain(road, without_east, merged_from=[cohort["seq"]])
        self.terrain(road, {**self.samples, (12, 0): 0.75}, merged_from=[cohort["seq"]])

    def test_group_shape_cannot_masquerade_as_native_member_evidence(self):
        for section, key, value, message in [
            (None, "target_y", True, "finite target_y"),
            (None, "apron_m", -0.5, "nonnegative apron_m"),
            (None, "centre", None, "forbids top-level params.centre"),
            (None, "role", "road_segment", "requires role='site_pad'"),
            (None, "profile", None, "no profile"),
            (1, "site_id", "west", "distinct from"),
            (1, "centre", [float("inf"), 0], "finite"),
            (1, "pad_w", 0, "finite and positive"),
            (1, "centre", [16, 0], "shared stamped lattice samples"),
        ]:
            with self.subTest(section=section, key=key, value=value):
                shape = copy.deepcopy(self.group)
                target = shape if section is None else shape["pad_members"][section]
                target[key] = value
                with self.assertRaisesRegex(writer.LedgerError, message):
                    self.terrain(shape, self.samples)
        with self.assertRaisesRegex(writer.LedgerError, "no stamped TCData.*east"):
            self.terrain(self.group, {(-2, 0): 1.0, (8, 0): 0.5})
        self.assertEqual([r["op"] for r in self.ledger.records()], ["world_manifest"])


if __name__ == "__main__":
    unittest.main()
