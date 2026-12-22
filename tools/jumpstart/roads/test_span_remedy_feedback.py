"""Isolated span-feedback geometry and real-search witnesses, not world acceptance."""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import unittest

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import network as net


def _corridor(*, basin=False):
    # A 4 m measurement grid keeps every fixture coordinate on a cell centre,
    # including negative world coordinates, without resampling a physical mask.
    n, step = 97, 4.0
    axis = np.arange(n, dtype=float) * step - 192.0
    xx, zz = np.meshgrid(axis, axis)
    heights = np.full((n, n), 80.0)
    if basin:
        # Entirely dry, 30 m deep, and no steeper than the search's .25 ceiling.
        # A flat bypass is available above z=128; no water-price change can
        # distinguish either alignment because neither contains a wet cell.
        heights -= np.maximum(0.0, 30.0 - np.maximum(abs(xx), abs(zz)) * 7.5 / 32.0)
    field = net.fieldmod.Field(
        'span-feedback', 0.0, 0.0, 194.0, step, n,
        heights.astype(np.float32), np.ones((n, n), dtype=np.uint8))
    corr = net.routemod.Corridor(
        field, cell_m=step, grade_max=.25,
        grade_weight=0.0, roughness_weight=0.0,
        bridge_entry_cost_m=0.0, bridge_per_m_cost=1.0,
        biome_penalty={})
    corr.poi_weight = 0.0
    corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
    corr.unread = np.zeros_like(corr.forbid)
    corr.soft = np.full((corr.m, corr.m), .125)
    return corr


def _physical_snapshot(corr):
    names = ('H', 'Hmin', 'Hmax', 'S', 'Bi', 'water', 'fillable', 'wet',
             'water_forbidden', 'dist_to_land_m', 'rough',
             'forbid', 'unread', 'soft')
    return {name: getattr(corr, name).copy() for name in names}


