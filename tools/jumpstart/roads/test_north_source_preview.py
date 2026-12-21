"""Real source-deck verdicts and numeric terrain work across one preview scope."""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from roads import north_itinerary as N


class NorthSourcePreviewTests(unittest.TestCase):
    def test_lighthouse_ground_is_real_road_earthwork(self):
        import ribbon

        road = dict(id="last", nodes=[[0., -12.], [0., 0.]], profile_y=[42., 42.],
                    is_bridge=[False, False], width_m=6., length_m=12.)
        zones = ribbon.segment_zones(road["nodes"], road["is_bridge"], 6.)
        patches = {f"z_{x}_{z}": ribbon._flat_patch(x, z, lambda a, b: 42. + .1*a)
                   for x, z in zones}
        pads = ribbon.PadKeepOut([], [])
        road["lighthouse_pad"] = dict(x=21, z=-12, rx=5, rz=5, y=44.1, apron=4)
        comps, stats = ribbon.stamp(road, patches, zones, pads)
        for x in range(16, 27):
            for z in range(-17, -6):
                self.assertAlmostEqual(42. + .1*x + ribbon.delta_at(comps, x, z), 44.1, places=4)
        self.assertIn((16, -12), stats["written"])
        with self.assertRaisesRegex(ValueError, "poi"):
            ribbon.stamp(road, patches, zones, pads, poi_keepouts=[(16, -12, 1.)])
        with self.assertRaisesRegex(ValueError, "road claim"):
            ribbon.stamp(road, patches, zones, pads,
                         road_claim_at=lambda x, z: (1., "prior") if x == 20 else None)
        with self.assertRaisesRegex(ValueError, "existing terrain"):
            ribbon.stamp(road, patches, zones, pads,
                         live_delta_at=lambda x, z: .8 if x == 20 else 0.)
        road["lighthouse_pad"]["y"] = 60.
        with self.assertRaisesRegex(ValueError, "clamp"):
            ribbon.stamp(road, patches, zones, pads)

    def test_footing_on_zone_seam_is_level_in_both_compilers(self):
        import network
        import ribbon
        road = dict(id="last", nodes=[[0., -12.], [0., 0.]], profile_y=[42., 42.],
                    is_bridge=[False, False], width_m=6., length_m=12.,
                    lighthouse_pad=dict(x=32, z=-12, rx=5, rz=5, y=44., apron=4))
        zones = [tuple(z) for z in network.write_zones([road])]
        patches = {f"z_{x}_{z}": ribbon._flat_patch(x, z, lambda a, b: 43.)
                   for x, z in zones}
        comps, _ = ribbon.stamp(road, patches, zones, ribbon.PadKeepOut([], []))
        for zone in ((0, 0), (1, 0)):
            comp = comps[zone]
            gx, gy = ribbon.tcdata.vertex_mask_index(*comp.centre, 32, -12)
            self.assertEqual(comp.level_delta[gy*ribbon.tcdata.PITCH+gx], 1.)

    def test_departure_finds_deep_water_relative_to_refined_bank(self):
        import numpy as np
        import network
        h = np.full((129, 129), 40., dtype=np.float32)
        h[80, 64] = h[79, 64] = h[40, 64] = 20.
        field = network.fieldmod.Field("bay", 0., 0., 64.5, 1., 129, h,
                                       np.ones_like(h, dtype=np.uint8))
        surface, _ = N.planned_surface({field.id: field}, [], None)
        terminal = dict(xz=[0., 0.], sea_xz=[40., 30.])
        self.assertEqual(list(N._departure_bearings(terminal, surface)),
                         [[0., 15.], [40., 30.]])

    def test_dry_detour_threads_opposing_protected_faces(self):
        import numpy as np
        import network
        import north_detour
        import route

        n = 161
        fld = network.fieldmod.Field("ridge", 80., 80., 80., 1., n,
                                     np.full((n, n), 45., dtype=np.float32),
                                     np.ones((n, n), dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=.11)
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.forbid[:105, 57:62] = True
        corr.forbid[55:, 98:103] = True
        start, end = (36., 80.), (124., 80.)

        def detour():
            return next(north_detour._detours(network, fld, corr, start, end,
                                               6., .11, 45., (60., 80.)), None)
        path = detour()
        self.assertIsNotNone(path)
        np.testing.assert_allclose([path[0], path[-1]], [start, end])
        self.assertTrue(network._bank_path_allowed(corr, path, None))
        self.assertGreater(max(z for x, z in path), 104.)
        self.assertLess(min(z for x, z in path), 55.)
        corr.forbid[:, 57:62] = True
        self.assertIsNone(next(north_detour._contour_passes(
            network, fld, corr, start, end, 6., .11, 45., (60., 80.)), None))

    def test_contour_offers_earthwork_space_beyond_the_carriageway(self):
        import numpy as np
        import network
        import north_detour
        import route
        from scipy.ndimage import distance_transform_edt

        n = 121
        fld = network.fieldmod.Field("shelf", 60., 60., 60., 1., n,
                                     np.full((n, n), 45., dtype=np.float32),
                                     np.ones((n, n), dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=.11)
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.forbid[:58, 48:72] = True
        start, end = (18., 60.), (102., 60.)

        def clearances():
            gap = distance_transform_edt(~corr.forbid)
            return [min(gap[corr.cell_of(*p)] for p in path)
                    for path in north_detour._contour_passes(
                        network, fld, corr, start, end, 6., .11, 45., (60., 42.))]

        self.assertGreaterEqual(max(clearances()), 8.)
        # A tight source must not disable wider earthwork around a later face.
        corr.forbid[:55, :20] = True
        gap = distance_transform_edt(~corr.forbid)
        passes = north_detour._contour_passes(
            network, fld, corr, start, end, 6., .11, 45., (60., 42.))
        self.assertGreaterEqual(max(min(gap[corr.cell_of(x, z)] for x, z in path
                                        if 48. <= x <= 72.) for path in passes), 8.)
        # An extra setback is a proposal, never an exclusion of a narrow pass.
        corr.forbid[69:, 48:72] = True
        self.assertTrue(clearances())

    def test_local_detour_preserves_a_tight_parallel_corridor(self):
        import numpy as np
        import network
        import north_detour
        import route

        fld = network.fieldmod.Field("slot", 60., 60., 60., 1., 121,
                                     np.full((121, 121), 45., dtype=np.float32),
                                     np.ones((121, 121), dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=.11)
        corr.forbid = np.ones((corr.m, corr.m), dtype=bool)
        corr.forbid[59:62, :] = False
        nodes = [(float(x), 60.) for x in range(20, 101, 2)]
        paths = north_detour._local_detours(network, fld, corr, nodes,
                                             6., .11, 45., (60., 70.))
        path = next(paths, None)
        self.assertIsNotNone(path)
        self.assertLessEqual(min(z for x, z in path), 59.1)
        self.assertTrue(all(58.5 < z <= 60. for x, z in path))
        np.testing.assert_allclose([path[0], path[-1]], [nodes[0], nodes[-1]])

    def test_dock_turn_leaves_across_grade_and_preserves_bench(self):
        import numpy as np
        import network
        import north_detour
        import route

        n = 161
        fld = network.fieldmod.Field("bank", 80., 80., 80., 1., n,
                                    np.full((n, n), 35., dtype=np.float32),
                                    np.ones((n, n), dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=route.GRADE_CEILING)
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        origin, target = (60.5, 80.5), (110., 80.)
        incoming = dict(nodes=[(40.5, 80.5), origin], profile_y=[38., 38.])
        def options():
            return north_detour._dock_turns(network, corr, incoming, target, (140., 80.),
                                             6., .11, 31.)
        path = next(options())
        self.assertEqual((path[0], path[-1]), (origin, target))
        self.assertEqual(path[1][0], origin[0])
        self.assertGreaterEqual(abs(path[1][1] - origin[1]), 6.)
        self.assertGreaterEqual(np.linalg.norm(np.diff(path, axis=0), axis=1).sum(), 7 / .11 + 6.)
        self.assertEqual(path[-7:], [(x, 80.) for x in range(104, 111)])
        corr.forbid[corr.cell_of(107., 80.)] = True
        self.assertEqual(list(options()), [])

    def test_dock_descent_can_turn_across_the_shore(self):
        import numpy as np
        import network
        import north_detour
        import route

        # The seaward waypoint points east, but the usable approach is
        # from the south. Both endpoints must retain their level runs.
        height = np.broadcast_to(31. + .09*(90.-np.arange(161)[:, None]), (161, 161))
        fld = network.fieldmod.Field("coast", 80., 80., 80., 1., 161,
                                     height.astype(np.float32), np.ones_like(height, dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=.11)
        corr.forbid = np.zeros_like(corr.Hmin, dtype=bool)
        corr.forbid[corr.cell_of(76., 90.)] = True
        incoming = dict(nodes=[(130., 80.), (112., 80.)], profile_y=[35., 35.])
        path = next(north_detour._dock_turns(
            network, corr, incoming, (80., 90.), (110., 90.), 6., .11, 31.), None)
        self.assertIsNotNone(path)
        self.assertEqual((path[0], path[-1]), ((112., 80.), (80., 90.)))
        self.assertGreaterEqual(np.linalg.norm(np.diff(path, axis=0), axis=1).sum(),
                                4/.11 + 2*network.BANK_LEVEL_M)
        self.assertTrue(network._bank_path_allowed(corr, path, None))

    def test_short_descent_earns_distance_between_two_fixed_roads(self):
        import network
        import north_detour
        import numpy as np
        import route

        h = np.full((161, 161), 40., dtype=np.float32)
        fld = network.fieldmod.Field("ridge", 80., 80., 80., 1., 161, h,
                                     np.ones_like(h, dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=1., grade_max=.11)
        corr.forbid = np.zeros_like(corr.Hmin, dtype=bool)
        incoming = dict(nodes=[[95., 50.], [95., 80.]], profile_y=[42., 42.])
        outgoing = dict(nodes=[[64., 77.], [35., 60.]], profile_y=[37.8, 37.8])
        corr.forbid[86:, :] = True
        path = next(north_detour._between_turns(network, corr, incoming, outgoing, 6., .11))
        self.assertEqual(path[0], incoming['nodes'][-1])
        self.assertEqual(path[-1], outgoing['nodes'][0])
        self.assertGreaterEqual(np.linalg.norm(np.diff(path, axis=0), axis=1).sum(),
                                4.2/.11 + network.BANK_LEVEL_M)
        self.assertTrue(all(not corr.forbid[corr.cell_of(*p)] for p in path))
        for p in path:
            if p[1] < 66.:
                self.assertLess(p[0], 89.)

    def test_internal_fold_cannot_earn_extra_grade_distance(self):
        road = {"id": "bend", "from": "join", "width_m": 6.,
                "nodes": [(0., 0.), (2., 0.), (4., 0.), (2.1, .2), (1., .4)]}
        with self.assertRaises(N.CandidateRefusal) as refusal:
            N._require_forward_departure(road, [])
        self.assertEqual(refusal.exception.stage, "source_retrace")
        self.assertEqual(refusal.exception.reason["station"], 2)
        # A switchback reverses direction progressively, not in one station.
        road["nodes"] = [(0, 0), (2, 0), (4, 2), (4, 6), (2, 8), (0, 8)]
        N._require_forward_departure(road, [])

    def test_departure_cannot_cross_back_over_the_incoming_bend(self):
        incoming = {"id": "in", "to": "join",
                    "nodes": [(3, -6), (1, -4), (-1, -2), (-2, -1), (0, 0)]}
        road = {"id": "out", "from": "join", "width_m": 6.,
                "nodes": [(0, 0), (0, -2), (0, -4), (-1, -6)]}
        with self.assertRaises(N.CandidateRefusal) as refusal:
            N._require_forward_departure(road, [incoming])
        self.assertEqual(refusal.exception.stage, "source_retrace")
        self.assertEqual(refusal.exception.reason["predecessor"], "in")
        road["nodes"] = [(0, 0), (0, 2), (1, 4)]
        N._require_forward_departure(road, [incoming])

    def test_return_crossing_is_independent_of_station_spacing(self):
        for approach in ([(-40, 0), (0, 0)], [(-40, 0), (-20, 0), (0, 0)]):
            incoming = {"id": "in", "to": "join", "nodes": approach}
            for middle in ([], [(-20, 0)]):
                road = {"id": "out", "from": "join", "width_m": 6.,
                        "nodes": [(0, 0), (0, 10), (-20, 10), *middle, (-20, -10)]}
                with self.subTest(approach=approach, middle=middle):
                    with self.assertRaises(N.CandidateRefusal) as refusal:
                        N._require_forward_departure(road, [incoming])
                    self.assertAlmostEqual(refusal.exception.reason["crossing_back_m"], 20.)

    def test_wide_return_cannot_cross_the_approach_beyond_the_join(self):
        incoming = {"id": "in", "to": "join", "nodes": [(x, 0) for x in range(-40, 1, 2)]}
        road = {"id": "out", "from": "join", "width_m": 6.,
                "nodes": [(0, 0), (0, 9), (-8, 15), (-21, 9), (-21, -9)]}
        with self.assertRaises(N.CandidateRefusal):
            N._require_forward_departure(road, [incoming])
        # A grade-separated deck needs its own physical clearance verdict.
        road["is_bridge"] = [False, False, False, True, True]
        N._require_forward_departure(road, [incoming])

    def test_departure_cannot_retrace_an_incoming_ground_leg(self):
        incoming = {"id": "in", "to": "join", "nodes": [(6, 0), (3, 0), (0, 0)]}
        road = {"id": "out", "from": "join", "nodes": [(0, 0), (2, 0), (8, 0)],
                "is_bridge": [False] * 3, "profile_y": [35.] * 3, "width_m": 6.}

        def check():
            N._require_source_connection(road, (0, 0), fields={}, segments=[incoming, road],
                                         crossings={}, net=None, population={})

        with self.assertRaises(N.CandidateRefusal) as refusal:
            check()
        self.assertEqual(refusal.exception.stage, "source_retrace")
        self.assertEqual(refusal.exception.reason["overlap_m"], 6.)
        for heading in ((0, 2), (-2, 0), (2, 1)):
            road["nodes"][1:] = [heading, tuple(4 * v for v in heading)]
            check()
        incoming["to"] = "other"
        road["nodes"][1:] = [(2, 0), (8, 0)]
        check()

    def assert_repeated_source(self, kind, *, accepted, ground_only=False):
        require_source = N._require_source_connection

        def repeated(seg, source_xz, **kwargs):
            net = kwargs["net"]
            fields = kwargs["fields"]
            field = next(iter(fields.values()))
            # The source fixtures mark their entire deck road as bridge. Add a
            # real, separate ground road so rebuilding the complete preview has
            # measurable terrain work, without moving the source or its deck.
            # Its 2 m ribbon and full batter stay in zone (0, 0), entirely
            # covered by the fixture's field, and clear of the source deck.
            corridor = net.routemod.Corridor(
                field, cell_m=1.0, grade_max=0.08, roughness_weight=0.0)
            ground, _ = net._ww_leg(
                field, corridor, (-4.0, -8.0), (4.0, -8.0), width=2.0)()
            ground.update(id="numeric-preview-ground",
                          **{"from": "preview-ground-a", "to": "preview-ground-b"})
            segments = [*kwargs["segments"], ground]
            kwargs["segments"] = segments
            kwargs["population"] = N._source_crossing_population(
                segments, kwargs["crossings"], net)

            import ribbon
            flat_patch = ribbon._flat_patch
            work = {"generated": 0, "field": 0}

            def sampled_patch(zx, zz, generated):
                def sampled_height(x, z):
                    # Count actual numeric vertex generation, not construction
                    # calls: the production patch and ribbon.stamp still run.
                    work["generated"] += 1
                    return generated(x, z)
                return flat_patch(zx, zz, sampled_height)

            def counted_at(original):
                def sample(x, z):
                    work["field"] += 1
                    return original(x, z)
                return sample

            outcomes = []
            measurements = []
            with ExitStack() as stack:
                stack.enter_context(patch.object(ribbon, "_flat_patch", sampled_patch))
                for measured in fields.values():
                    stack.enter_context(patch.object(
                        measured, "at", counted_at(measured.at)))
                kwargs["preview"] = N._source_preview(fields, segments, net)
                # Creating a batch must not compile terrain for ground sources.
                self.assertEqual(work, {"generated": 0, "field": 0})
                for _ in range(2):
                    before = dict(work)
                    try:
                        require_source(seg, source_xz, **kwargs)
                    except ValueError as exc:
                        outcomes.append(str(exc))
                    else:
                        outcomes.append(None)
                    measurements.append({key: work[key] - before[key] for key in work})

            first, second = measurements
            self.assertEqual(outcomes[0], outcomes[1],
                             "reuse must preserve the full physical verdict")
            self.assertEqual(outcomes[0] is None, accepted)
            if ground_only:
                self.assertEqual(first, {"generated": 0, "field": 0})
                self.assertEqual(second, {"generated": 0, "field": 0})
            else:
                self.assertGreaterEqual(first["generated"], ribbon.tcdata.PITCH ** 2,
                                        "exercise at least one full terrain patch")
                self.assertEqual(second["generated"], 0,
                                 "a second source must not regenerate terrain patches")
                self.assertGreater(first["field"], first["generated"])
                self.assertGreater(second["field"], 0,
                                   "the second check must still examine the real bed")
            if outcomes[0] is not None:
                raise ValueError(outcomes[0])

        # Adapt the existing numeric fixture at its consumer boundary; neither
        # the routing, ribbon compiler, deck builder nor guards are substituted.
        with patch.object(N, "_require_source_connection", repeated):
            self.assertTrue(N._source_connection_regression(kind), kind)

    def test_registered_deck_reuses_numeric_terrain_and_keeps_verdict(self):
        self.assert_repeated_source("registered_deck", accepted=True)

    def test_declared_deck_reuses_numeric_terrain_and_keeps_verdict(self):
        self.assert_repeated_source("declared_deck", accepted=True)

    def test_detached_deck_is_still_physically_refused_after_reuse(self):
        self.assert_repeated_source("detached_deck", accepted=False)

    def test_ground_only_sources_leave_preview_unbuilt(self):
        self.assert_repeated_source("interior", accepted=True, ground_only=True)


if __name__ == "__main__":
    unittest.main()
