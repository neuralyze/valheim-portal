"""Real native mixed-road profiles, not callback/API acceptance substitutes."""
from pathlib import Path
import copy
import json
import sys
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import shores as S
from shore_road_preview import NativeShorePreview, _MeasuredField
from crossing_physical import CoverageError


SOURCE_ID = 'ferry-eastisle-inland'
TERMINAL_ID = 'ferry-terminal-eastisle'


def mixed_channel_fixture(*, forbidden=False, surface_channel=True, inland_channel=True,
                          cell_m=1.):
    """A dry fixed landing, then an unavoidable bridgeable inland channel.

    Search cells are confined to a straight lane; its width-aware physical
    probes still read the actual measured shoulders. There is no dry detour.
    The optional overlay puts the channel only in the supplied surface, not
    the graph field, to detect bare-field substitution by physical profiling.
    """
    n = 257
    axis = np.arange(n, dtype=float) - n // 2
    _xx, zz = np.meshgrid(axis, axis)
    heights = np.full((n, n), 31.4, dtype=np.float32)
    # The actual owned six-metre landing is at 30.6; its inland transition
    # rises at 20%, below the unchanged construction ceiling.
    shore = zz >= -10.
    heights[shore] = 30.6 + .2 * np.clip(-zz[shore] - 6., 0., 4.)
    if inland_channel:
        heights[(zz >= -64.) & (zz <= -44.)] = 28.
    measured = S.W.Field('mixed-channel', 0., 0., n / 2, 1., n, heights,
                         np.ones((n, n), dtype=np.uint8))
    graph_heights = heights.copy()
    if not surface_channel:
        graph_heights[(zz >= -64.) & (zz <= -44.)] = 31.4
    native = S.F.Field(measured.id, measured.cx, measured.cz, measured.half,
                       measured.step, measured.n, graph_heights, measured.biomes)
    corr = S.route.Corridor(native, cell_m=cell_m, grade_max=S.route.GRADE_CEILING)
    forbidden_cells = np.ones((corr.m, corr.m), dtype=bool)
    _row, col = corr.cell_of(0., -100.)
    forbidden_cells[:, col] = False
    if forbidden:
        row, _col = corr.cell_of(0., -54.)
        forbidden_cells[row, :] = True
    corr.forbid = forbidden_cells.copy()
    corr.guidance = np.full((corr.m, corr.m), .125, dtype=float)
    graph = SimpleNamespace(corr=corr, ok=~forbidden_cells, cls='spur')
    source = dict(xz=(0., -100.), island='numeric', patch=measured.id)
    return graph, S.GeneratedSurface({measured.id: measured}), source


def native_call(preview, graph, surface, source, **kwargs):
    return preview(graph=graph, surf=surface, source_id=SOURCE_ID,
                   source_node=source, terminal_id=TERMINAL_ID,
                   root=(0., 0.), bearing=0., width_m=4., level_y=30.6, **kwargs)