class SpanRemedyFeedbackTests(unittest.TestCase):
    def test_grade_conflict_finds_either_travel_direction_across_free_stations(self):
        bounds = dict(s=[0., 10., 100.], lo=[50., None, 30.], hi=[55., None, 36.])
        self.assertEqual(net._grade_conflict(bounds, .11), (0, 2))
        self.assertIsNone(net._grade_conflict(bounds, .14))
        bounds.update(lo=[30., None, 50.], hi=[36., None, 55.])
        self.assertEqual(net._grade_conflict(bounds, .11), (2, 0))

    def test_joint_fringe_limits_only_the_raised_road_side(self):
        road = dict(nodes=[[0., 0.], [2., 0.], [4., 0.]], is_bridge=[False]*3)
        row = dict(rim_xz=[3, 2], taken_xz=[1, 2], taken_height_after_m=41.,
                   rim_height_m=40., limit_m=.78)
        water = dict(pad_steps=1, _drops={1: .5}, _rim_rows=[row],
                     _causes={(3, 2): ["pad_future_fringe"]})
        drops = net._joint_drops(road, water)
        self.assertAlmostEqual(drops[0], .22 + net.WATER_CEILING_MARGIN_M)
        self.assertEqual(drops[1], .5)
        self.assertNotIn(2, drops)
        row["taken_height_after_m"] = 39.
        self.assertEqual(net._joint_drops(road, water), {1: .5})

    def test_departure_keeps_destination_and_checks_both_sides_of_split(self):
        grid = _corridor()
        trunk = [(-8., 0.), (-4., 0.), (0., 0.), (4., 0.)]
        branch = [(-4., 4.), (0., 0.), (4., 4.), (8., 4.)]
        self.assertEqual(net._join_bank_trace(grid, branch, trunk, departure=True),
                         trunk[:2] + branch[1:])
        for point in (trunk[1], branch[2]):
            grid.forbid[grid.cell_of(*point)] = True
            with self.assertRaisesRegex(ValueError, "routing domain"):
                net._join_bank_trace(grid, branch, trunk, departure=True)
            grid.forbid[grid.cell_of(*point)] = False

    def test_reverse_junction_respects_contact_and_departure_mask(self):
        grid = _corridor()
        road = {"from": "hill", "search_trace": dict(
            grid=[4], nodes=[(0., 0.), (0., 4.), (4., 4.), (8., 4.)])}
        incoming = {"to": "hill", "search_trace": dict(
            grid=[4], nodes=[(4., 4.), (4., 0.), (0., 0.)])}
        self.assertEqual(net._reverse_junction_trace(grid, road, incoming),
                         [(0., 0.), (4., 0.), (4., 4.), (8., 4.)])
        grid.forbid[grid.cell_of(4., 0.)] = True
        self.assertIsNone(net._reverse_junction_trace(grid, road, incoming))
        grid.forbid[grid.cell_of(4., 0.)] = False
        incoming["search_trace"]["nodes"][-1] = (0., -4.)
        self.assertIsNone(net._reverse_junction_trace(grid, road, incoming))

    def test_join_rechecks_shared_suffix_in_current_mask(self):
        grid = _corridor()
        branch = [(-4., 0.), (0., 0.), (4., 4.), (8., 0.)]
        trunk = [(0., -4.), (0., 0.), (4., 0.), (8., 0.)]
        self.assertEqual(net._join_bank_trace(grid, branch, trunk),
                         branch[:1] + trunk[1:])
        grid.forbid[grid.cell_of(4., 0.)] = True
        with self.assertRaisesRegex(ValueError, "routing domain"):
            net._join_bank_trace(grid, branch, trunk)
        with self.assertRaisesRegex(ValueError, "junction contacts"):
            net._join_bank_trace(grid, branch, trunk[:-1])

    def test_owned_contour_avoids_unreachable_basin_in_either_direction(self):
        corr = _corridor(basin=True)
        start, end = (-160., 0.), (160., 0.)
        direct = corr.search(start, end)
        self.assertLess(min(corr.H[corr.cell_of(*p)] for p in direct), 80.-160.*.11-7.)
        for side, a, b in (("a", start, end), ("b", end, start)):
            path = net._bank_contour(corr, a, b, owners={side: {"datum_y": 80.}},
                                     width=6., grade=.10)
            self.assertEqual((path[0], path[-1]), (a, b))
            lo = hi = 80.
            if side == "b":
                path.reverse()
            for p, q in zip(path, path[1:]):
                cell = corr.cell_of(*q)
                rise = .11 * np.linalg.norm(np.subtract(q, p))
                lo = max(lo-rise, corr.Hmax[cell]-7.)
                hi = min(hi+rise, corr.Hmin[cell]+7.)
                self.assertLessEqual(lo, hi)
        corr.forbid[:, corr.m//2] = True
        with self.assertRaises(ValueError):
            net._bank_contour(corr, start, end, owners={"a": {"datum_y": 80.}},
                              width=6., grade=.10)

    def test_water_mask_rebuild_keeps_bank_grade_but_not_old_route(self):
        corr = _corridor(basin=True)
        a, b = (-160., 0.), (160., 0.)
        road = dict(bank_contour=True, cls="trunk", width_m=6.,
                    terminal_owners={"a": {"datum_y": 80.}},
                    search_contacts={"a": a, "b": (156., 0.)})

        def build(*, extra_forbid, _terminal_search=None):
            local = copy.copy(corr)
            local.forbid = corr.forbid | extra_forbid
            return (_terminal_search(local, a, b) if _terminal_search
                    else local.search(a, b))

        rebuild = net._contour_rebuild(road, build)
        for side in (-1, 1):
            mask = np.zeros_like(corr.forbid)
            mask[(np.arange(corr.m) - corr.m//2)*side > 0, :] = True
            path = rebuild(extra_forbid=mask)
            self.assertTrue(all(not mask[corr.cell_of(*p)] for p in path))
            self.assertGreater(max(-side*z for x, z in path), 40.)
            self.assertEqual((path[0], path[-1]), (a, b))

        # With the original attachment closed the ordinary search must still
        # have its other contacts, never route through the forbidden cell.
        mask = np.zeros_like(corr.forbid)
        mask[corr.cell_of(*a)] = True
        alternate = rebuild(extra_forbid=mask)
        self.assertNotEqual(alternate[0], a)
        self.assertEqual(alternate[-1], b)

    def test_climb_from_either_end_stays_above_dry_basin(self):
        corr = _corridor(basin=True)
        a, b = (-160., 0.), (160., 0.)
        for end in ("a", "b"):
            path = net._bank_contour(corr, a, b, owners={end: {"datum_y": 80.}},
                                     width=4., grade=.105, climb_grade=.12)
            self.assertEqual((path[0], path[-1]), (a, b))
            self.assertGreater(min(corr.H[corr.cell_of(*p)] for p in path), 55.)

    def test_tracked_retry_uses_local_search_only_for_this_attempt(self):
        corr = _corridor(basin=True)
        a, b = (-160., 0.), (160., 0.)

        def build(*, _terminal_search=None, **kw):
            path = (_terminal_search(corr, a, b) if _terminal_search
                    else corr.search(a, b))
            return {"nodes": path}, {}

        def bypass(grid, start, goal):
            return net._bank_contour(grid, start, goal, owners={"a": {"datum_y": 80.}},
                                     width=6., grade=.10)

        tracked = net.tracked_build(build, None)
        road, _ = tracked(_terminal_search=bypass)
        self.assertGreater(max(abs(z) for x, z in road["nodes"]), 40.)
        ordinary, _ = net.tracked_build(build, tracked.used[id(road)])()
        self.assertEqual(ordinary["nodes"], corr.search(a, b))

    def test_local_contour_keeps_ends_and_moves_away_from_each_refused_rim(self):
        corr = _corridor()
        trace = [(float(x), 0.) for x in range(-160, 161, 4)]
        road = dict(cls="trunk", width_m=6., nodes=trace, profile_y=[80.]*len(trace),
                    search_trace={"nodes": trace})
        for side in (-1, 1):
            fixed, wet = (-80, side*10), (80, side*8)
            water = {"_feet": {fixed: 20, wet: 60},
                     "_causes": {fixed: ["poi"], wet: ["water_fill"]},
                     "_rim_rows": [{"rim_xz": wet, "step_after_m": 1.5}]}
            path = net._local_contour(corr, road, water)
            self.assertEqual((path[0], path[-1]), (trace[0], trace[-1]))
            self.assertLess(path[20][1]*side, 0.)
            self.assertNotIn(trace[60], path)
            self.assertEqual(trace[20], (-80., 0.))
            self.assertLessEqual(np.max(np.abs(np.diff(path, axis=0))), corr.cell_m)
        self.assertIsNone(net._local_contour(corr, road, {"_feet": {}}))

    def assert_physical_unchanged(self, corr, before):
        for name, values in before.items():
            with self.subTest(physical_array=name):
                np.testing.assert_array_equal(getattr(corr, name), values)

    def test_unavoidable_span_returns_a_refusal_instead_of_runaway_prices(self):
        corr = _corridor()
        road = dict(id="trunk", width_m=6., length_m=320., cls="trunk",
                    nodes=[[-160., 0.], [160., 0.]], crossings=[],
                    is_bridge=[False, False], profile_y=[50., 50.],
                    **{"from": "a", "to": "b"})
        water = dict(steps=1, drained=0, verdict="REFUSED", worst_m=3.,
                     worst_at=[0, 0], _seeds=[(0, 0, 50.)], _drops={}, _feet={})

        def build(**kw):
            guide = kw.get("extra_guidance")
            if guide is not None:
                self.assertLess(guide.max(), 1e6, "runaway span price")
            return dict(road, crossings=[dict(span_m=150., stations=[0, 1])]), {}

        result, _ = net.water_route(
            None, corr, road, {}, build=build, refusal=lambda _: "span",
            _read_water=lambda *_: water)
        report = result["writer_water"]
        self.assertEqual(report["verdict"], "REFUSED")
        self.assertIn("150.00m", report["tried"][-1]["guidance_refusal"])
        self.assertEqual(result["crossings"], [])

    def test_sparse_bent_spans_cover_their_geometry_not_chords_or_other_runs(self):
        corr = _corridor()
        rec = dict(width_m=6.0, nodes=[
            [-160.0, -80.0], [-120.0, -80.0], [0.0, -80.0],
            [0.0, 40.0], [60.0, 40.0], [80.0, 120.0],
            [112.0, 120.0], [-140.0, 160.0], [0.0, 160.0]],
            crossings=[
                dict(stations=[1, 3], span_m=169.71, reason='chasm'),
                dict(stations=[5, 6], span_m=32.0, reason='water_body'),
                dict(stations=[7, 8], span_m=140.0, reason='clamp_exceeded')])
        original = copy.deepcopy(rec)
        physical = _physical_snapshot(corr)
        hint = net.span_retry_guidance(corr, rec)
        self.assertIsInstance(hint, np.ndarray)
        self.assertEqual(hint.shape, (corr.m, corr.m))
        self.assertEqual(hint.dtype, np.dtype(bool))
        # Include BOTH station limits, intermediate stations and the segments
        # joining sparse stations, with width plus a cell-footprint allowance.
        for point in ((-120., -80.), (-60., -80.), (0., -80.),
                      (0., -20.), (0., 40.), (-60., -76.),
                      (-140., 160.), (-72., 160.), (0., 160.)):
            with self.subTest(included=point):
                self.assertTrue(hint[corr.cell_of(*point)])
        # None of the chord interior, ordinary connecting road, or unrelated
        # allowed span is a footprint of an over-ceiling crossing window.
        for point in ((-60., -20.), (-152., -80.), (48., 40.),
                      (96., 120.), (-16., 140.), (12., -64.)):
            with self.subTest(excluded=point):
                self.assertFalse(hint[corr.cell_of(*point)])
        self.assertEqual(rec, original)
        self.assert_physical_unchanged(corr, physical)
        self.assertIsNone(corr.guidance)

    def test_straightened_span_prices_the_original_dry_search_path(self):
        corr = _corridor()
        rec = dict(width_m=6.0, nodes=[[-128., 0.], [0., 0.], [128., 0.]],
                   crossings=[dict(stations=[0, 2], span_m=256.0,
                                   water_surface_y=None, reason='chasm',
                                   search_path_before_chord=[
                                       [-128., 0.], [-96., -64.],
                                       [96., -64.], [128., 0.]])])
        hint = net.span_retry_guidance(corr, rec)
        self.assertTrue(hint[corr.cell_of(0., -64.)])
        self.assertFalse(hint[corr.cell_of(0., 0.)])
        self.assertIsNone(corr.guidance)

    def test_exact_ceiling_and_shorter_spans_supply_no_retry_hint(self):
        corr = _corridor()
        rec = dict(width_m=6.0,
                   nodes=[[-96., 0.], [0., 0.], [32., 0.]],
                   crossings=[dict(stations=[0, 1],
                                   span_m=net.MAX_BRIDGE_SPAN_M),
                              dict(stations=[1, 2], span_m=32.0)])
        self.assertIsNone(net.span_retry_guidance(corr, rec))
        rec['crossings'][0]['span_m'] = net.MAX_BRIDGE_SPAN_M + .01
        hint = net.span_retry_guidance(corr, rec)
        self.assertIsNotNone(hint)
        self.assertTrue(hint[corr.cell_of(-48., 0.)])
        self.assertFalse(hint[corr.cell_of(24., 0.)])

    def test_no_measurable_overlong_geometry_supplies_no_hint(self):
        corr = _corridor()
        for rec in (
                dict(width_m=6.0, nodes=[], crossings=[]),
                dict(width_m=6.0, nodes=[[-160., 0.], [160., 0.]],
                     crossings=[]),
                dict(width_m=6.0, nodes=[[1000., 1000.], [1200., 1000.]],
                     crossings=[dict(stations=[0, 1], span_m=200.0)])):
            with self.subTest(record=rec):
                self.assertIsNone(net.span_retry_guidance(corr, rec))

    def test_road_footprint_width_controls_guidance_without_mask_changes(self):
        corr = _corridor()
        rec = dict(width_m=6.0, nodes=[[-96., -40.], [96., -40.]],
                   crossings=[dict(stations=[0, 1], span_m=192.0)])
        physical = _physical_snapshot(corr)
        narrow = net.span_retry_guidance(corr, rec)
        rec['width_m'] = 22.0
        wide = net.span_retry_guidance(corr, rec)
        # 12 m is outside the 4 m narrow half-footprint plus half a cell
        # diagonal, but inside the widened 12 m half-footprint.
        probe = corr.cell_of(0., -28.)
        self.assertFalse(narrow[probe])
        self.assertTrue(wide[probe])
        self.assertFalse(wide[corr.cell_of(0., -16.)])
        self.assert_physical_unchanged(corr, physical)

    def _dry_alignment_fixture(self, *, bypass):
        corr = _corridor(basin=True)
        ii, jj = np.mgrid[:corr.m, :corr.m]
        xx, zz = corr.x0 + jj * corr.cell_m, corr.z0 + ii * corr.cell_m
        direct = (zz == 0.) & (abs(xx) <= 160.)
        allowed = direct.copy()
        if bypass:
            allowed |= ((abs(xx) == 160.) & (zz >= 0.) & (zz <= 144.))
            allowed |= ((zz == 144.) & (abs(xx) <= 160.))
        corr.forbid = ~allowed
        original = corr.search((-160., 0.), (160., 0.))
        self.assertTrue(all(z == 0. for _x, z in original))
        self.assertFalse(corr.water.any())
        # The bank-to-bottom drop cannot fit trunk grade inside the clamp:
        # even taking the full cut/fill at BOTH ends leaves too much descent.
        bottom = corr.fld.at(0., 0.)
        self.assertGreater(corr.fld.at(*original[0]) - bottom - 2 * net.routemod.CUT_FILL_MAX,
                           128.0 * net.routemod.GRADE['trunk'])
        first = original.index((-128., 0.))
        last = original.index((128., 0.))
        rec = dict(width_m=6.0, nodes=[list(p) for p in original],
                   crossings=[dict(stations=[first, last], span_m=256.0,
                                   reason='clamp_exceeded',
                                   water_surface_y=None, gap_min_y=bottom)])
        return corr, original, rec

    def test_dry_span_feedback_routes_real_search_onto_flat_physical_bypass(self):
        corr, original, rec = self._dry_alignment_fixture(bypass=True)
        physical = _physical_snapshot(corr)
        field_heights = corr.fld.h.copy()
        hint = net.span_retry_guidance(corr, rec)
        guided = copy.copy(corr)
        guided.guidance = hint.astype(float) * 16.0
        alternate = guided.search(original[0], original[-1])
        self.assertNotEqual(alternate, original)
        self.assertEqual((alternate[0], alternate[-1]),
                         (original[0], original[-1]))
        self.assertTrue(any(z >= 140. for _x, z in alternate))
        for point in alternate:
            cell = corr.cell_of(*point)
            self.assertFalse(corr.forbid[cell])
            self.assertFalse(corr.water_forbidden[cell])
            # This entire route lies on the dry, level 80 m bank: no profile
            # raise, forbidden-cell removal, drain, or bridge is needed.
            self.assertEqual(corr.fld.at(*point), 80.0)
        self.assert_physical_unchanged(corr, physical)
        np.testing.assert_array_equal(corr.fld.h, field_heights)
        self.assertIsNone(corr.guidance)
        # Changed guidance must not replay the previously guided route.
        guided.guidance = None
        self.assertEqual(guided.search(original[0], original[-1]), original)

    def test_span_guidance_does_not_forbid_the_only_search_alignment(self):
        corr, original, rec = self._dry_alignment_fixture(bypass=False)
        physical = _physical_snapshot(corr)
        guided = copy.copy(corr)
        guided.guidance = net.span_retry_guidance(corr, rec).astype(float) * 16.0
        # This remains a physically refused span at the consumer, but search
        # must still measure it: guidance is not permission to remove cells.
        self.assertEqual(guided.search(original[0], original[-1]), original)
        self.assert_physical_unchanged(corr, physical)

    def test_north_span_retry_keeps_searching_when_dry_search_still_needs_a_bridge(self):
        from roads import north_itinerary

        corr = _corridor()
        base_price = corr.bridge_per_m_cost

        def build(*, land_only=False, **_):
            # Coarse dry search can still produce an overlong native chasm.
            # The alternative found by repricing has a shorter legal span.
            span = (121.27 if land_only else
                    122.0 if corr.bridge_per_m_cost == base_price else 72.0)
            return dict(crossings=[dict(span_m=span)], length_m=280.), {}

        chosen, _, rebuild = north_itinerary._north_route_builders(net, corr, build)
        self.assertEqual(net.span_worst(chosen), 72.0)
        rebuilt, _ = rebuild()
        self.assertEqual(net.span_worst(rebuilt), 72.0)
        self.assertEqual(corr.bridge_per_m_cost, base_price)


if __name__ == '__main__':
    unittest.main()
