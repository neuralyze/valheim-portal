"""Numeric native closure regressions; no world, ledger or source-wiring assertions."""
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "terraform"), str(HERE.parent)]
import ribbon as R
import junction as J
from rim_coupling import continue_component

# Exact offline W7 neighbourhood, translated so the contradicted cell is (0,0).
# Columns: cell, genuine generated Heightmap height, emitted height, native claim.
W7 = [((-2, 0), 41.43546676635742, 38.78742042564188, (4.956288934273308, 37.259)),
 ((-1, -3), 39.281558990478516, 36.19937125301344, (4.5, 34.63680000000001)),
 ((-1, -2), 39.69807434082031, 36.980656879520154, (5.5, 34.63680000000001)),
 ((-1, -1), 40.277496337890625, 39.89119046863168, (6.369050164663491, 37.259)),
 ((-1, 0), 40.677825927734375, 39.40299398171299, (5.737863280010837, 37.263940753699984)),
 ((-1, 1), 40.87375259399414, 39.042868240851, (5.153377422668201, 37.36046541207625)),
 ((0, -3), 38.510353088378906, 36.079371253013434, (4.5, 34.5168)),
 ((0, -2), 38.92292785644531, 36.86065687952015, (5.5, 34.5168)),
 ((0, -1), 39.61670684814453, 37.641942506026865, (6.5, 34.5168)),
 ((0, 0), 40.11080551147461, 40.106462657262405, (6.54926717608631, 37.333471227954085)),
 ((0, 1), 40.413490295410156, 39.746336916400416, (5.9647813187436745, 37.42999588633035)),
 ((0, 2), 40.833343505859375, 39.33728120024945, (5.438648729234064, 37.432)),
 ((1, -2), 38.361236572265625, 36.74065687952015, (5.5, 34.396800000000006)),
 ((1, -1), 39.09151077270508, 37.52194250602687, (6.5, 34.396800000000006)),
 ((1, 0), 39.65049743652344, 38.30322813253358, (7.360671072161651, 37.403001702208186)),
 ((1, 1), 39.96563720703125, 39.0845137590403, (6.799919117165965, 37.432))]