class DryShoreFootprintTests(unittest.TestCase):
    def test_town_can_depart_mid_street_when_ends_are_blocked(self):
        from unittest.mock import patch
        graph, _, source = mixed_channel_fixture(inland_channel=False)
        preview = NativeShorePreview(native_writer=True)
        kernel = preview._prepare()
        town = dict(centre=source["xz"], streets=[
            dict(name="closed", walkable=False, nodes=[[0., -40.], [0., -30.]]),
            dict(name="main", walkable=True, nodes=[[-12., -100.], [12., -100.]])])
        with TemporaryDirectory() as directory, patch.object(
                kernel.worldseed, "plan_path", return_value=Path(directory) / "plan.json"):
            path = kernel.worldseed.plan_path(kernel.SEED)
            plan = dict(seed=kernel.SEED, world=kernel.WORLD, towns={SOURCE_ID: town})
            path.write_text(json.dumps(plan))
            def exits():
                return list(preview._street_exits(graph, SOURCE_ID, source, (0., 0.), 4.))
            self.assertEqual(exits(), [dict(street="main", node=SOURCE_ID,
                                           handoff_xz=[0., -100.])])
            graph.ok[graph.corr.cell_of(0., -100.)] = False
            self.assertEqual(exits(), [])
            graph.ok[:] = True
            path.write_text(json.dumps(dict(plan, seed="other")))
            self.assertEqual(exits(), [])

    def test_dry_footprint_checks_the_margin_but_returns_the_center_height(self):
        _, surface, _ = mixed_channel_fixture(inland_channel=False)
        field, = surface.fields.values()
        inset = S.W.Field("inset", 0., 0., .5, 1., 1,
                          np.array([[17.25]], dtype=np.float32),
                          np.ones((1, 1), dtype=np.uint8))
        measured = _MeasuredField(field,
                                  S.GeneratedSurface({**surface.fields, "inset": inset}))
        points = np.array([[0., 0.], [.5, -.5], [2.125, -11.75]])
        expected = []
        for x, z in points:
            self.assertTrue(measured.contains(x, z, margin=.5))
            expected.append(measured.bilinear(x, z))
        np.testing.assert_array_equal(
            measured._sample_dry_footprint(points).view(np.uint64),
            np.asarray(expected).view(np.uint64))
        self.assertEqual(expected[0], 17.25)
        with self.assertRaisesRegex(S.MissingGeneratedCoverage, r"\(129.0,"):
            measured._sample_dry_footprint(np.array([[128., 0.]]))

    def test_nonfinite_corner_precedes_a_later_uncovered_footprint(self):
        _, surface, _ = mixed_channel_fixture(inland_channel=False)
        field, = surface.fields.values()
        field.heights[129, 129] = np.nan
        measured = _MeasuredField(field, surface)
        with self.assertRaisesRegex(CoverageError, r"\(0.5, 0.5\)"):
            measured._sample_dry_footprint(np.array([[0., 0.], [128., 0.]]))


class FerryAnchorTests(unittest.TestCase):
    def test_same_component_can_offer_a_short_lowland_approach(self):
        import shore_transport as transport

        n = 129
        h = np.full((n, n), 32., dtype=np.float32)
        h[64, 24] = 42.
        terrain = S.F.Field("inland", 0., 0., n/2, 1., n, h,
                            np.ones((n, n), dtype=np.uint8))
        graph = S.geography.RoadGraph(terrain, cls="spur",
                                     forbid=np.zeros((32, 32), dtype=bool))
        xs = np.array([-40., 18., 24.])
        zs = np.zeros(3)
        roots = [(48., 0.), (-60., 0.)]
        ranks = np.arange(3)
        proposed = list(transport._inland_access(
            graph, graph, xs, zs, ranks, roots))
        self.assertIn(((24., 0.), (48., 0.)), proposed)
        self.assertNotIn(((-40., 0.), (-60., 0.)), proposed)
        self.assertIn(((-40., 0.), None), proposed)

    def test_pad_split_keeps_a_shore_side_inland_anchor(self):
        from shore_transport import _destination_anchors, _source_cell

        n = 129
        terrain = S.F.Field("pad-split", 0., 0., n / 2, 1., n,
                            np.full((n, n), 40., dtype=np.float32),
                            np.ones((n, n), dtype=np.uint8))
        graph = S.geography.RoadGraph(terrain, cls="spur",
                                     forbid=np.zeros((32, 32), dtype=bool))
        xs, zs = [-20., -28., 20., 28.], [0.] * 4
        ranks = range(4)
        unprotected = list(_destination_anchors(graph, graph, xs, zs, ranks))
        self.assertEqual(unprotected, [(-20., 0.)])

        pad = dict(x=0., z=0., hw=2., hd=65., role="site_pad")
        preview = NativeShorePreview(pad_keepouts=SimpleNamespace(routing_claims=[pad]))
        protected = preview._protected_anchor_graph(graph, 4.)
        selected = list(_destination_anchors(graph, protected, xs, zs, ranks))
        self.assertEqual(selected, [(-20., 0.), (20., 0.)])
        landings = [protected.lab[_source_cell(protected, anchor)] for anchor in selected]
        self.assertNotEqual(*landings)
        self.assertEqual(landings[1], protected.lab[_source_cell(protected, (48., 0.))])

        # Reversed survey ranks must stay ahead of the numerical component labels.
        ranked = _destination_anchors(
            graph, protected, np.asarray(xs), np.asarray(zs), np.arange(3, -1, -1))
        self.assertEqual(list(ranked), [(28., 0.), (-28., 0.)])

        # A later invalid sample must not erase an already yielded anchor.
        invalid = _destination_anchors(
            graph, protected, np.array([-20., 500.]), np.zeros(2), np.arange(2))
        self.assertEqual(next(invalid), (-20., 0.))
        with self.assertRaisesRegex(ValueError, "outside the corridor grid"):
            next(invalid)


