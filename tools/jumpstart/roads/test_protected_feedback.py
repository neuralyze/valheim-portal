"""Protected-ground retry geometry, independent of any world's producer."""
from __future__ import annotations

import copy
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import network as net


def _corridor():
    n, step = 97, 2.0
    field = net.fieldmod.Field(
        'protected-feedback', 0., 0., n * step / 2., step, n,
        np.full((n, n), 60., dtype=np.float32),
        np.ones((n, n), dtype=np.uint8))
    corr = net.routemod.Corridor(
        field, cell_m=step, grade_max=.25,
        grade_weight=0., roughness_weight=0., biome_penalty={})
    corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
    corr.unread = np.zeros_like(corr.forbid)
    return corr


class ProtectedFeedbackTests(unittest.TestCase):
    def test_dry_low_shoulder_moves_inland_but_high_bank_stays(self):
        pts = [(float(i), 0.) for i in range(25)]
        arc = np.arange(len(pts), dtype=float)
        detected = [dict(stations=[7, 15])]
        _, windows = net.crossing_windows(pts, arc, detected)
        low = np.full(len(pts), net.WATER_LEVEL + 5.)
        low[6] = net.WATER_LEVEL + 1.
        net._extend_wet_banks(pts, arc, detected, windows, low, 2,
                              net.routemod.DECK_CLEARANCE_M)
        self.assertEqual(detected[0]["stations"], [5, 15])

    def test_submerged_chord_bank_extends_without_consuming_the_next_span(self):
        pts = [(float(i), 0.) for i in range(40)]
        arc = np.arange(len(pts), dtype=float)
        detected = [dict(stations=[5, 10]), dict(stations=[17, 23])]
        free, windows = net.crossing_windows(pts, arc, detected)
        low = np.full(len(pts), net.WATER_LEVEL + 1.)
        low[11] = net.WATER_LEVEL - .25
        self.assertFalse(free[12])
        free, adjusted = net._extend_wet_banks(pts, arc, detected, windows, low, 12)
        self.assertTrue(free[12])
        self.assertEqual(adjusted[0][1:3], (4, 15))
        self.assertEqual(adjusted[1][1:3], (16, 24))

    def test_descent_follows_low_shelf_without_forbidding_high_ground(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        corr.forbid = ~(((abs(x) <= 60.) & np.isin(z, [0., 16.])) |
                        ((abs(x) == 60.) & (z >= 0.) & (z <= 16.)))
        mask = corr.forbid.copy()
        # Both paths are locally traversable at the corridor's .25 ceiling.
        corr.S[:] = 35. + np.where(z == 0., .20 * np.maximum(60. - abs(x), 0.), 0.)
        bank, pad = (-60., 0.), (60., 0.)
        self.assertIn((0., 0.), corr.search(bank, pad))
        for owner in (dict(bank_xz=bank, datum_y=35.),
                      dict(kind="waterfront_terminal", root_xz=bank, datum_y=35.)):
            corr.guidance = net._bank_descent_cost(corr, owner, .12)
            for a, b in ((bank, pad), (pad, bank)):
                self.assertIn((0., 16.), corr.search(a, b))
        np.testing.assert_array_equal(corr.forbid, mask)

    def test_protected_toe_and_high_ground_need_one_detour(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        # Two short routes: one clips a protected slope, the other cannot
        # descend to the fixed bank at 11%. The outer shelf avoids both.
        corr.forbid = ~(((abs(x) <= 90.) & np.isin(z, [0., 28., -60.])) |
                        ((abs(x) == 90.) & (z >= -60.) & (z <= 28.)))
        a, b = (-90., 0.), (90., 0.)
        mask = corr.forbid.copy()
        inputs = dict(s=np.array([0., 90., 180.]), lo=np.array([35., 46., 32.]),
                      hi=np.array([50., 55., 32.]), held=np.array([False, False, True]))
        points = [a, (0., 28.), b]
        for reverse in (False, True):
            if reverse:
                inputs = {k: v[::-1] for k, v in inputs.items()}
                inputs['s'] = 180. - inputs['s']
                points.reverse()
            corr.guidance = net._bank_rim_guidance(
                corr, points, inputs, .11, [(0., 0.)], 21.)
            path = corr.search(points[0], points[-1])
            self.assertIn((0., -60.), path)
            self.assertEqual(corr.guidance[corr.cell_of(*a)], 0.)
            self.assertEqual(corr.guidance[corr.cell_of(*b)], 0.)
            np.testing.assert_array_equal(corr.forbid, mask)
        self.assertIsNone(net._bank_rim_guidance(
            corr, points, inputs, .18, [(0., 0.)], 21.))

    def test_cut_and_fill_faces_require_the_same_batter_clearance(self):
        corr = _corridor()
        physical = {k: getattr(corr, k).copy() for k in
                    ('H', 'Hmin', 'Hmax', 'water', 'forbid', 'unread')}
        # Both faces differ by 7.5931 m: one is a road cut below protected
        # ground, the other a road filled above it. The signed fill-only
        # formula gave the cut zero reach and never moved its alignment.
        kwargs = dict(half_m=3., grade=.7812856265, reach_m=21.)
        cut = net.keepout_standoff_forbid(
            corr, [(0., 0., 9., 63.2185, 70.8116)], **kwargs)
        fill = net.keepout_standoff_forbid(
            corr, [(0., 0., 9., 70.8116, 63.2185)], **kwargs)
        np.testing.assert_array_equal(cut, fill)
        self.assertTrue(cut[corr.cell_of(20., 0.)])
        self.assertFalse(cut[corr.cell_of(28., 0.)])
        for name, values in physical.items():
            np.testing.assert_array_equal(getattr(corr, name), values)
        self.assertIsNone(corr.guidance)

    def test_cut_feedback_moves_real_search_without_moving_its_endpoints(self):
        corr = _corridor()
        original = corr.search((-72., 18.), (72., 18.))
        overlay = net.keepout_standoff_forbid(
            corr, [(0., 0., 9., 63.2185, 70.8116)],
            half_m=3., grade=.7812856265, reach_m=21.)
        guided = copy.copy(corr)
        guided.forbid = corr.forbid | overlay
        alternate = guided.search(original[0], original[-1])
        self.assertNotEqual(alternate, original)
        self.assertEqual((alternate[0], alternate[-1]),
                         (original[0], original[-1]))
        for point in alternate:
            self.assertFalse(overlay[corr.cell_of(*point)])
        self.assertFalse(corr.forbid.any())

    def test_protected_reach_retains_cut_extreme_when_other_faces_are_filled(self):
        # Aggregating only maximum road height and minimum protected ground
        # erases the deep cut at the opposite face of the SAME disc.
        faces = [(-10., -30., 54., 68.), (-10., 30., 66., 65.)]
        seeds = net.keepout_standoff_seeds(faces, [(0., 0., 10.)])
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0][:3], (0., 0., 10.))
        self.assertEqual(abs(seeds[0][3] - seeds[0][4]), 14.)
        self.assertEqual(net.keepout_standoff_seeds(
            list(reversed(faces)), [(0., 0., 10.)]), seeds)

    def test_observed_face_pairs_leave_the_measured_26m_bypass_available(self):
        corr = _corridor()
        faces = [(-10., -20., 54., 60.), (-10., 20., 66., 72.)]
        seeds = net.keepout_standoff_seeds(faces, [(0., 0., 9.)])
        self.assertEqual(abs(seeds[0][3] - seeds[0][4]), 6.)
        self.assertIn(seeds[0][3:], [(54., 60.), (66., 72.)])
        self.assertEqual(net.keepout_standoff_seeds(
            list(reversed(faces)), [(0., 0., 9.)]), seeds)
        overlay = net.keepout_standoff_forbid(
            corr, seeds, half_m=4., grade=.7812856265, reach_m=21.)
        self.assertFalse(overlay[corr.cell_of(0., 26.)])
        # The only measured bypass lies 26 m from the protected disc. Combining
        # unrelated heights into (54,72) wrongly forbids this entire crossing.
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid = ~((zz == 26.) & (abs(xx) <= 72.))
        original = corr.search((-72., 26.), (72., 26.))
        guided = copy.copy(corr)
        guided.forbid = corr.forbid | overlay
        self.assertEqual(guided.search(original[0], original[-1]), original)


    def test_water_alignment_reuses_self_adjacency_remedy_on_numeric_hairpin(self):
        self._check_water_hairpin(near_terminal=False)

    def test_native_profile_refusal_does_not_hide_hairpin_bypass(self):
        self._check_water_hairpin(near_terminal=False, refusal_kind='native_profile_refusal')

    def test_end_near_hairpin_cannot_be_detached_by_adjacency_retry(self):
        self._check_water_hairpin(near_terminal=True)

    def test_adjacency_cost_search_reaches_an_expensive_legal_bypass(self):
        corr, build, a, b = self._numeric_hairpin(outer_cost=10000.)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid |= (xx == -72.) & (abs(zz) < 30.)
        physical = corr.forbid.copy()
        initial, joint = build()
        self.assertIsNotNone(net.self_adjacency_rejection(initial))
        result, _ = net.adjacency_reroute(
            corr, lambda guidance: build(extra_guidance=guidance),
            initial=(initial, joint))
        self.assertIsNone(net.self_adjacency_rejection(result))
        self.assertEqual((tuple(result['nodes'][0]),
                          tuple(result['nodes'][-1])), (a, b))
        for point in result['nodes']:
            self.assertFalse(physical[corr.cell_of(*point)])
        self.assertLessEqual(max(abs(y - 60.) for y in result['profile_y']), 8.)
        np.testing.assert_array_equal(corr.forbid, physical)
        self.assertIsNone(corr.guidance)

    def test_bank_grade_retry_prices_the_rise_inside_the_terminal_buffer(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        corr.forbid = ~(((z == 0.) & (abs(x) <= 66.)) |
                        ((z == 24.) & (-52. <= x) & (x <= -12.)) |
                        (((x == -52.) | (x == -12.)) & (0. <= z) & (z <= 24.)))
        original = corr.forbid.copy()
        corr.Hmax[np.hypot(x + 36., z) <= 4.] = 72.
        a, b = (-66., 0.), (66., 0.)
        grade, reach, lattice = net.writer_batter()

        def build(costs):
            local = copy.copy(corr)
            local.guidance = costs
            points = np.asarray(local.search(a, b))
            s = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
            t = np.array([corr.Hmax[corr.cell_of(*p)] for p in points])
            lo, hi = t - 7., t + 7.
            held = s <= 6.
            lo[held] = hi[held] = 60.
            free = np.zeros(len(s), dtype=bool)
            fit = net.routemod.fit_ladder(t, s, lo, hi, free, [.11, .18, .25],
                pts=points, width_m=6., grade=grade, batter_m=reach,
                lattice_m=lattice, held=held)
            road = dict(cls='trunk', width_m=6., nodes=points.tolist(),
                        length_m=float(s[-1]), crossings=[], is_bridge=free.tolist(),
                        profile_y=fit['y'].tolist(), search_contacts=dict(a=a, b=b),
                        self_adjacency=fit['joined'],
                        terminal_owners={'a': dict(bank_xz=a, datum_y=60.)})
            return road, dict(s=s, lo=lo, hi=hi, held=held, free=free)

        measure = net.road_requirements.measure_ground_grade
        initial = build(None)
        self.assertGreater(measure(initial[0]), .11)
        result, _ = net._route_with_grade(corr, build, net.self_adjacency_rejection)
        self.assertLessEqual(measure(result), .11 + 1e-9)
        rejected, _ = net._route_with_grade(corr, build, lambda _: 'protected ground')
        self.assertEqual(measure(rejected), measure(initial[0]))
        self.assertEqual(result['search_contacts'], initial[0]['search_contacts'])
        self.assertEqual(result['profile_y'][:4], [60.] * 4)
        np.testing.assert_array_equal(corr.forbid, original)

    def test_overgrade_alignment_can_find_a_longer_route_with_same_contacts(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        corr.forbid = ~(((z == 0.) & (abs(x) <= 94.)) |
                        ((z == 38.) & (abs(x) <= 52.)) |
                        ((abs(x) == 52.) & (0. <= z) & (z <= 38.)))
        original_mask = corr.forbid.copy()
        a, b = (-94., 0.), (94., 0.)

        def build(costs):
            local = copy.copy(corr)
            local.guidance = costs
            points = local.search(a, b)
            run = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
            road = dict(cls='trunk', width_m=6., nodes=list(points),
                        length_m=float(run[-1]),
                        crossings=[], is_bridge=[False]*len(points),
                        profile_y=(52. + 24.*run/run[-1]).tolist(),
                        search_contacts=dict(a=points[0], b=points[-1]))
            return road, {}

        initial = build(None)
        measure = net.road_requirements.measure_ground_grade
        self.assertGreater(measure(initial[0]), .11)
        result, _ = net._retry_authored_grade(corr, initial, build, lambda _: None)
        self.assertLessEqual(measure(result), .11)
        self.assertEqual(result['search_contacts'], initial[0]['search_contacts'])
        self.assertEqual(result['profile_y'][::len(result['nodes'])-1], [52., 76.])
        self.assertTrue(all(not original_mask[corr.cell_of(*point)] for point in result['nodes']))
        np.testing.assert_array_equal(corr.forbid, original_mask)
        # The longer route is not a remedy if another hard gate refuses it.
        held, _ = net._retry_authored_grade(corr, initial, build, lambda _: 'protected ground')
        self.assertGreater(measure(held), .11)

    def test_protected_shelf_retry_keeps_the_longer_grade_safe_alignment(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        # The direct line cannot climb to the crest at trunk grade. The nearer
        # shelf can, but its batter runs into a protected disc. The farther
        # shelf needs both the grade price and the writer's stand-off.
        corr.forbid = ~(((z == 0.) & (abs(x) <= 94.)) |
                        (np.isin(z, [38., -48.]) & (abs(x) <= 52.)) |
                        ((abs(x) == 52.) & (-48. <= z) & (z <= 38.)))
        physical = corr.forbid.copy()
        a, b = (-94., 0.), (94., 0.)

        def build(*, extra_guidance=None, extra_forbid=None):
            local = copy.copy(corr)
            local.guidance = extra_guidance
            if extra_forbid is not None:
                local.forbid = corr.forbid | extra_forbid
            points = list(local.search(a, b))
            s = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
            road = dict(id='shelf', cls='trunk', width_m=6., nodes=points,
                        length_m=float(s[-1]), search_contacts=dict(a=a, b=b),
                        crossings=[], is_bridge=[False]*len(points),
                        profile_y=(66. - 24.*np.abs(s/s[-1] - .5)).tolist(),
                        **{'from': 'a', 'to': 'b'})
            return road, {}

        measure = net.road_requirements.measure_ground_grade
        direct = build()
        self.assertGreater(measure(direct[0]), .11)
        initial = net._retry_authored_grade(
            corr, direct, lambda guide: build(extra_guidance=guide), lambda _: None)
        self.assertLessEqual(measure(initial[0]), .11)
        saved = net._PLAN_PATCHES, net._PLAN_PAD_KEEPOUTS, net._PLAN_KEEPOUTS
        try:
            net._PLAN_PATCHES = net._PLAN_PAD_KEEPOUTS = None
            net._PLAN_KEEPOUTS = lambda _zones: [(0., 49., 6.)]
            result, _ = net.water_route(
                corr.fld, corr, *initial, build=build, refusal=lambda _: None)
            self.assertGreater(result['writer_water']['as_routed']['steps'], 0)
            self.assertEqual(result['writer_water']['verdict'], 'CLEAR')
            self.assertLessEqual(measure(result), .11)
            self.assertIn((0., -48.), result['nodes'])
            self.assertEqual(result['search_contacts'], initial[0]['search_contacts'])
            np.testing.assert_array_equal(corr.forbid, physical)
            self.assertIsNone(corr.guidance)
        finally:
            net._PLAN_PATCHES, net._PLAN_PAD_KEEPOUTS, net._PLAN_KEEPOUTS = saved

    def test_water_recovery_can_move_past_a_grade_pinch_and_incompatible_deck(self):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj*corr.cell_m, corr.z0 + ii*corr.cell_m
        corr.forbid = ~(((z == 0.) & (abs(x) <= 94.)) |
                        ((z == 38.) & (abs(x) <= 52.)) |
                        ((abs(x) == 52.) & (0. <= z) & (z <= 38.)))
        original_mask = corr.forbid.copy()
        a, b = (-94., 0.), (94., 0.)
        contacts = dict(a=a, b=b)

        def build(*, extra_guidance=None):
            local = copy.copy(corr)
            local.guidance = extra_guidance
            points = list(local.search(a, b))
            s = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
            crossing, residual = [], []
            if all(p[1] == 0. for p in points):
                crossing = [dict(crossing_id='low-channel',
                                 search_path_before_chord=[(-8., 0.), (0., 0.), (8., 0.)],
                                 single_H_both_banks=False, legal_deck_y_interval=[50., 40.])]
                residual = [dict(stations=[points.index((-4., 0.)), points.index((4., 0.))])]
            road = dict(id='road', cls='trunk', width_m=6., nodes=points,
                        length_m=float(s[-1]), search_contacts=contacts,
                        terminal_owners={}, crossings=crossing, is_bridge=[False]*len(points),
                        residual_infeasible=residual, profile_y=(52. + 24.*s/s[-1]).tolist(),
                        bank_level=[dict(c, legal_interval=c['legal_deck_y_interval']) for c in crossing])
            return road, {}

        def refusal(road):
            return 'incompatible deck' if net.detected_deck_rejection(road) else None

        def clear(_road, _field):
            return dict(verdict='CLEAR', steps=0, drained=0, worst_m=0., worst_at=None)

        initial, joint = build()
        recovered, _ = net.water_route(None, corr, initial, joint, build=build,
                                       refusal=refusal, _read_water=clear)
        self.assertIsNone(refusal(recovered))
        self.assertIsNone(net.road_requirements.ground_grade_refusal(
            net.road_requirements.measure_ground_grade(recovered), 'trunk'))
        self.assertEqual(recovered['search_contacts'], contacts)
        np.testing.assert_array_equal(corr.forbid, original_mask)

        def final_refuses_alternate(road, fld):
            reading = clear(road, fld)
            if not refusal(road):
                reading['_judged'] = dict(verdict='REFUSED', steps=1)
            return reading

        refused, _ = net.water_route(None, corr, initial, joint, build=build,
                                     refusal=refusal, _read_water=final_refuses_alternate)
        self.assertIsNotNone(refusal(refused))

    def test_shared_final_spur_prices_the_other_hairpin_foot(self):
        self._check_shared_spur((-48., 2.))

    def test_shared_interior_spur_prices_the_other_hairpin_foot(self):
        self._check_shared_spur((-54., 2.))

    def _check_shared_spur(self, endpoint):
        corr, build, a, b = self._numeric_hairpin(endpoint=endpoint)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        x, z = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        # Both routes share at least 22 m. Pricing the shared spur alone can
        # never make the longer-cost western route beat the eastern loop.
        west = (x == -84.) & (z >= -48.) & (z <= 72.)
        west |= (z == -48.) & (x >= -84.) & (x <= -72.)
        west |= (z == 72.) & (x >= -84.) & (x <= -48.)
        west |= (x == -48.) & (z >= 24.) & (z <= 72.)
        allowed = west | ((z == -48.) & (x >= -72.) & (x <= -48.))
        allowed |= (x == -48.) & (z >= -48.) & (z <= -6.)
        allowed |= (z == -6.) & (abs(x) <= 48.)
        allowed |= (x == 48.) & (z >= -6.) & (z <= 24.)
        allowed |= (z == 24.) & (x >= -48.) & (x <= 48.)
        allowed |= (x == -48.) & (z >= 2.) & (z <= 24.)
        allowed |= (z == 2.) & (x >= b[0]) & (x <= -48.)
        corr.forbid = ~allowed
        corr.soft = np.where(west & (abs(z) < 18.), 10., 0.)
        initial = build()
        witness = initial[0]['self_adjacency']['worst_before']
        later = witness['xz'][np.argmax(witness['foot_arc_m'])]
        self.assertEqual(later == list(b), b == (-48., 2.))

        def search(guidance):
            if guidance[corr.cell_of(*later)] > 1.:
                self.assertGreater(guidance[corr.cell_of(-48., -6.)], 0.,
                                   'only the common spur was repriced')
            return build(extra_guidance=guidance)

        result, _ = net.adjacency_reroute(corr, search, initial=initial)
        self.assertIsNone(net.self_adjacency_rejection(result))
        self.assertEqual((tuple(result['nodes'][0]), tuple(result['nodes'][-1])), (a, b))
        self.assertTrue(all(p[0] <= -48. for p in result['nodes']))

    def test_interrupted_owned_retry_resumes_without_repricing_completed_paths(self):
        from shore_progress import ShoreProgress

        class ReviewDue(BaseException):
            pass

        corr, build, a, b = self._numeric_hairpin(outer_cost=10000.)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid |= (xx == -72.) & (abs(zz) < 30.)
        physical = corr.forbid.copy()
        full, first, resumed, changed, adjacent = [], [], [], [], []

        def run(trace, interrupt_at=None):
            def search(guidance):
                trace.append(sha256(guidance.tobytes()).hexdigest())
                if len(trace) == interrupt_at:
                    raise ReviewDue
                return build(extra_guidance=guidance)
            return net.adjacency_reroute(corr, search, initial=build())[0]

        expected = run(full)
        self.assertGreater(len(full), 4)
        roots = (((0., 1.), True),)
        basis = {"requirement_ids": ["dock"], "immutable_writer_patches_sha256": "a" * 64}

        def observe(progress, trace, *, bearing=15, interrupt_at=None, water=False):
            def preview(**_):
                if water:
                    # The original alignment finishes before the water trim
                    # starts its own adjacency search for the same contact.
                    run([])
                return net.plain(run(trace, interrupt_at))
            search = progress.search_roots(["owned-approach"], roots, {})
            next(search)
            try:
                return progress.preview_contact(preview, graph=None, surf=None, bearing=bearing)
            finally:
                search.close()

        with TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "shore.json"
            progress = ShoreProgress(receipt, basis)
            with self.assertRaises(ReviewDue):
                observe(progress, first, interrupt_at=4)
            other = ShoreProgress(receipt, basis)
            with self.assertRaises(ReviewDue):
                observe(other, adjacent, bearing=20, interrupt_at=1)
            self.assertEqual(adjacent, full[:1])
            again = ShoreProgress(receipt, basis)
            actual = observe(again, resumed)
            self.assertEqual(again.load_completed(), {})
            self.assertEqual(first, full[:4])
            self.assertEqual(resumed, full[3:])
            self.assertEqual(actual, net.plain(expected))
            nested = []
            with self.assertRaises(ReviewDue):
                observe(again, [], bearing=25, water=True, interrupt_at=4)
            actual = observe(ShoreProgress(receipt, basis), nested, bearing=25, water=True)
            self.assertEqual(nested, full[3:])
            self.assertEqual(actual, net.plain(expected))
            other = ShoreProgress(receipt, {**basis, "immutable_writer_patches_sha256": "b" * 64})
            with self.assertRaises(ReviewDue):
                observe(other, changed, interrupt_at=1)
            self.assertEqual(changed, full[:1])
        self.assertEqual((tuple(actual['nodes'][0]), tuple(actual['nodes'][-1])), (a, b))
        self.assertIsNone(net.self_adjacency_rejection(actual))
        np.testing.assert_array_equal(corr.forbid, physical)

    def test_lattice_edge_order_does_not_reverse_the_later_branch_cost(self):
        corr, build, a, b = self._numeric_hairpin(outer_cost=100.)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid |= (xx == -72.) & (abs(zz) < 30.)
        physical = corr.forbid.copy()
        initial, joint = build()
        witness = initial['self_adjacency']['worst_before']
        # Spatial lattice-edge order is independent of road arc order.
        # Reverse the complete measured pair, without changing its geometry.
        if witness['foot_arc_m'][0] < witness['foot_arc_m'][1]:
            for key in ('cells', 'stations', 'xz', 'foot_arc_m',
                        'design_y', 'run_past_bench_m'):
                witness[key] = list(reversed(witness[key]))
        self.assertGreater(witness['foot_arc_m'][0], witness['foot_arc_m'][1])
        later = witness['xz'][0]
        result, _ = net.adjacency_reroute(
            corr, lambda guidance: build(extra_guidance=guidance),
            initial=(initial, joint))
        self.assertIsNone(net.self_adjacency_rejection(result))
        self.assertEqual(result['adjacency_reroute']['hints'][0]['xz'], later)
        self.assertEqual((tuple(result['nodes'][0]), tuple(result['nodes'][-1])), (a, b))
        np.testing.assert_array_equal(corr.forbid, physical)

    def test_self_overlap_prices_only_the_movable_side_of_a_bank_connector(self):
        corr, build, a, b = self._numeric_hairpin(outer_cost=100.)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid |= (xx == -72.) & (abs(zz) < 30.)
        physical = corr.forbid.copy()
        initial, _ = build()
        pair = initial['self_adjacency']['worst_before']
        earlier, later = sorted(range(2), key=pair['foot_arc_m'].__getitem__)

        for owned in ([pair['stations'][later]], pair['stations']):
            with self.subTest(owned=owned):
                calls = []

                def reroute(costs):
                    calls.append(costs[corr.cell_of(*pair['xz'][earlier])])
                    if len(owned) == 2:
                        self.fail('a cost cannot move either surveyed connector foot')
                    return build(extra_guidance=costs)

                result, _ = net.adjacency_reroute(
                    corr, reroute, initial=(copy.deepcopy(initial),
                                             {'owned_approach_stations': owned}))
                if len(owned) == 2:
                    self.assertIsNotNone(net.self_adjacency_rejection(result))
                else:
                    self.assertGreater(calls[0], 0.)
                    self.assertIsNone(net.self_adjacency_rejection(result))
                    self.assertEqual((tuple(result['nodes'][0]), tuple(result['nodes'][-1])),
                                     (a, b))
                np.testing.assert_array_equal(corr.forbid, physical)

    def test_north_water_rebuild_retains_the_guided_legal_path(self):
        from roads import north_itinerary
        corr, build, a, b = self._numeric_hairpin()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        corr.forbid |= (xx == -72.) & (abs(zz) < 30.)
        physical = corr.forbid.copy()
        initial, _ = build()
        self.assertIsNotNone(net.self_adjacency_rejection(initial))
        routed, _, rebuild = north_itinerary._north_route_builders(net, corr, build)
        self.assertIsNone(net.self_adjacency_rejection(routed))
        replay, _ = rebuild()
        np.testing.assert_array_equal(replay['nodes'], routed['nodes'])
        np.testing.assert_array_equal(replay['profile_y'], routed['profile_y'])
        self.assertIsNone(net.self_adjacency_rejection(replay))
        self.assertEqual((tuple(replay['nodes'][0]), tuple(replay['nodes'][-1])),
                         (a, b))
        np.testing.assert_array_equal(corr.forbid, physical)
        self.assertIsNone(corr.guidance)

    def _numeric_hairpin(self, *, near_terminal=False, outer_cost=0., endpoint=None):
        corr = _corridor()
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        # Direct alignment, a shorter hairpin bypass, and a longer open bypass.
        allowed = ((xx == -72.) & (abs(zz) <= 72.))
        allowed |= ((abs(zz) == 48.) & (xx >= -72.) & (xx <= -48.))
        allowed |= ((xx == -48.) & (abs(zz) >= 6.) & (abs(zz) <= 48.))
        allowed |= ((abs(zz) == 6.) & (abs(xx) <= 48.))
        allowed |= ((xx == 48.) & (abs(zz) <= 6.))
        allowed |= ((abs(zz) == 72.) & (abs(xx) <= 72.))
        allowed |= ((xx == 72.) & (abs(zz) <= 72.))
        if near_terminal:
            # A short diagonal approach reaches the terminal beside the later
            # hairpin foot. Its protected face forces the initial water retry
            # onto the hairpin without blocking that terminal.
            diagonal_x = -72. + (zz + 48.) * 24. / 56.
            allowed |= ((zz >= -48.) & (zz <= 8.)
                        & (abs(xx - diagonal_x) <= 2.))
        corr.forbid = ~allowed
        corr.soft = np.where((abs(zz) == 72.) | (xx == 72.), outer_cost, 0.)
        a = (-72., -48.)
        b = endpoint or ((-48., 8.) if near_terminal else (-72., 48.))
        grade, reach, lattice = net.writer_batter()

        def build(*, extra_forbid=None, extra_guidance=None,
                  trim=None, ceiling=None, fixed_pts=None, trim_applied=False):
            if trim or ceiling or fixed_pts is not None or trim_applied:
                raise ValueError('fixture supports untrimmed alignment searches only')
            local = copy.copy(corr)
            if extra_forbid is not None:
                local.forbid = corr.forbid | extra_forbid
            local.guidance = extra_guidance
            raw = local.search(a, b)
            pts, s = net.routemod.resample(raw, 2.)
            s = np.asarray(s, dtype=float)
            # Rigid engineering datums within the unmodified +/-8 m clamp.
            # They leave the long bypass feasible but PROVE the nearby hairpin
            # branches cannot join at any allowed grade, rather than faking a
            # self-adjacency verdict in the builder.
            target = 54. + 12. * s / s[-1]
            free = np.zeros(len(pts), dtype=bool)
            fitted = net.routemod.fit_ladder(
                np.full(len(pts), 60.), s, target, target, free, [.25],
                pts=pts, width_m=6., grade=grade,
                batter_m=reach, lattice_m=lattice)
            rec = dict(id='protected-hairpin', **{'from': 'a', 'to': 'b'},
                       width_m=6., length_m=float(s[-1]),
                       nodes=[list(p) for p in pts],
                       profile_y=list(fitted['y']), is_bridge=list(free),
                       crossings=[], self_adjacency=fitted['joined'])
            return rec, {}
        return corr, build, a, b

    def _check_water_hairpin(self, *, near_terminal, refusal_kind='self_adjacency'):
        corr, build, a, b = self._numeric_hairpin(near_terminal=near_terminal)
        physical_forbid = corr.forbid.copy()
        grade, reach, _lattice = net.writer_batter()

        original, joint = build()
        original['profile_y'] = [54.] * len(original['nodes'])
        saved = (net._PLAN_PATCHES, net._PLAN_KEEPOUTS,
                 net._PLAN_PAD_KEEPOUTS)
        try:
            net._PLAN_PATCHES = net._PLAN_PAD_KEEPOUTS = None
            disc = (-71., -20., 6.) if near_terminal else (-83., 0., 6.)
            net._PLAN_KEEPOUTS = lambda _zones: [disc]
            before = net.writer_water(original, corr.fld)
            self.assertGreater(before['keepout_steps'], 0)
            overlay = net.keepout_standoff_forbid(
                corr, before['_keepout'], half_m=4.,
                grade=grade, reach_m=reach)
            hairpin, _ = build(extra_forbid=overlay)
            self.assertEqual(hairpin['self_adjacency']['verdict'], 'REFUSED')
            self.assertGreater(
                hairpin['self_adjacency']['worst_before']['unabsorbable_m'], 0.)
            if near_terminal:
                moved, _ = net.adjacency_reroute(
                    corr, lambda guidance: build(
                        extra_forbid=overlay, extra_guidance=guidance),
                    initial=(hairpin, {}))
                self.assertIsNone(net.self_adjacency_rejection(moved))
                self.assertEqual(tuple(moved['nodes'][-1]), b)
            out, _ = net.water_route(
                corr.fld, corr, original, joint, build=build,
                refusal=lambda rec: (refusal_kind if
                    net.self_adjacency_rejection(rec) is not None else None))
            self.assertEqual(out['writer_water']['verdict'], 'CLEAR')
            self.assertIsNone(net.self_adjacency_rejection(out))
            self.assertEqual((tuple(out['nodes'][0]), tuple(out['nodes'][-1])),
                             (a, b))
            for point in out['nodes']:
                self.assertFalse(overlay[corr.cell_of(*point)])
            self.assertLessEqual(max(abs(y - 60.) for y in out['profile_y']), 8.)
        finally:
            (net._PLAN_PATCHES, net._PLAN_KEEPOUTS,
             net._PLAN_PAD_KEEPOUTS) = saved
        np.testing.assert_array_equal(corr.forbid, physical_forbid)
        self.assertIsNone(corr.guidance)



if __name__ == '__main__':
    unittest.main()