class CoupledRimTests(unittest.TestCase):
    def test_existing_w7_step_is_refused_only_when_the_write_worsens_it(self):
        # This measured W7 cardinal pair was reported pre-existing even
        # though the decoded compiler raised the taken edge by 0.828 m.
        rim, taken = (-1136, 1212), (-1136, 1211)
        before = {rim: 29.7064, taken: 30.7495}
        for height, verdict in ((31.5775, "REFUSED"), (30.7495, "CLEAR"), (30.70, "CLEAR")):
            with self.subTest(height=height):
                after = {**before, taken: height}
                measured = J.rim_transfer({taken: height}, lambda x,z: before.get((x,z)),
                                          height_after=lambda x,z: after.get((x,z)))
                self.assertEqual(measured["verdict"], verdict)
                rows = measured["caused_rows"] if verdict == "REFUSED" else measured["pre_existing_rows"]
                self.assertEqual([(r["rim_xz"], r["taken_xz"]) for r in rows],
                                 [(list(rim), list(taken))])

    def setup_surface(self, ground, written, claims, *, road=(), before=None,
                      fixed=None, refuse=None, foreign=None, max_rounds=None):
        comp = R.tcdata.Compiler(0, 0)
        comps = {(0, 0): comp}
        patches = {"z_0_0": R._flat_patch(0, 0, ground)}
        road = set(road)
        batter = {}
        for c, h in written.items():
            gx, gy = R.tcdata.vertex_mask_index(*comp.centre, *c)
            g = R.appliedmod.generated_at(patches, *c)
            comp.set_height(gx, gy, h - g)
            if c not in road:
                batter[c] = (0, 0, gx, gy, g)
        stats, records = {}, []
        before = before or ground
        fixed = fixed or (lambda *c: None)
        refuse = refuse or (lambda *a: None)
        foreign = foreign or (lambda *c: None)

        def after(x, z):
            f = fixed(x, z)
            if f is not None:
                return f
            got = R.delta_at(comps, x, z)
            return ground(x, z) + got

        def judge():
            taken = {c: after(*c) for c in written.keys() | batter.keys()
                     if abs(after(*c) - before(*c)) > R.appliedmod.AUTHOR_TOLERANCE_M}
            return J.rim_transfer(taken, before, height_after=after, top=10000)

        def close():
            options = {} if max_rounds is None else {"max_rounds": max_rounds}
            R.close_rim(comps, patches, batter, road, claims, stats,
                        J.SLIDE_PER_M, before_at=before, refuse=refuse,
                        foreign=foreign, edge_m=3., grade=R.BATTER_GRADE,
                        fixed_at=fixed, refeather=lambda: None,
                        record=lambda c, cause, h: records.append((c, cause, h)),
                        **options)
        return after, judge, close, stats, records, comps

    def w7(self, **options):
        generated = {c: g for c, g, h, claim in W7}
        ground = lambda x, z: generated.get((x, z), 60.)
        written = {c: h for c, g, h, claim in W7}
        claims = {c: claim for c, g, h, claim in W7}
        return self.setup_surface(ground, written, claims, **options)

    def test_conflicting_movable_neighbours_close_as_a_component(self):
        after, judge, close, stats, records, comps = self.w7()
        original = judge()
        self.assertGreater(original['caused'], 0)
        self.assertTrue(any(r['rim_xz'] == [0, 0] for r in original['caused_rows']))
        hi = after(0, -1) + J.SLIDE_PER_M
        lo = after(0, 1) - J.SLIDE_PER_M
        self.assertGreater(lo, hi)  # Actual numerical sequential contradiction.
        close()
        self.assertEqual(judge()['caused'], 0)
        for z in (-1, 1):
            self.assertLessEqual(abs(after(0, z) - after(0, 0)), J.SLIDE_PER_M + 1e-8)
        # Include codec precision, rather than only the in-memory assignment.
        for zone, comp in list(comps.items()):
            parsed = R.tcdata.parse(comp.blob())
            decoded = R.tcdata.Compiler(*zone)
            for i, (level, smooth) in parsed['heights'].items():
                gy, gx = divmod(i, R.tcdata.PITCH)
                decoded.set_height(gx, gy, level, smooth)
            comps[zone] = decoded
        self.assertEqual(judge()['caused'], 0)

    def test_real_pins_are_not_algorithmic_unclosable_cells(self):
        pins = {(0, -1): 37.641942506026865, (0, 1): 39.746336916400416}
        for mode in ('road', 'pad', 'placed', 'poi', 'foreign', 'foreign_band'):
            with self.subTest(mode=mode):
                options = {}
                if mode == 'road':
                    options['road'] = pins
                elif mode == 'pad':
                    options['fixed'] = lambda x, z: pins.get((x, z))
                elif mode in ('placed', 'poi'):
                    options['refuse'] = lambda x, z, g, d, mode=mode: mode if (x, z) in pins else None
                else:
                    def foreign(x, z, mode=mode):
                        h = pins.get((x, z))
                        if h is None:
                            return None
                        return ({'paved': True} if mode == 'foreign' else
                                {'paved': False, 'lo': h, 'hi': h, 'surface': h})
                    options['foreign'] = foreign
                after, judge, close, stats, records, comps = self.w7(**options)
                old = {c: after(*c) for c in pins}
                close()
                self.assertEqual({c: after(*c) for c in pins}, old)
                self.assertGreater(judge()['caused'], 0)

    def single_cell(self, *, fixed=None, refuse=None, generated=40., before=40., claim=(4., 40.)):
        ground = lambda x, z: generated if (x, z) == (0, 0) else before
        return self.setup_surface(
            ground, {(-1, 0): before - 1.5, (0, 0): before + .004},
            {(0, 0): claim}, road={(-1, 0)}, before=lambda *c: before,
            fixed=fixed, refuse=refuse, max_rounds=0)

    def test_diagonal_corner_outside_component_is_checked(self):
        for pad_height, should_move in ((40., True), (41., False)):
            with self.subTest(pad_height=pad_height):
                fixed = lambda x, z: pad_height if (x, z) == (1, 1) else None
                after, judge, close, stats, records, comps = self.single_cell(fixed=fixed)
                original = after(0, 0)
                close()
                if should_move:
                    self.assertLess(after(0, 0), original - .5)
                    affected = [r for r in judge()['caused_rows']
                                if r['rim_xz'] == [1, 1] and r['taken_xz'] == [0, 0]]
                    self.assertEqual(affected, [])
                else:
                    self.assertEqual(after(0, 0), original)
                    self.assertEqual(after(1, 1), 41.)

    def test_delta_sensitive_native_refusal_cannot_commit(self):
        def refusal(x, z, generated, delta):
            return 'placed' if (x, z) == (0, 0) and delta < 0. else None
        after, judge, close, stats, records, comps = self.single_cell(refuse=refusal)
        original = after(0, 0)
        close()
        self.assertEqual(after(0, 0), original)
        self.assertTrue(any(c == (0, 0) and cause == 'placed' for c, cause, h in records))

    def test_own_band_and_apply_clamp_are_binding(self):
        for options in ({'claim': (3.1, 45.)}, {'generated': 48.}):
            with self.subTest(options=options):
                after, judge, close, stats, records, comps = self.single_cell(**options)
                original = after(0, 0)
                close()
                self.assertEqual(after(0, 0), original)
                self.assertGreater(abs(after(-1, 0) - after(0, 0)), J.SLIDE_PER_M)

    def test_submerged_bank_cannot_be_cut_for_a_closure(self):
        after, judge, close, stats, records, comps = self.single_cell(
            generated=29.5, before=29.5, claim=(4., 29.5), refuse=lambda x, z, g, d: R.batter_water_gate(g, d)
        )
        original = after(0, 0)
        close()
        self.assertEqual(after(0, 0), original)

    def test_rim_resolution_preserves_unworsened_cliffs_and_real_pins(self):
        results = R.selftest_rim_before_resolution(verbose=False)
        self.assertEqual(results['current_closure']['verdict'], 'CLEAR')
        self.assertEqual(results['genuinely_preexisting']['verdict'], 'CLEAR')
        self.assertEqual(results['placed']['verdict'], 'REFUSED')

    def test_component_budget_is_bounded_and_deterministic(self):
        heights = {(0, 0): 40., (-1, 0): 38., (1, 0): 42.}
        def height(c):
            return heights.get(c, 40.)
        band = lambda c: (30., 50.) if c in heights else None
        options = dict(height=height, band=band, validate=lambda assignment: True,
                       edge_limit=lambda a,b: J.SLIDE_PER_M if a[1] == b[1] else None)
        first = continue_component((0, 0), max_cells=1, **options)
        self.assertEqual(first['assignment'], {})
        self.assertEqual(first['status'], 'bounded')
        solved = continue_component((0, 0), max_cells=3, **options)
        self.assertEqual(solved, continue_component((0, 0), max_cells=3, **options))
        self.assertEqual(solved['status'], 'clear')
        for c, y in solved['assignment'].items():
            for dx in (-1, 1):
                n = (c[0] + dx, c[1])
                self.assertLessEqual(abs(y - solved['assignment'].get(n, height(n))),
                                     J.SLIDE_PER_M + 1e-8)


    def test_blocked_chain_retargets_the_road_core_not_the_rim(self):
        # The untouched shoulder cannot sit within one step of both the
        # hillside and the lowered carriageway. Move the owning profile,
        # then let the same compiler close and judge the shoulder again.
        core = (2, 0)
        ground = lambda x, z: 42. - .7 * min(2., max(0., x))

        def surface(y, *, hold=False):
            return self.setup_surface(
                ground, {core: y}, {(1, 0): (4., 40.7), core: (0., y)},
                road=(core,), fixed=(lambda x, z: y if (x, z) == core
                                    else None) if hold else None, max_rounds=0)

        after, judge, close, stats, _, _ = surface(40.)
        close()
        self.assertGreater(judge()['caused'], 0)
        target, = stats['rim_closure'].get('profile_targets', ())
        self.assertEqual(target['xz'], core)
        self.assertAlmostEqual(target['delta_m'], 2. - 2. * J.SLIDE_PER_M)
        self.assertEqual(after(0, 0), 42.)
        _, rerender, reclose, _, _, _ = surface(40. + target['delta_m'] + .001)
        reclose()
        self.assertEqual(rerender()['caused'], 0)

        _, judge, close, stats, _, _ = surface(40., hold=True)
        close()
        self.assertGreater(judge()['caused'], 0)
        self.assertFalse(stats['rim_closure'].get('profile_targets'))

    def test_static_protection_inside_earthwork_retargets_only_the_road(self):
        ground_pin, core = (0, 0), (2, 0)
        ground = lambda x, z: 42. - .7 * min(2., max(0., x))

        def surface(y, cause):
            return self.setup_surface(
                ground, {core: y}, {ground_pin: (5., y), (1, 0): (4., y), core: (0., y)},
                road=(core,), refuse=lambda x, z, g, d: cause if (x, z) == ground_pin else None,
                max_rounds=0)

        for cause in ('poi', 'protected', 'placed'):
            with self.subTest(cause=cause):
                after, judge, close, stats, _, _ = surface(40., cause)
                close()
                self.assertGreater(judge()['caused'], 0)
                self.assertEqual(after(*ground_pin), 42.)
                target, = stats['rim_closure'].get('profile_targets', ())
                self.assertEqual(target['xz'], core)
                self.assertAlmostEqual(target['delta_m'], 2. - 2. * J.SLIDE_PER_M)
                reread, rerender, reclose, _, _, _ = surface(40. + target['delta_m'] + .001, cause)
                reclose()
                self.assertEqual(rerender()['caused'], 0)
                self.assertEqual(reread(*ground_pin), 42.)