class NativeShorePreviewTests(unittest.TestCase):
    def test_preview_retains_selected_bank_not_every_rejected_alternative(self):
        graph, surface, source = mixed_channel_fixture()
        rejected = [{'rank': k, 'why': 'bank rim'} for k in range(1000)]
        source['measured'] = dict(span_m=48., earlier_ranked_refusals=rejected,
                                  earlier_unverified_coverage=[{'rank': 1001}])
        result = native_call(NativeShorePreview(), graph, surface, source)
        scope = result['native_approach']['preflight_scope']
        measured = scope['source_node']['measured']
        self.assertNotIn('earlier_ranked_refusals', measured)
        self.assertEqual(measured['earlier_ranked_refusal_count'], 1000)
        self.assertEqual(measured['span_m'], 48.)
        self.assertEqual(measured['earlier_unverified_coverage'], [{'rank': 1001}])
        self.assertEqual(len(source['measured']['earlier_ranked_refusals']), 1000)

    def test_unavoidable_inland_channel_uses_native_crossing_and_profile(self):
        graph, surface, source = mixed_channel_fixture()
        self.assertTrue(S.approach(surface, (0., 0.), 0., 4.))
        self.assertIsNone(S.road_preview(graph, surface, source, (0., 0.), 0., 4.))
        result = native_call(NativeShorePreview(), graph, surface, source)
        self.assertIsNotNone(result)
        record = result['native_approach']
        self.assertTrue(record['crossings'])
        self.assertGreater(record['bridged_stations'], 0)
        self.assertEqual(record['residual_infeasible'], [])
        self.assertEqual(record['profile_constraints']['verdict'], 'CLEAR')
        self.assertEqual(record['self_adjacency']['verdict'], 'CLEAR')
        self.assertEqual(record['census']['verdict'], 'PROVISIONAL')
        self.assertEqual(len(record['profile_y']), len(record['nodes']))
        self.assertEqual(len(record['is_bridge']), len(record['nodes']))
        self.assertEqual(record['nodes'][-1], [0., 0.])
        points = np.asarray(record['nodes'])
        profile = np.asarray(record['profile_y'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        last = arcs >= arcs[-1] - S.BANK_LEVEL_M - 1e-8
        np.testing.assert_allclose(profile[last], 30.6, atol=.0005)
        np.testing.assert_allclose(points[last, 0], 0., atol=1e-8)
        self.assertFalse(np.any(np.asarray(record['is_bridge'])[last]))
        bridge = np.flatnonzero(record['is_bridge'])
        self.assertTrue(np.all(points[bridge, 1] < -S.BANK_LEVEL_M))
        self.assertTrue(all(c['span_m'] <= 96. for c in record['crossings']))
        grade = abs(np.diff(profile)) / np.diff(arcs)
        self.assertLessEqual(float(grade.max()), record['grade_limit'] + .0011)
        scope = record['preflight_scope']
        self.assertEqual(scope['kind'], 'local measured approach preflight')
        self.assertIn('native writer', scope['authority_pending'])
        self.assertIn('saved world', scope['authority_pending'])
        json.dumps(result, allow_nan=False)
        yaml.safe_dump(result)

    def test_coarse_bank_contact_retains_a_feasible_native_profile(self):
        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        result = native_call(NativeShorePreview(), graph, surface, source)
        self.assertIsNotNone(result)
        record = result['native_approach']
        self.assertEqual(record['profile_constraints']['verdict'], 'CLEAR')
        self.assertFalse(record['residual_infeasible'])
        points = np.asarray(record['nodes'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        profile = np.asarray(record['profile_y'])
        self.assertLessEqual(
            float(np.max(abs(np.diff(profile)) / np.diff(arcs))),
            record['grade_limit'] + .0011)

    def test_ordinary_source_resnap_keeps_its_measured_pad_connection(self):
        import network
        import ribbon

        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        pad = dict(site_id="source-pad", name="source-pad", x=0., z=-100.,
                   hw=4., hd=4., role="settlement_pad", datum_y=30.6)
        pads = ribbon.pad_keepouts_from_chain([], [], planned=[pad])
        corridor = graph.corr
        graph.ok[:] = True
        corridor.forbid = network.pad_forbid_mask(
            [pad], corridor.x0, corridor.z0, corridor.cell_m, corridor.m,
            S.route.footprint_half_m(4.))
        i, j = corridor.nearest_allowed(*source["xz"])
        graph.ok[i-2:i+3, j-2:j+3] = False
        graph.ok[i, j] = True
        corridor.forbid |= ~graph.ok

        preview = NativeShorePreview(pad_keepouts=pads)
        result = native_call(preview, graph, surface, source)
        self.assertIsNotNone(result, "the reachable snap reconnects to the same pad")
        record = result["native_approach"]
        reach = record["terminal_reach"]
        self.assertEqual(reach["node"], SOURCE_ID)
        self.assertEqual(reach["end"], "start")
        self.assertEqual(tuple(reach["requested_xz"]), source["xz"])
        self.assertEqual(tuple(reach["snapped_xz"]), corridor.cell_world(i, j))
        end = record["pad_edge"]["arrival"]["ends"][SOURCE_ID]
        self.assertEqual(end["pads"], [pad["site_id"]])
        self.assertAlmostEqual(end["gap_after_m"], network.ARRIVAL_EPS_M, places=2)
        self.assertGreater(end["added_stations"], 0)
        self.assertEqual(record["nodes"][end["added_stations"]], reach["moved_to_xz"])
        self.assertEqual(record["nodes"][-1], [0., 0.])

    def test_fixed_shore_landing_uses_exact_generator_clearance(self):
        fixture, surface, source = mixed_channel_fixture(inland_channel=False, cell_m=4.)
        with TemporaryDirectory() as tmp:
            loc = Path(tmp) / "locations.json"
            for x, should_connect in ((14.25, True), (11.5, False)):
                loc.write_text(json.dumps({
                    "seed": S.worldseed.seed(),
                    "locations": [{"name": "constructed-location", "x": x,
                                   "z": 2., "exteriorRadius": 8., "quantity": 8}],
                }))
                graph = S.geography.RoadGraph(fixture.corr.fld, cls="spur", loc=loc)
                result = native_call(NativeShorePreview(), graph, surface, source)
                if not should_connect:
                    self.assertIsNone(result, "an actual hard-radius breach remains refused")
                    continue
                self.assertIsNotNone(result, "coarse A* slack is not a fixed landing obstacle")
                from poi import Poi
                standing = Poi("standing-body", 0., -1., 30.6, 0., True, 1)
                blocked = native_call(NativeShorePreview(known_pois=[standing]),
                                      graph, surface, source)
                self.assertIsNone(blocked, "an overlapping standing-body mask stays hard")
                self.assertEqual(result["native_approach"]["nodes"][-1], [0., 0.])

    def test_observed_body_rejects_owned_root_without_moving_or_unprotecting_it(self):
        import poi
        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        body = poi.Poi("observed-rock", 3., 1., 30.2, 0., True, 1)
        original = graph.corr.forbid.copy()
        result = native_call(NativeShorePreview(known_pois=[body]),
                             graph, surface, source)
        self.assertIsNone(result)
        np.testing.assert_array_equal(graph.corr.forbid, original)
        self.assertTrue(body.protected)

    def test_distant_observed_body_preserves_full_owned_landing_and_provisional_scope(self):
        import poi
        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        body = poi.Poi("observed-rock", 80., 40., 30.2, 0., True, 1)
        result = native_call(NativeShorePreview(known_pois=[body]),
                             graph, surface, source)
        self.assertIsNotNone(result)
        record = result["native_approach"]
        self.assertEqual(record["census"]["verdict"], "PROVISIONAL")
        points = np.asarray(record["nodes"])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        landing = arcs >= arcs[-1] - S.BANK_LEVEL_M - 1e-8
        np.testing.assert_array_equal(points[-1], [0., 0.])
        np.testing.assert_allclose(points[landing, 0], 0., atol=1e-8)
        np.testing.assert_allclose(np.asarray(record["profile_y"])[landing],
                                   30.6, atol=.0005)

    def test_planned_installation_margin_rejects_an_owned_landing(self):
        import ribbon
        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        pads = ribbon.pad_keepouts_from_chain([], [], planned=[
            dict(site_id='landing-neighbour', name='landing-neighbour',
                 role='installation_pad', x=12., z=0., hw=1., hd=2.,
                 datum_y=30.6)])
        # The pad rectangle misses the lane. Its canonical installation
        # batter reservation still contains the immutable six-metre landing.
        self.assertIsNone(pads.contains(0., 0.))
        original_mask = graph.corr.forbid.copy()
        result = native_call(NativeShorePreview(pad_keepouts=pads),
                             graph, surface, source)
        self.assertIsNone(result)
        np.testing.assert_array_equal(graph.corr.forbid, original_mask)

    def test_distant_planned_pad_keeps_a_complete_owned_landing(self):
        import ribbon
        graph, surface, source = mixed_channel_fixture(
            inland_channel=False, cell_m=4.)
        pads = ribbon.pad_keepouts_from_chain([], [], planned=[
            dict(site_id='distant-pad', name='distant-pad',
                 role='installation_pad', x=60., z=-40., hw=1., hd=2.,
                 datum_y=31.4)])
        result = native_call(NativeShorePreview(pad_keepouts=pads),
                             graph, surface, source)
        self.assertIsNotNone(result)
        record = result['native_approach']
        self.assertEqual(record['profile_constraints']['verdict'], 'CLEAR')
        self.assertEqual(record['self_adjacency']['verdict'], 'CLEAR')
        points = np.asarray(record['nodes'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        landing = arcs >= arcs[-1] - S.BANK_LEVEL_M - 1e-8
        np.testing.assert_array_equal(points[-1], [0., 0.])
        np.testing.assert_allclose(points[landing, 0], 0., atol=1e-8)
        np.testing.assert_allclose(np.asarray(record['profile_y'])[landing],
                                   30.6, atol=.0005)

    def test_coarse_coast_tries_inland_contacts_without_moving_owned_root(self):
        n = 257
        axis = np.arange(n, dtype=float) - n // 2
        _xx, zz = np.meshgrid(axis, axis)
        heights = np.where(zz <= 0., 30.6 - zz * .1,
                           np.maximum(25., 30.6 - zz * .8)).astype(np.float32)
        measured = S.W.Field('coast', 0., 0., n / 2, 1., n, heights,
                             np.ones((n, n), dtype=np.uint8))
        field = S.F.Field(measured.id, measured.cx, measured.cz, measured.half,
                          measured.step, measured.n, heights, measured.biomes)
        corr = S.route.Corridor(field, cell_m=4., grade_max=S.route.GRADE_CEILING)
        graph = SimpleNamespace(corr=corr, ok=np.ones((corr.m, corr.m), dtype=bool),
                                cls='spur')
        source = dict(xz=(0., -40.), patch=measured.id, island='numeric')
        result = native_call(NativeShorePreview(), graph,
                             S.GeneratedSurface({measured.id: measured}), source)
        self.assertIsNotNone(result)
        record = result['native_approach']
        self.assertEqual(record['profile_constraints']['verdict'], 'CLEAR')
        self.assertFalse(record['residual_infeasible'])
        points = np.asarray(record['nodes'])
        profile = np.asarray(record['profile_y'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        landing = arcs >= arcs[-1] - S.BANK_LEVEL_M - 1e-8
        np.testing.assert_array_equal(points[-1], [0., 0.])
        np.testing.assert_allclose(points[landing, 0], 0., atol=1e-8)
        np.testing.assert_allclose(profile[landing], 30.6, atol=.0005)
        self.assertLessEqual(float(np.max(abs(np.diff(profile)) / np.diff(arcs))),
                             record['grade_limit'] + .0011)

    def test_forbidden_connection_refuses_without_mutating_live_state(self):
        import network as live
        graph, surface, source = mixed_channel_fixture(forbidden=True)
        graph.corr.last_terminal = {'untouched': True}
        original_source = copy.deepcopy(source)
        original_nodes = copy.deepcopy(live.specmod.NODES)
        anchors = copy.deepcopy(live._NODE_ANCHORS)
        starts = copy.deepcopy(live._ARRIVAL_STARTS)
        claims = live._PAD_CLAIMS
        datums = live._PAD_DATUMS
        forbid = graph.corr.forbid
        guidance = graph.corr.guidance
        mask = graph.ok.copy()
        preview = NativeShorePreview()
        self.assertIsNone(native_call(preview, graph, surface, source))
        self.assertEqual(source, original_source)
        self.assertEqual(live.specmod.NODES, original_nodes)
        self.assertEqual(live._NODE_ANCHORS, anchors)
        self.assertEqual(live._ARRIVAL_STARTS, starts)
        self.assertIs(live._PAD_CLAIMS, claims)
        self.assertIs(live._PAD_DATUMS, datums)
        self.assertIs(graph.corr.forbid, forbid)
        self.assertIs(graph.corr.guidance, guidance)
        self.assertEqual(graph.corr.last_terminal, {'untouched': True})
        self.assertFalse(graph.corr.forbid_all_water)
        np.testing.assert_array_equal(graph.ok, mask)
        np.testing.assert_array_equal(forbid, ~mask)

    def test_physical_sampler_not_graph_heights_decides_bridge(self):
        graph, surface, source = mixed_channel_fixture(surface_channel=False)
        self.assertGreater(graph.corr.fld.bilinear(0., -54.), S.W.WATER_LEVEL)
        self.assertLess(surface.at(0., -54.)[0], S.W.WATER_LEVEL)
        result = native_call(NativeShorePreview(), graph, surface, source)
        self.assertIsNotNone(result)
        self.assertGreater(result['native_approach']['bridged_stations'], 0)
        self.assertTrue(result['native_approach']['crossings'])

    def test_reused_kernel_does_not_retain_an_old_source_handoff_or_datum(self):
        graph, surface, source = mixed_channel_fixture()
        preview = NativeShorePreview()
        # The semantic centre stays behind the actual measured exterior contact.
        source['xz'] = (0., -110.)
        source['level_y'] = 50.
        handoff = dict(handoff_xz=[0., -100.], semantic_xz=list(source['xz']),
                       owner='numeric-pad', contact_xz=[0., -101.],
                       rooted_sample_xz=[0., -101.])
        first = native_call(preview, graph, surface, source, source_approach=handoff)
        self.assertIsNotNone(first)
        self.assertEqual(first['nodes'][0], handoff['handoff_xz'])
        self.assertIsNone(first['source_level_y'])
        self.assertEqual(first['native_approach']['preflight_scope']['source_node'],
                         json.loads(json.dumps(source)))
        kernel = preview._kernel
        # Same source identity, different endpoint and a truly impossible datum.
        # A leaked handoff/datum would incorrectly keep accepting the old road.
        second_source = dict(source, xz=(0., -96.))
        self.assertIsNone(native_call(preview, graph, surface, second_source))
        self.assertIs(preview._kernel, kernel)
        self.assertEqual(kernel.specmod.NODES[SOURCE_ID]['xz'], (0., -96.))
        self.assertNotIn(SOURCE_ID, kernel._NODE_ANCHORS)
        self.assertEqual(source['level_y'], 50.)

    def test_unread_landing_is_not_reclassified_as_a_physical_refusal(self):
        graph, surface, source = mixed_channel_fixture()
        # The real generated sampler cannot supply the shoulder beyond x=128.
        with self.assertRaises((CoverageError, SystemExit)):
            NativeShorePreview()(
                graph=graph, surf=surface, source_id=SOURCE_ID,
                source_node=source, terminal_id=TERMINAL_ID,
                root=(128., 0.), bearing=0., width_m=4., level_y=30.6)


if __name__ == '__main__':
    unittest.main()
