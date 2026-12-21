"""Exercise the real pad stamp and its pre-write exterior-step decision."""
import contextlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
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

    def test_subcentimetre_pad_write_can_create_an_unsafe_rim_step(self):
        tc = SB.tcdata
        surface = [40.] * tc.SAMPLES
        center = tc.PITCH // 2
        surface[center * tc.PITCH + center + 1] = 40.780
        patches = {"z_0_0": SB.FL.patchheights.Patch(
            "z_0_0", 0, 0, 32.5, 1, tc.PITCH, surface, [1] * tc.SAMPLES)}
        ground = SB._applied_ground(SimpleNamespace(led=SB._FakeLedger([], {})))
        comp = tc.Compiler(0, 0)
        comp.set_height(center, center, -.004)
        report = SB._pad_exterior_rim({(0, 0): comp}, patches, ground)
        edges = [row for row in report["caused_rows"]
                 if row["taken_xz"] == [0, 0] and row["rim_xz"] == [1, 0]]
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertAlmostEqual(edge["step_before_m"], .780, places=4)
        self.assertAlmostEqual(edge["step_after_m"], .784, places=4)

    def test_connected_foundation_preserves_its_flat_core_and_walkable_rim(self):
        patches = {"z_0_0": SB.FL.patchheights.Patch(
            "z_0_0", 0, 0, 32.5, 1, SB.tcdata.PITCH,
            [40.0] * SB.tcdata.SAMPLES, [1] * SB.tcdata.SAMPLES)}
        placements = [
            ({"id": name}, SB.FL._fx_place(name, x, 0, 6, 6, 42), [(0, 0)])
            for name, x in (("west", 0), ("east", 6))
        ]
        ground = SB._applied_ground(SimpleNamespace(led=SB._FakeLedger([], {})))
        raw, levels = {}, {}
        for _, place, zones in placements:
            SB.FL.build(place, patches, zones, SB.PAINT, SB.APRON_M, raw, levels)
        self.assertGreater(SB._pad_exterior_rim(raw, patches, ground)["caused"], 0)
        with patch.object(SB.FL, "placed_body_cover", return_value={"verdict": "covered"}):
            compiled, levels, _, rim, _, _ = SB._foundation_compilers(
                placements, patches, ground, {}, lambda _x, _z: False)
        heights = SB.tcdata.parse(compiled[(0, 0)].blob(levels[(0, 0)]))["heights"]

        def delta(x):
            return sum(heights.get(32 * SB.tcdata.PITCH + 32 + x, (0.0, 0.0)))

        self.assertEqual([delta(x) for x in (-3, 3, 9)], [2.0, 2.0, 2.0])
        self.assertGreater(delta(-4), 0.0)
        self.assertLess(delta(-4), delta(-3))
        self.assertEqual(rim["caused"], 0)
        with patch.object(SB.FL, "placed_body_cover", return_value={"verdict": "covered"}):
            with self.assertRaisesRegex(SystemExit, "stamp moves protected vertex"):
                SB._foundation_compilers(placements, patches, ground, {},
                                        lambda x, z: (x, z) == (3, 0))

    def test_fixed_stamp_and_predecessor_report_the_unrepairable_edge(self):
        patches = {"z_0_0": SB.FL.patchheights.Patch(
            "z_0_0", 0, 0, 32.5, 1, SB.tcdata.PITCH,
            [40.0] * SB.tcdata.SAMPLES, [1] * SB.tcdata.SAMPLES)}
        prior = SB.tcdata.Compiler(0, 0)
        prior.set_height(28, 32, .1)
        blob = prior.blob()
        key = SB.sha(blob)
        ledger = SB._FakeLedger([{
            "op": "terrain_write", "seq": 1, "actor": "Fixture",
            "params": {"name": "prior-road", "role": "road_segment",
                       "entries": [{"zone": [0, 0], "blob_sha256": key}]},
        }], {key: blob})
        ground = SB._applied_ground(SimpleNamespace(led=ledger))
        place = SB.FL._fx_place("foundation", 0, 0, 6, 6, 42)
        with patch.object(SB.FL, "placed_body_cover", return_value={"verdict": "covered"}):
            with self.assertRaisesRegex(
                SystemExit,
                r"immutable rim edge \(-4, 0\) to \(-3, 0\): .*1\.9000 m.*0\.7813 m",
            ):
                SB._foundation_compilers([({"id": "foundation"}, place, [(0, 0)])],
                                         patches, ground, {}, lambda _x, _z: False)

    def test_clear_road_leaves_later_foundation_room_to_grade_its_edge(self):
        road_rim, pad_rim, datum = self.road_then_foundation(79.94)
        self.assertEqual(road_rim["rim"]["verdict"], "CLEAR")
        self.assertEqual(road_rim["arrivals"], [])
        self.assertEqual(pad_rim["caused"], 0)
        self.assertAlmostEqual(datum, 80.01, places=5)

    def test_optional_road_earthwork_leaves_a_two_edge_path_to_pad(self):
        # The lower shoulder used to freeze the far side of a two-edge
        # transition: the foundation could fit neither edge at any radius.
        _, pad_rim, datum = self.road_then_foundation(79.7)
        self.assertEqual(pad_rim["caused"], 0)
        self.assertAlmostEqual(datum, 80.01, places=5)

    def road_then_foundation(self, profile_y):
        import ribbon

        datum = 80.01
        place = SB.FL._fx_place("house", 10.5, -7.5, 20., 20., datum)
        pads = ribbon.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="house", name="house", x=10.5, z=-7.5, hw=10.,
                 hd=10., datum_y=datum, role="site_pad", planned=True),
        ])
        road = dict(id="trunk", nodes=[[3.4, 29.4], [5.5, 7.5]],
                    profile_y=[profile_y, profile_y], is_bridge=[False, False],
                    width_m=6., connection_collar=False)
        zones = set(ribbon.segment_zones(road["nodes"], road["is_bridge"], road["width_m"]))
        zones.update(pads.approach_zones(road))

        def ground(x, z):
            shelf = (.5 if 6 <= x <= 7 else .25) if z == 2 and 1 <= x <= 20 else 0.
            return 78. + min(2., max(-.5, (z - 2) * .18)) + (x - 1) * .15 + shelf

        patches = {f"z_{x}_{z}": ribbon._flat_patch(x, z, ground) for x, z in zones}
        empty = SB._applied_ground(SimpleNamespace(led=SB._FakeLedger([], {})))
        road_comps, stats = ribbon.stamp(road, patches, sorted(zones), pads)
        road_rim = ribbon.judge_ordered_rim(
            road, road_comps, stats, patches, empty, pads, {}, [], "Fixture")
        entries, blobs = [], {}
        for zone, comp in road_comps.items():
            blob = comp.blob()
            key = SB.sha(blob)
            blobs[key] = blob
            entries.append(dict(zone=list(zone), blob_sha256=key))
        ledger = SB._FakeLedger([
            dict(op="terrain_write", seq=1, actor="Fixture",
                 params=dict(name="trunk", role="road_segment", entries=entries)),
        ], blobs)
        predecessor = SB._applied_ground(SimpleNamespace(led=ledger))
        with patch.object(SB.FL, "placed_body_cover", return_value={"verdict": "covered"}):
            _, _, _, pad_rim, _, stamps = SB._foundation_compilers(
                [({"id": "house"}, place, [(0, 0)])], patches, predecessor, {},
                lambda _x, _z: False)
        return road_rim, pad_rim, stamps[(2, 2)]

    def test_plan_and_apply_refuse_exact_predecessor_rim_before_work(self):
        import schema
        import writer
        import site_finder
        import live
        import ribbon

        tc = SB.tcdata
        prior = tc.Compiler(0, 0)
        prior.set_height(28, 32, .1)
        blob = prior.blob()
        key = SB.sha(blob)
        ledger = SB._FakeLedger([{
            "op": "terrain_write", "seq": 1, "actor": "Fixture",
            "params": {"name": "road_shelf", "role": "road_segment",
                       "profile": {"nodes": [[-4., 0.], [-10., 0.]]},
                       "entries": [{"zone": [0, 0], "centre": [0., 0.],
                                    "blob_sha256": key}]}},
        ], {key: blob})
        placed = SB.FL._fx_place("town-hall", 0., 0., 6., 6., 42.)
        unit = dict(id="town-hall", x=0., z=0., target_y=42.,
                    pad_w=6., pad_d=6., body="hall", yaw=0.)
        plan_claim = dict(site_id=unit["id"], name=unit["id"], x=0., z=0.,
                          hw=3., hd=3., datum_y=42.)
        fixture = Mock(led=ledger, actor="Fixture")
        fixture.close.return_value = {"status": "complete"}

        def measure(zones, *_):
            return {f"z_{x}_{z}": SB.FL.patchheights.Patch(
                f"z_{x}_{z}", *tc.zone_centre(x, z), 32.5, 1., tc.PITCH,
                [40.] * tc.SAMPLES, [1] * tc.SAMPLES) for x, z in zones}

        measured = {}

        def ensure(zones):
            measured.update(measure(zones))
            return []

        surface = SimpleNamespace(ensure=ensure, patch=lambda z: measured[f"z_{z[0]}_{z[1]}"])

        def clear_ground(builder, *_):
            builder.emit("objects_clear")
            return {"seqs": {}}, None

        for mode in ("plan", "apply"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                plan = root / "plan.json"
                plan.write_text('{"towns":{"town":{}}}')
                run = root / "ledger" / "fixture"
                (run / "blobs").mkdir(parents=True)
                (run / "blobs" / key).write_bytes(blob)
                manifest = dict(op="world_manifest", seq=0, prev=schema.GENESIS_PREV,
                                params=dict(world="fixture", seed_name="fixture"))
                records = [manifest, dict(ledger.records()[0], prev=schema.digest(manifest))]
                chain = "".join(json.dumps(row) + "\n" for row in records)
                (run / "ledger.jsonl").write_text(chain)
                argv = ["build.py", mode, "--site", "town", "--plan-json",
                        str(plan), "--no-portals"]
                output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                spawn = Mock(return_value=(root / "hall.plan", {"command_count": 1, "prefabs": ["hall"]}))
                dry_verdict = dict(verdict="clear", nearest=dict(name="none", dist_m=100),
                                   standoff_m=10, samples_tested=24)
                for owner, name, changes in (
                    (sys, "argv", {"new": argv}),
                    (writer, "RUNS", {"new": root / "ledger"}),
                    (SB, "PLACEMENTS", {"new": root}),
                    (live, "LiveBuilder", {"new": lambda **_: contextlib.nullcontext(fixture)}),
                    (SB.worldseed, "apply", {"return_value": ("fixture", "fixture")}),
                    (SB, "SCRATCH_ROOT", {"new": root}),
                    (SB, "require_plan_scope", {"return_value": {"seed": "fixture", "world": "fixture"}}),
                    (SB, "placements_doc", {"return_value": {"placements": [placed]}}),
                    (SB, "unit_records", {"return_value": [unit]}),
                    (SB, "locations_dump", {"return_value": str(plan)}),
                    (SB.clearance, "load", {"return_value": None}),
                    (ribbon, "planned_pad_claims", {"return_value": [plan_claim]}),
                    (SB.FL, "placed_body_cover", {"return_value": {"verdict": "covered"}}),
                    (SB.FL, "run_patchscan", {"side_effect": measure}),
                    (site_finder, "EngineSurface", {"return_value": surface}),
                    (SB, "prepare_unit_ground", {"side_effect": clear_ground}),
                    (SB, "clearing_ops", {"return_value": []}),
                    (SB, "location_check", {"return_value": dry_verdict}),
                    (SB, "sample_verdict", {"return_value": dry_verdict}),
                    (SB, "spawn_plan_file", {"new": spawn}),
                ):
                    stack.enter_context(patch.object(owner, name, **changes))
                self.assertNotEqual(SB.main(), 0)
                self.assertRegex(output.getvalue(), r"immutable rim edge .*1\.9000 m.*0\.7813 m")
                spawn.assert_not_called()
                self.assertEqual((run / "ledger.jsonl").read_text(), chain)
            fixture.emit.assert_not_called()

    def test_earlier_apron_preserves_two_edge_connection_to_later_pad(self):
        from junction import SLIDE_PER_M, step_over_limit
        from pad_transition import solve

        first, second = (0, 2), (2, 0)
        later = {second: 42.03}

        def natural(_):
            return 40.

        common = dict(generated=natural, step_limit_m=SLIDE_PER_M,
                      exceeds_step_limit=step_over_limit, clamp_m=8., dry_floor_m=30.001)
        earlier = solve({first: 42.}, radius_m=2, current=natural,
                        frozen=lambda _: False, reserved=later, future=later, **common)
        self.assertIsNone(earlier.refusal)
        self.assertNotIn(second, earlier.heights)

        def predecessor(point):
            return 42. if point == first else earlier.heights.get(point, natural(point))

        final = solve(later, radius_m=3, current=predecessor,
                      frozen=lambda p: p == first or p in earlier.heights,
                      reserved={first: 42.}, **common)
        self.assertIsNone(final.refusal)
        self.assertFalse(final.heights.keys() & earlier.heights.keys())
        self.assertTrue(final.heights)

    def test_apron_round_trips_within_the_existing_step_resolution(self):
        from junction import SLIDE_PER_M, step_over_limit
        from pad_transition import solve

        core = (0, 0)
        apron = {(1, 0), (2, 0)}
        for extra, should_clear in ((3e-5, True), (1e-3, False)):
            with self.subTest(extra=extra):
                high = 40.0 + 3 * SLIDE_PER_M + extra

                def ground(point):
                    return (40.2, 40.85, 41.6, high)[min(max(point[0], 0), 3)]

                fitted = solve({core: 40.0}, radius_m=2, current=ground,
                               generated=ground, frozen=lambda p: p not in apron | {core},
                               reserved={}, step_limit_m=SLIDE_PER_M,
                               exceeds_step_limit=step_over_limit,
                               clamp_m=8.0, dry_floor_m=30.001)
                if not should_clear:
                    self.assertEqual(fitted.refusal, "infeasible apron intervals")
                    continue
                self.assertIsNone(fitted.refusal)
                self.assertEqual(fitted.heights.keys(), apron)
                comp = SB.tcdata.Compiler(0, 0)
                for (x, z), height in {core: 40.0, **fitted.heights}.items():
                    comp.set_height(32 + x, 32 + z, height - ground((x, z)))
                decoded = SB.tcdata.parse(comp.blob())["heights"]
                profile = [ground((x, 0)) + sum(decoded.get(
                    32 * SB.tcdata.PITCH + 32 + x, (0.0, 0.0))) for x in range(4)]
                self.assertAlmostEqual(profile[0], 40.0, places=6)
                for a, b in zip(profile, profile[1:]):
                    self.assertFalse(step_over_limit(abs(b - a), SLIDE_PER_M))