class EmittedRimTests(unittest.TestCase):
    class Predecessor:
        def __init__(self, delta):
            self.delta = delta

        def delta_at(self, x, z):
            return self.delta(x, z) if callable(self.delta) else self.delta

        def sample(self, x, z, by=None):
            return self.delta_at(x, z), None

    def judge(self, comps, patches, prior_delta=0.0):
        stats = {"clip_at": [], "ray_skip_at": [], "closure_refused_at": []}
        return R.judge_rim({}, comps, stats, patches, self.Predecessor(prior_delta),
                           R.PadKeepOut([], []), {})

    def test_rim_refuses_step_in_serialized_compiler_not_raw_raster(self):
        from accept.instruments import GROUND_QUANTUM_M

        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        raw = 4.5 - 1e-7
        comp.set_height(i, i, raw)
        level, smooth = R.tcdata.parse(comp.blob())["heights"][i * R.tcdata.PITCH + i]
        self.assertEqual(level + smooth, 4.5)
        # The original slope and unencoded proposal both clear the same gate.
        rim_height = 44.5 - (J.SLIDE_PER_M + GROUND_QUANTUM_M + 5e-8)
        patch = R._flat_patch(0, 0, lambda x, z: 40.0 if (x, z) == (0, 0) else rim_height)
        before = rim_height - 40.0
        self.assertFalse(J.step_over_limit(40.0 + raw - rim_height, J.SLIDE_PER_M))
        judged = self.judge({(0, 0): comp}, {"z_0_0": patch},
                            prior_delta=lambda x, z: before if (x, z) == (0, 0) else 0.0)
        self.assertEqual(judged["rim"]["verdict"], "REFUSED")
        self.assertEqual(judged["height_after"](0, 0), 40.0 + level + smooth)

    def test_ordered_rim_refuses_unsafe_edge_to_unbuilt_pad(self):
        # T7's decoded Stenvik rim, translated to one compiler's centre.
        patch = R._flat_patch(0, 0, lambda x, z: {
            (0, 0): 48.7086, (1, 0): 48.625,
        }.get((x, z), 47.0713))
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        comp.set_height(i, i, 47.0713 - 48.7086)
        pads = R.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="house", name="house", x=1., z=0., hw=.25,
                 hd=.25, datum_y=46.29, role="site_pad", planned=True),
        ])
        self.assertEqual(pads.finished_y(1, 0), 46.29)
        self.assertIsNone(pads.finished_y(0, 0))
        road = dict(id="trunk", nodes=[[-28., 0.], [0., 0.]],
                    profile_y=[47.0713, 47.0713], is_bridge=[False, False], width_m=6.)
        stats = {"clip_at": [], "ray_skip_at": [], "closure_refused_at": []}
        comps, patches = {(0, 0): comp}, {"z_0_0": patch}
        judged = R.judge_ordered_rim(
            road, comps, stats, patches, self.Predecessor(0.), pads, {}, [], "factory")
        rim = judged["rim"]
        self.assertEqual(rim["verdict"], "REFUSED")
        edge, = (r for r in rim["caused_rows"]
                 if r["taken_xz"] == [0, 0] and r["rim_xz"] == [1, 0])
        self.assertAlmostEqual(edge["step_after_m"], 1.5537)
        self.assertAlmostEqual(judged["height_after"](1, 0), 48.625)

        # If the predecessor has already brought the neighbour down to the
        # written road, then the actual emitted edge is walkable.
        live = self.Predecessor(lambda x, z: 47.0713 - 48.625 if (x, z) == (1, 0) else 0.)
        judged = R.judge_ordered_rim(road, comps, stats, patches, live, pads, {}, [], "factory")
        self.assertEqual(judged["rim"]["verdict"], "CLEAR")

    def test_future_pad_cannot_discharge_an_owned_road_step(self):
        # West Tower's road froze the apron vertex while still below the fixed pad.
        generated = 80.43262481689453
        patch = R._flat_patch(0, 0, lambda x, z: {
            (0, 0): generated, (1, 0): 80.22129821777344,
        }.get((x, z), 81.00258386135101))
        pads = R.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="house", name="house", x=1., z=0., hw=.25,
                 hd=.25, datum_y=82.63, role="site_pad", planned=True),
        ])
        stats = {"clip_at": [], "ray_skip_at": [], "closure_refused_at": []}
        i = R.tcdata.PITCH // 2

        def edge(rows):
            return [r for r in rows if r["taken_xz"] == [0, 0] and r["rim_xz"] == [1, 0]]

        for height, payable in ((81.00258386135101, False), (82.2, True)):
            with self.subTest(height=height):
                comp = R.tcdata.Compiler(0, 0)
                comp.set_height(i, i, height - generated)
                result = R.judge_rim({}, {(0, 0): comp}, stats, {"z_0_0": patch},
                                     self.Predecessor(0.), pads, {})
                if payable:
                    self.assertFalse(edge(result["rim"]["caused_rows"]))
                else:
                    self.assertEqual(result["rim"]["verdict"], "REFUSED")
                    self.assertFalse(edge(result["rim_owed"]))
                    unsafe, = edge(result["rim"]["caused_rows"])
                    self.assertAlmostEqual(unsafe["step_after_m"], 1.6274, places=4)
                    self.assertIn("refused pad_immutable_edge", result["labels"])

    def test_approach_cut_preserves_walkable_side_edge_to_laid_apron(self):
        laid = {(x, z): "site" for x in range(8, 17) for z in range(-4, 5)}
        pads = R.PadKeepOut([("site", 12., 0., 4., 4.)], [],
                            {"site": {"levelled": True, "pad_y": 40.}}, laid)
        road = dict(id="trunk", nodes=[[-12., 0.], [4., 0.]], profile_y=[40., 40.],
                    is_bridge=[False, False], width_m=2., connection_collar=False)
        zones = R.segment_zones(road["nodes"], road["is_bridge"], road["width_m"])
        ground = lambda x, z: 40.3 if x >= 7 else 40.
        patches = {f"z_{x}_{z}": R._flat_patch(x, z, ground) for x, z in zones}

        def pad_delta(x, z):
            if (x, z) == (8, 1):
                return .52
            return -.3 if (x, z) in laid else 0.

        comps, stats = R.stamp(road, patches, zones, pads, live_delta_at=pad_delta)
        judged = R.judge_ordered_rim(
            road, comps, stats, patches, self.Predecessor(pad_delta), pads, {}, [], "factory")
        self.assertEqual(judged["arrivals"], [])
        writes = {(x, z): d for x, z, d in R.encoded_height_vertices(comps)}
        self.assertNotIn((8, 1), writes)
        self.assertLess(writes[7, 1], 0.)
        step = abs(ground(8, 1) + pad_delta(8, 1) - (ground(7, 1) + writes[7, 1]))
        self.assertFalse(J.step_over_limit(step, J.SLIDE_PER_M), step)
        self.assertEqual(judged["rim"]["verdict"], "CLEAR")

    def test_road_before_pad_closes_rim_to_actual_reserved_ground(self):
        pads = R.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="house", name="house", x=10.5, z=-7.5, hw=10.,
                 hd=10., datum_y=80.01, role="site_pad", planned=True),
        ])
        road = dict(id="trunk", nodes=[[3.4, 29.4], [5.5, 7.5]],
                    profile_y=[79.94, 79.94], is_bridge=[False, False],
                    width_m=6., connection_collar=False)
        zones = set(R.segment_zones(road["nodes"], road["is_bridge"], road["width_m"]))
        zones.update(pads.approach_zones(road))

        def ground(x, z):
            return 78. + min(2., max(-.5, (z - 2) * .18)) + (x - 1) * .15

        def prior_delta(x, z):
            if z != 2 or not 1 <= x <= 20:
                return 0.
            return .5 if 6 <= x <= 7 else .25

        patches = {f"z_{x}_{z}": R._flat_patch(x, z, ground) for x, z in zones}
        comps, stats = R.stamp(road, patches, sorted(zones), pads, live_delta_at=prior_delta)
        judged = R.judge_ordered_rim(
            road, comps, stats, patches, self.Predecessor(prior_delta), pads, {}, [], "factory")
        self.assertNotIn((1, 2), {(x, z) for x, z, _ in R.encoded_height_vertices(comps)})
        pad_edge = judged["height_after"](1, 2)
        self.assertEqual(pad_edge, 78.25)
        step = abs(judged["height_after"](1, 3) - pad_edge)
        self.assertFalse(J.step_over_limit(step, J.SLIDE_PER_M), step)
        self.assertEqual(judged["rim"]["verdict"], "CLEAR")
        self.assertEqual(judged["arrivals"], [])

    def test_rim_does_not_charge_a_nonowning_boundary_sample(self):
        west, east = R.tcdata.Compiler(0, 0), R.tcdata.Compiler(1, 0)
        west.set_height(R.tcdata.PITCH - 1, R.tcdata.PITCH // 2, 1.0)
        patches = {f"z_{x}_0": R._flat_patch(x, 0, lambda _x, _z: 40.0) for x in (0, 1)}
        judged = self.judge({(0, 0): west, (1, 0): east}, patches, prior_delta=1.0)
        self.assertEqual(judged["height_after"](32, 0), 41.0)
        self.assertNotIn((32, 0), judged["taken_after"])
        self.assertEqual(judged["rim"]["verdict"], "CLEAR")

    def test_diagonal_rim_refuses_loss_of_the_previously_walkable_corner(self):
        # The high corner was usable before, but the low corner is now
        # the easier of two unsafe paths. Compare each surface's best path.
        old = {(0, 0): 40., (1, 0): 40.7, (0, 1): 39.1, (1, 1): 40.}
        patch = R._flat_patch(0, 0, lambda x, z: old.get((x, z), 40.))
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        comp.set_height(i, i, -.5)
        judged = self.judge({(0, 0): comp}, {"z_0_0": patch})
        rows = [row for row in judged["rim"]["caused_rows"]
                if row["taken_xz"] == [0, 0] and row["rim_xz"] == [1, 1]]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["step_before_m"], .7)
        self.assertAlmostEqual(rows[0]["step_after_m"], .9)

    def test_subcentimetre_road_write_can_create_unsafe_rim(self):
        patch = R._flat_patch(0, 0, lambda x, z: 39.22 if (x, z) == (1, 0) else 40.)
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        comp.set_height(i, i, .004)
        judged = self.judge({(0, 0): comp}, {"z_0_0": patch})
        self.assertNotIn((0, 0), judged["taken_after"])
        rows = [row for row in judged["rim"]["caused_rows"]
                if row["taken_xz"] == [0, 0] and row["rim_xz"] == [1, 0]]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["step_before_m"], .780)
        self.assertAlmostEqual(rows[0]["step_after_m"], .784)

    def test_minor_write_does_not_absorb_the_existing_ownership_rim(self):
        patch = R._flat_patch(0, 0, lambda x, z: 39.42 if (x, z) == (1, 0) else 40.)
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        comp.set_height(i, i, .2)
        comp.set_height(i + 1, i, -.004)
        judged = self.judge({(0, 0): comp}, {"z_0_0": patch})
        rows = [row for row in judged["rim"]["caused_rows"]
                if row["taken_xz"] == [0, 0] and row["rim_xz"] == [1, 0]]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["step_after_m"], .784)

    def test_arrival_pin_follows_only_same_owner_and_datum_lattice_overlap(self):
        def pad(id, x, z=0., *, owner='town', y=46.29, role='site_pad'):
            return dict(site_id=id, name=id, x=x, z=z, hw=1.25, hd=1.25, datum_y=y,
                        settlement_id=owner, role=role, planned=True)

        pads = R.pad_keepouts_from_chain([], [], planned=[
            pad('arrival', 0.), pad('wing', 2.4), pad('far-wing', 4.4),
            pad('lower', -2.4, y=46.16), pad('foreign', 0., 2.4, owner='other'),
            pad('installation', 0., -2.4, role='installation_pad'), pad('separate', 7.1),
        ])
        pins = pads.arrival_foundation_ids({'arrival'})
        self.assertEqual(pads.finished_y(5, 0, only=pins), 46.29)
        for point in ((-2, 0), (0, 2), (0, -2), (7, 0)):
            self.assertIsNotNone(pads.finished_y(*point))
            self.assertIsNone(pads.finished_y(*point, only=pins))


