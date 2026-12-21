"""Ground survey checks for planning and the road writer."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

import precensus as C
import network as N
import ribbon as R


class ObservedGroundTests(unittest.TestCase):
    @staticmethod
    def census(objects, *, cell=(0, 0)):
        body = C.Body("cluster", 10.0, 6.0, 50.0, 6.0, 2, 2,
                      {"wood_floor": 2}, "fixture", "2026-01-01T00:00:00Z")
        return C.Census("FIX", "FIX", "2026-01-01T00:00:00Z", "fixture",
                        16.0, [cell], [body], observed_objects=objects)

    @staticmethod
    def object(x, z, prefab="wood_floor"):
        return {"prefab": prefab, "x": x, "y": 50.0, "z": z}

    @staticmethod
    def stamp(positions):
        return R._rasterise([(0.0, 0.0), (20.0, 0.0)], 55.0,
                            lambda x, z: 50.0, placed=positions)

    def test_merged_saved_census_freezes_both_observed_objects_not_centroid(self):
        a = self.census([self.object(4.0, 6.0)])
        b = self.census([self.object(16.0, 6.0)], cell=(1, 0))
        merged = C.Census.merge([a, b], instrument="merged fixture")
        restored = C.Census.from_json(json.loads(json.dumps(merged.to_json())))
        protected = self.stamp(restored.placed_positions())
        centroid_only = self.stamp([(10.0, 6.0)])
        for x in (4.0, 16.0):
            with self.subTest(x=x):
                self.assertEqual(R.delta_at(protected["_comps"], x, 6.0), 0.0)
                self.assertGreater(R.delta_at(centroid_only["_comps"], x, 6.0), 1.0)

    def test_reused_cluster_numbers_keep_both_protected_footprints(self):
        from dataclasses import replace
        a = self.census([self.object(10., 6.)])
        b = self.census([self.object(42., 6.)], cell=(2, 0))
        b.bodies[0] = replace(b.bodies[0], x=42.)
        merged = C.Census.merge([a, b, b], instrument="overlapping surveys")
        saved = C.Census.from_json(json.loads(json.dumps(merged.to_json())))
        self.assertEqual(sorted(p.x for p in saved.pois()), [10., 42.])
        self.assertEqual(len({p.name for p in saved.pois()}), 2)
        self.assertEqual(a.bodies[0].name, b.bodies[0].name)
        again = C.Census.merge([saved, b], instrument="resumed survey")
        self.assertEqual(again.bodies, saved.bodies)

    def test_one_unobserved_part_cannot_become_measured_empty_on_merge(self):
        complete = self.census([])
        unknown = self.census(None, cell=(1, 0))
        for parts in ([complete, unknown], [unknown, complete]):
            with self.subTest(order=[p.cells for p in parts]):
                merged = C.Census.merge(parts, instrument="mixed fixture")
                with self.assertRaisesRegex(SystemExit, "observed object positions"):
                    merged.placed_positions()

    def test_measured_empty_and_unrecorded_population_remain_distinct(self):
        known = C.Census.from_json(self.census([]).to_json())
        unknown_doc = self.census(None).to_json()
        unknown_doc.pop("observed_objects")
        unknown = C.Census.from_json(unknown_doc)
        self.assertEqual(known.placed_positions(), [])
        with self.assertRaisesRegex(SystemExit, "re-survey"):
            unknown.placed_positions()

    def test_swamp_trees_leave_the_route_mask_only_when_targeted_for_clearing(self):
        import clear

        seg = dict(id="swamp", width_m=6., nodes=[[x, 0.] for x in range(31)],
                   profile_y=[50.] * 31, terrain_y=[50.] * 31, is_bridge=[False] * 31)
        trees = {"SwampTree2", "FirTree_small_dead"}
        objects = {name: dict(self.object(x, 0., name), id=name) for x, name in
                   [(4., "SwampTree2"), (8., "FirTree_small_dead"), (28., "wood_floor")]}
        objects["outside"] = dict(self.object(10., 30., "SwampTree2"), id="outside")
        clear.annotate(seg, objects, clear.clear_half_width(seg)[0], clear.lateral_fn(seg))
        plan = clear.plan_removals(seg, {"objects": list(objects.values())})
        self.assertEqual({name for c in plan["cylinders_clear"] for name in c["ids"]}, trees)
        self.assertEqual(plan["targeted"], 2)
        bodies = C.bodies_from_objects(objects.values(), lambda x, z: 50., "test", "", "")
        self.assertEqual([b.prefabs for b in bodies], [{"wood_floor": 1}])
        for name in ("StatueEvil", "GuckSack", "mudpile_beacon", "SwampTree2_log",
                     "SwampTree2_mod_hut", "LocationProxy"):
            self.assertTrue(clear.blocks(name), name)

    def test_freeze_population_uses_existing_prefab_and_engine_rules(self):
        rows = [self.object(4.0, 6.0), self.object(16.0, 6.0, "_ZoneCtrl"),
                self.object(8.0, 6.0, "Beech_small1"),
                self.object(12.0, 6.0, "UnknownSeatedModPiece")]
        census = self.census(rows)
        positions = census.placed_positions()
        protected = self.stamp(positions)
        unprotected = self.stamp([])
        for x in (4.0, 12.0):
            with self.subTest(protected=x):
                self.assertEqual(R.delta_at(protected["_comps"], x, 6.0), 0.0)
        for x in (8.0, 16.0):
            with self.subTest(not_seated=x):
                self.assertGreater(R.delta_at(unprotected["_comps"], x, 6.0), 1.0)
                self.assertGreater(R.delta_at(protected["_comps"], x, 6.0), 1.0)

    def test_nonfinite_protected_position_is_not_clear_ground(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "non-finite"):
                    self.census([self.object(value, 6.0)]).placed_positions()

    def test_frozen_save_producer_preserves_actual_observed_ground(self):
        rows = [self.object(0.0, 0.0, "_ZoneCtrl"),
                self.object(4.0, 6.0), self.object(16.0, 6.0)]
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "zdos.tsv"
            source.write_text("# independently supplied complete fixture rows\n")
            census = C.census_from_save(
                source, [(0.0, 0.0), (20.0, 0.0)], rows=rows,
                ground_of=lambda x, z: 50.0, world="FIX", seed="FIX",
                fingerprint="fixture-frozen-save")
        protected = self.stamp(census.placed_positions())
        for x in (4.0, 16.0):
            with self.subTest(x=x):
                self.assertEqual(R.delta_at(protected["_comps"], x, 6.0), 0.0)

    def test_native_plan_refuses_cliffs_its_observed_body_guard_causes(self):
        captured = {}
        original = R.stamp

        def observing_stamp(*args, **kwargs):
            captured.update(segment=args[0], patches=args[1])
            return original(*args, **kwargs)

        with patch.object(R, "stamp", side_effect=observing_stamp):
            self.stamp([])
        census = self.census([self.object(4.0, 6.0)])
        with patch.object(N, "_PLAN_PATCHES",
                          lambda field, zones: captured["patches"]), \
                patch.object(N, "_PLAN_PAD_KEEPOUTS", None), \
                patch.object(N, "_PLAN_KEEPOUTS", None), \
                patch.object(N, "_PLAN_PLACED_OBJECTS", None, create=True):
            unguarded = N._writer_water_once(captured["segment"], None)
            N._PLAN_PLACED_OBJECTS = census.placed_positions()
            guarded = N._writer_water_once(captured["segment"], None)
        self.assertEqual(unguarded["verdict"], "CLEAR")
        self.assertEqual(guarded["verdict"], "REFUSED")
        self.assertGreater(guarded["steps"], 0)
        self.assertEqual(guarded["drained"], 0)


class CensusFieldBoundaryTests(unittest.TestCase):
    def run_saved_census(self, *alternate_heights):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan, source, field = (root / name for name in ("plan.json", "zdos.tsv", "field.bin"))
            plan.write_text(json.dumps({"segments": [
                {"id": "road", "patch": "preferred", "nodes": [[24, 8], [25, 8]]},
            ]}))
            source.write_text("1\t_ZoneCtrl\t0\t0\t0\n2\tstone_wall_2x1\t24\t53\t8\n")
            windows = [("preferred", 0., 48.)] + [
                (f"overlap-{i}", 32., h) for i, h in enumerate(alternate_heights)
            ]
            data = bytearray(b"VHPATCH1" + struct.pack("<ii3si", 0, 3, b"FIX", len(windows)))
            for name, cx, height in windows:
                encoded = name.encode()
                data += struct.pack("<i", len(encoded)) + encoded
                data += struct.pack("<ffffi", cx, 0., 16., 1., 32)
                data += struct.pack("<f", height) * 1024 + bytes(1024)
            field.write_bytes(data)
            argv = ["precensus", "from_save", "--plan", str(plan), "--zdos", str(source),
                    "--field", str(field), "--out", str(root), "--band", "0"]
            with (patch.object(sys, "argv", argv),
                  patch.dict(os.environ, {"VH_WORLD": "FIX", "VH_SEED": "FIX"}),
                  redirect_stdout(io.StringIO())):
                C.main()
            return C.Census.load(root / "FIX-road-save.json")

    def test_outside_preferred_window_uses_measured_ground_under_the_body(self):
        census = self.run_saved_census(52.5, 52.5)
        body, = census.bodies
        self.assertEqual(body.blocking, 1)

    def test_outside_preferred_window_refuses_unread_or_conflicting_ground(self):
        for heights, reason in (((), "unread"), ((52.5, 53.), "disagree")):
            with self.subTest(heights=heights), self.assertRaisesRegex(ValueError, reason):
                self.run_saved_census(*heights)


class SurveyBandTests(unittest.TestCase):
    def test_north_bands_translate_only_matching_cell_aligned_sweeps(self):
        import north_itinerary as north

        base = [(-32., -16.), (31., -16.), (31., 0.), (-32., 0.)]
        lines = [{"nodes": [(x + dx, z + dz) for x, z in base]}
                 for dx, dz in ((0, 0), (-96, 64), (1, 0), (32, -32))]
        lines[-1]["nodes"][-1] = (-48., -32.)
        expected = [C.cells_for_band(line["nodes"], C.BAND_HALF_M) for line in lines]
        self.assertEqual(list(north._survey_bands(lines)), expected)

    def test_diagonal_band_includes_cell_corner_between_stations(self):
        nodes = [(22., 43.), (42., 23.)]
        corner_cell = (1, 1)
        # The closest point to (32, 32) is (32.5, 32.5). A station
        # sweep would miss the cell even though the road band enters it.
        for line in (nodes, nodes[::-1], [nodes[0], (32.5, 32.5), nodes[1]]):
            with self.subTest(line=line):
                self.assertIn(corner_cell, C.cells_for_band(line, .8))
                self.assertNotIn(corner_cell, C.cells_for_band(line, .7))

    def test_closed_band_keeps_both_touching_cells_on_lattice_edge(self):
        self.assertEqual(C.cells_for_band([(16., 1.), (16., 15.)], 0.),
                         [(0, 0), (1, 0)])
        self.assertEqual(C.cells_for_band([(16., 16.)], 0.),
                         [(0, 0), (0, 1), (1, 0), (1, 1)])


class RoadWriterCensusTests(unittest.TestCase):
    def run_writer(self, *, unread=False, regenerated_zone=None, include_census=True,
                   body_distance=None, waiver=False):
        import junction

        class ReachedJunction(Exception):
            pass

        nodes = [(40., 8.), (42., 8.)]
        cells = C.cells_for_band(nodes, 16.)
        if unread:
            cells.remove((1, 0))
        bodies = [C.Body("standing-house", 41., 8. + body_distance, 40., 0., 1, 1,
                         {"wood_floor": 1}, "fixture", "2026-01-01T00:00:00Z")
                  ] if body_distance is not None else []
        census = C.Census("FIX", "FIX", "2026-01-01T00:00:00Z", "fixture",
                          16., cells, bodies, observed_objects=[])
        self.assertEqual(C.coverage_gate(nodes, census)["verdict"], "COVERED")
        record = dict(id="census-road", cls="trunk", nodes=nodes, is_bridge=[False, False],
                      width_m=6., profile_y=[40., 40.],
                      census={"verdict": "COVERED"})
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            road = root / "segments.json"
            road.write_text(json.dumps({"segments": [record]}))
            observed = root / "survey.json"
            observed.write_text(json.dumps(census.to_json()))
            run = root / "ledger/runs/FIX"
            run.mkdir(parents=True)
            if regenerated_zone:
                event = dict(op="zones_generate", seq=1, ts="2026-02-01T00:00:00Z",
                             params={"zones": [regenerated_zone]})
                (run / "ledger.jsonl").write_text(json.dumps(event) + "\n")
            argv = ["ribbon.py", "build", "--validate", "--segment", record["id"],
                    "--segments", str(road), "--actor", "test"]
            if include_census:
                argv += ["--census", str(observed)]
            if waiver:
                argv += ["--census-waiver", "documented coverage exception"]
            stack.enter_context(redirect_stdout(io.StringIO()))
            # Isolate the census gate from independent profile/POI inputs and
            # stop before the next write precondition. No runtime is contacted.
            for owner, name, kwargs in (
                (R, "JUMPSTART", {"new": root}),
                (R, "SEED", {"new": "FIX"}),
                (R, "WORLD", {"new": "FIX"}),
                (R.worldseed, "apply", {"return_value": ("FIX", "FIX")}),
                (R.profilerefit, "require_native_profile", {"return_value": {}}),
                (R.poimod, "load", {"return_value": []}),
                (R.poimod, "load_mod_keepout", {"return_value": []}),
                (junction, "population_files", {"side_effect": ReachedJunction}),
                (sys, "argv", {"new": argv}),
            ):
                stack.enter_context(patch.object(owner, name, **kwargs))
            try:
                R.main()
            except ReachedJunction:
                return True
        self.fail("writer exited without judging the census")

    def test_unread_band_cell_refuses_even_with_every_station_covered(self):
        with self.assertRaisesRegex(SystemExit, r"1 of \d+.*band cells.*\(1, 0\)"):
            self.run_writer(unread=True)

    def test_stale_band_zone_refuses_but_unrelated_zone_does_not(self):
        with self.assertRaisesRegex(SystemExit, "generated AFTER"):
            self.run_writer(regenerated_zone=(0, 0))
        self.assertTrue(self.run_writer(regenerated_zone=(9, 9)))

    def test_old_centerline_label_without_census_does_not_authorize_write(self):
        with self.assertRaisesRegex(SystemExit, "requires --census"):
            self.run_writer(include_census=False)

    def test_fresh_full_band_does_not_authorize_a_known_body_conflict(self):
        for waiver in (False, True):
            with (self.subTest(waiver=waiver),
                  self.assertRaisesRegex(
                      SystemExit, r"protected census bodies inside hard clearance: 1\. "
                      r"standing-house.*6\.0 m.*9\.0 m")):
                self.run_writer(body_distance=6., waiver=waiver)

    def test_body_at_the_hard_clearance_limit_does_not_refuse_the_write(self):
        self.assertTrue(self.run_writer(body_distance=9.))


if __name__ == "__main__":
    unittest.main()