class PriorArrivalTests(unittest.TestCase):
    def test_existing_worst_step_cannot_hide_a_new_failed_transition(self):
        pads = R.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="destination", name="destination",
                 x=14., z=0., hw=4., hd=4., datum_y=40.)])
        prior = dict(id="old", seq=1, actor="factory", reconcile_authority=False,
                     nodes=[[-40., 0.], [0., 0.]], width_m=2.)
        road = dict(nodes=[[7., -4.], [7., 4.]], profile_y=[40., 40.],
                    is_bridge=[False, False])
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        comp.set_height(i + 7, i, .9)

        def before(x, z):
            return 41.3 if x == 2 else 40.

        def after(x, z):
            return R.rim_height_after(x, z, 40., {(0, 0): comp},
                                      lambda a, b: before(a, b) - 40.)

        old = {f["check"]: f["measured"] for f in pads.arrivals(prior, before)}
        new = {f["check"]: f["measured"] for f in pads.arrivals(prior, after)}
        self.assertEqual(new, old)
        verdict = R.prior_arrival_judgement(
            road, [prior], pads, {(0, 0): comp}, before, after, "factory")
        self.assertEqual({f["check"] for f in verdict["failures"]},
                         {"terminus_berm", "terminus_step"})
        self.assertEqual(verdict["claims"], [])

    def test_arrival_feedback_does_not_pin_unrelated_writes_on_the_walk(self):
        pads = R.pad_keepouts_from_chain([], [], planned=[
            dict(site_id="destination", name="destination",
                 x=14., z=0., hw=4., hd=4., datum_y=40.)])
        prior = dict(id="old", seq=1, actor="factory", reconcile_authority=True,
                     nodes=[[-40., 0.], [0., 0.]], width_m=2.)
        road = dict(nodes=[[0., 1.], [10., 1.]], profile_y=[40., 40.],
                    is_bridge=[False, False])
        comp = R.tcdata.Compiler(0, 0)
        i = R.tcdata.PITCH // 2
        for x, delta in ((0, -.1), (3, -.1), (7, .4)):
            comp.set_height(i + x, i, delta)
        comps = {(0, 0): comp}

        def before(_x, _z):
            return 40.

        def after(x, z):
            return R.rim_height_after(x, z, 40., comps, lambda _x, _z: 0.)

        verdict = R.prior_arrival_judgement(
            road, [prior], pads, comps, before, after, "factory")
        self.assertEqual([f["check"] for f in verdict["failures"]], ["terminus_berm"])
        self.assertEqual([c["taken_xz"] for c in verdict["claims"]], [[7, 0]])

        # An unchanged hump can become illegal when the later writer lowers
        # the road endpoint which set the berm height cap.
        lower = R.tcdata.Compiler(0, 0)
        lower.set_height(i, i, .05)
        comps[(0, 0)] = lower

        def raised(x, _z):
            return {0: 40.25, 1: 40.25, 2: 40.25, 3: 40.4}.get(x, 40.)

        def after_lowering(x, z):
            return R.rim_height_after(x, z, 40., comps,
                                      lambda a, b: raised(a, b) - 40.)

        verdict = R.prior_arrival_judgement(
            road, [prior], pads, comps, raised, after_lowering, "factory")
        self.assertEqual([f["check"] for f in verdict["failures"]], ["terminus_berm"])
        self.assertEqual([c["taken_xz"] for c in verdict["claims"]], [[0, 0]])

    def test_prior_step_repair_uses_only_vertices_needed_to_restore_the_walk(self):
        for diagonal, changes, causal in (
                (False, {(5, 0): -1., (6, 0): -.1, (8, 0): -.1}, [5, 0]),
                (True, {(4, 4): -.6, (4, 5): .4, (5, 4): .4, (7, 7): -.1},
                 [4, 4])):
            with self.subTest(diagonal=diagonal):
                z = 14. if diagonal else 0.
                pads = R.pad_keepouts_from_chain([], [], planned=[
                    dict(site_id="destination", name="destination",
                         x=14., z=z, hw=4., hd=4., datum_y=40.)])
                prior = dict(id="old", seq=1, actor="factory",
                             reconcile_authority=True, width_m=2.,
                             nodes=[[-40., -40. if diagonal else 0.], [0., 0.]])
                road = dict(nodes=[[0., 1.], [10., 11. if diagonal else 1.]],
                            profile_y=[40., 40.], is_bridge=[False, False])
                comp = R.tcdata.Compiler(0, 0)
                i = R.tcdata.PITCH // 2
                for (x, z), delta in changes.items():
                    comp.set_height(i + x, i + z, delta)
                comps = {(0, 0): comp}

                def after(x, z):
                    return R.rim_height_after(x, z, 40., comps, lambda _x, _z: 0.)

                verdict = R.prior_arrival_judgement(
                    road, [prior], pads, comps, lambda _x, _z: 40., after, "factory")
                self.assertEqual([f["check"] for f in verdict["failures"]],
                                 ["terminus_step"])
                self.assertEqual([c["taken_xz"] for c in verdict["claims"]], [causal])


if __name__ == '__main__':
    unittest.main()
