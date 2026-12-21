"""A roundoff-sized arc error cannot shorten the declared level bank run."""
from pathlib import Path
import math
import sys
import unittest

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import crossing_physical as P
import field as F


class BankLevelRunTests(unittest.TestCase):
    @staticmethod
    def approach(*, blocked_boundary=False, distances=None, deck_skew=0., ground_y=40.6):
        bank = np.array([72.3, 13.7])
        direction = np.array([math.cos(.3), math.sin(.3)])
        distances = np.arange(0., 16., 2.) if distances is None else np.asarray(distances)
        nodes = bank + distances[:, None] * direction
        axis = np.arange(-256., 257.)
        xs, zs = np.meshgrid(axis, axis)
        if blocked_boundary:
            distance = (xs-bank[0])*direction[0] + (zs-bank[1])*direction[1]
            heights = np.minimum(48.35, 44.6 + .65*distance)
        else:
            heights = np.full(xs.shape, ground_y)
        field = F.Field('constructed-bank', 0., 0., 256.5, 1., len(axis),
                        heights, np.zeros(heights.shape, dtype=np.uint16))
        physical = P.PhysicalFields({'constructed-bank': field},
                                    {'seed': 'constructed-bank'}, keepout_discs=[])
        other = bank - 20.*np.array([math.cos(.3+deck_skew), math.sin(.3+deck_skew)])
        result = physical._compile_side(
            {'id': 'level-run'}, {'xz': bank.tolist()}, {'xz': other.tolist()},
            40., {'nodes': nodes.tolist(), 'goal_xz': nodes[-1].tolist()}, 0)
        return result, nodes

    def test_published_profile_keeps_the_complete_six_metre_run(self):
        result, nodes = self.approach()
        self.assertTrue(result['ok'], result)
        segment = result['segment']
        points = np.asarray(segment['nodes'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        distances = arcs[-2] - arcs[:-1]
        boundary = int(np.argmin(abs(distances-6.)))
        self.assertAlmostEqual(distances[boundary], 6., places=12)
        self.assertAlmostEqual(segment['profile_y'][boundary], 40., places=9)
        np.testing.assert_allclose(
            np.asarray(segment['profile_y'])[:-1][distances <= 6.+1e-9],
            40., rtol=0., atol=1e-9)
        np.testing.assert_array_equal(points[:-1], nodes[::-1])

    def test_level_run_between_stations_remains_level_when_interpolated(self):
        result, _ = self.approach(distances=[0., 2., 4., 5.9, 7.9, 9.9, 11.9, 13.9])
        self.assertTrue(result['ok'], result)
        segment = result['segment']
        points = np.asarray(segment['nodes'])
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        at_boundary = np.interp(arcs[-2]-6., arcs, segment['profile_y'])
        self.assertAlmostEqual(at_boundary, 40., places=9)

    def test_boundary_that_cannot_hold_the_datum_is_refused_by_number(self):
        result, _ = self.approach(blocked_boundary=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['stage'], 'pinned_bank_constraint')
        self.assertGreater(result['footprint_high_y']-result['cut_fill_max_m'], 40.)
        self.assertEqual(result['required_y'], 40.)

    def test_pair_refuses_measured_centre_outside_the_held_datum_before_routing(self):
        import route
        from crossing_reachability_cases import fixture, isolate

        source, graph, near = fixture()
        field = next(iter(source.fields))
        isolate(graph, near)
        far = {"xz": [8., 0.]}
        datum = 40.
        cap = route.CUT_FILL_MAX
        for index, height in ((1, datum+cap+1), (0, datum-cap-1)):
            with self.subTest(bank=index, height=height):
                field.h[:] = datum
                bank = (near, far)[index]
                x, z = bank["xz"]
                row, col = field.h.shape[0]//2+int(z), field.h.shape[1]//2+int(x)
                field.h[row, col] = height
                physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
                physical.bind_approach_graphs(graph, graph)
                proof = physical.candidate({"id": "centre-clamp"}, near, far, datum)
                self.assertEqual(proof["stage"], "bank_datum", proof)
                self.assertEqual(proof["routed_pairs_tested"], 0)
                self.assertEqual(proof["banks"][index]["bank_datum_certificate"],
                                 dict(bank_xz=bank["xz"], generated_y=height,
                                      required_y=datum, cut_fill_max_m=cap))

        field.h[:] = datum+cap
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        physical.bind_approach_graphs(graph, graph)
        boundary = physical.candidate({"id": "clamp-edge"}, near, far, datum)
        self.assertNotEqual(boundary["stage"], "bank_datum", boundary)

        # A fractional corridor origin can put the routed first cell within
        # the prepend tolerance but not exactly on the declared bank.
        graph.corr.x0, graph.corr.z0 = -64.+5e-10, -64.
        field.h[64, 72] = datum+cap+1
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        physical.bind_approach_graphs(graph, graph)
        unknown = physical.candidate({"id": "unproved-bank-root"}, near, far, datum)
        self.assertNotEqual(unknown["stage"], "bank_datum", unknown)

    def test_fixed_join_refuses_a_worsened_deck_edge_before_goal_search(self):
        from crossing_reachability_cases import fixture, isolate

        source, graph, near = fixture()
        field, = source.fields
        far = {"xz": [8., -2.]}
        isolate(graph, near)
        for side, vertex in ((0, (1, 0)), (1, (7, -2))):
            with self.subTest(side=side):
                field.h[:] = 40.
                x, z = vertex
                field.h[64+z, 64+x] = 39.5
                physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
                physical.bind_approach_graphs(graph, graph)
                proof = physical.candidate({"id": "skew"}, near, far, 40.5)
                self.assertEqual(proof["stage"], "bank_deck_rim")
                self.assertEqual(proof["routed_pairs_tested"], 0)
                witness, = proof["banks"][side]["mandatory_deck_rim"]
                self.assertEqual(witness["rim_xz"], list(vertex))
                self.assertEqual(witness["step_after_m"], 1.)
                # The same half-metre rise must not be refused when it
                # improves a pre-existing drop rather than worsening it.
                field.h[64+z, 64+x] = 41.5
                physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
                physical.bind_approach_graphs(graph, graph)
                better = physical.candidate({"id": "skew"}, near, far, 40.5)
                self.assertNotEqual(better["stage"], "bank_deck_rim")

    def test_skewed_approach_cannot_grade_the_deck_bed(self):
        result, _ = self.approach(deck_skew=.65, ground_y=42.)
        self.assertFalse(result["ok"], "a crossing approach may not grade under the deck")
        self.assertEqual(result["stage"], "approach_writer")

    def test_cardinal_deck_edge_has_an_exact_bank_refusal_witness(self):
        bank = (32., 0.)
        other = (12., 0.)
        nodes = [bank, (34., 0.), (36., 0.), (38., 0.), (40., 0.), (42., 0.)]
        heights = np.full((257, 257), 40.)
        heights[128, 159] = 39.5  # One metre inside the deck, across a zone seam.
        field = F.Field("bank-cardinal", 0., 0., 128.5, 1., 257, heights,
                        np.zeros(heights.shape, dtype=np.uint8))
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        path = {"nodes": nodes, "goal_xz": nodes[-1]}
        result = physical._compile_side(
            {"id": "bank-cardinal"}, {"xz": bank}, {"xz": other}, 42., path, 0)
        self.assertFalse(result["ok"], result)
        edge, = result["why"]["mandatory_deck_rim"]
        self.assertEqual((edge["taken_xz"], edge["rim_xz"]), ([32, 0], [31, 0]))
        self.assertEqual((edge["step_before_m"], edge["step_after_m"]), (.5, 2.5))

        # Same protected vertex, same width and ownership: a legal step
        # still goes through the full compiler with the declared centre.
        good = physical._compile_side(
            {"id": "bank-cardinal"}, {"xz": bank}, {"xz": other}, 40.25, path, 0)
        self.assertTrue(good["ok"], good)
        self.assertAlmostEqual(physical._delta_at(good["comps"], *bank), .25)
        self.assertIsNone(physical._delta_at(good["comps"], 31., 0.))

    def test_skewed_walked_bank_centre_belongs_to_the_road(self):
        import ribbon

        # Fresh-seed rank 162: the normalized projection of the second
        # bank rounded inside the deck despite being on its join plane.
        other, bank = (2698., -2044.), (2716., -2046.)
        protected = P.deck_ground_mask(bank, other)
        self.assertFalse(protected(*other))
        self.assertFalse(protected(*bank))
        under_deck = (2715., -2046.)
        self.assertTrue(protected(*under_deck))

        field = F.Field("bank-plane", 2720., -2048., 128.5, 1., 257,
                        np.full((257, 257), 32.75),
                        np.zeros((257, 257), dtype=np.uint8))
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        nodes = [list(bank), [2725., -2047.], [2734., -2048.]]
        plan = physical._compile_side(
            {"id": "bank-plane"}, {"xz": bank}, {"xz": other}, 32.5,
            {"nodes": nodes, "goal_xz": nodes[-1]}, 1)
        self.assertTrue(plan["ok"], plan)
        self.assertAlmostEqual(physical._delta_at(plan["comps"], *bank), -.25)
        self.assertIsNone(physical._delta_at(plan["comps"], *under_deck))

        segment = dict(plan["segment"], terminal_owners={"bank": {
            "crossing_id": "bank-plane", "bank_xz": bank, "opposite_xz": other}})
        compilers, _ = ribbon.stamp(segment, plan["patches"],
                                    sorted(plan["comps"]), ribbon.PadKeepOut([], []))
        self.assertAlmostEqual(physical._delta_at(compilers, *bank), -.25)
        self.assertIsNone(physical._delta_at(compilers, *under_deck))

    def test_small_neighbor_nudge_cannot_hide_an_authored_bank_step(self):
        import ribbon
        import route

        heights = np.full((131, 131), 43.0)
        heights[65, 65:67] = 40.0
        field = F.Field("bank-rim", 0., 0., 65.5, 1., 131,
                        heights, np.zeros(heights.shape, dtype=np.uint16))
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        comp = ribbon.tcdata.Compiler(0, 0)
        limit = route._junction().SLIDE_PER_M
        comp.set_height(*ribbon.tcdata.vertex_mask_index(*comp.centre, 0., 0.),
                        limit + 0.004)
        neighbor = ribbon.tcdata.vertex_mask_index(*comp.centre, 1., 0.)
        comp.set_height(*neighbor, 0.001)
        patches = physical.patches([(0, 0)])

        refusal = physical._judge_written({(0, 0): comp}, patches, ())
        self.assertFalse(refusal["ok"], refusal)
        self.assertEqual(refusal["rim_caused"], 1)
        self.assertEqual(refusal["rim_worst_m"], round(limit + 0.003, 4))
        self.assertEqual(refusal["water_sign"], "CLEAR")

        # A small nudge really does change the step the player will cross.
        comp.set_height(*neighbor, 0.009)
        self.assertTrue(physical._judge_written({(0, 0): comp}, patches, ())["ok"])

    def test_subcentimetre_bank_write_cannot_create_an_unsafe_step(self):
        from ribbon import tcdata as tc

        heights = np.full((65, 65), 40.0)
        heights[32, 33] = 39.22
        field = F.Field("minor-bank-rim", 0., 0., 32.5, 1., 65,
                        heights, np.zeros(heights.shape, dtype=np.uint8))
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        comp = tc.Compiler(0, 0)
        patches = physical.patches([(0, 0)])
        bank = tc.vertex_mask_index(*comp.centre, 0., 0.)

        comp.set_height(*bank, .001)
        self.assertTrue(physical._judge_written({(0, 0): comp}, patches, ())["ok"])

        comp.set_height(*bank, .004)
        refusal = physical._judge_written({(0, 0): comp}, patches, ())
        self.assertFalse(refusal["ok"], refusal)
        self.assertGreater(refusal["rim_caused"], 0)
        self.assertAlmostEqual(refusal["rim_worst_m"], .784)
        self.assertEqual(refusal["water_sign"], "CLEAR")

    def test_seating_surface_matches_serialized_road_union_at_zone_edge(self):
        from ribbon import tcdata as tc

        heights = np.full((131, 131), 40.0)
        field = F.Field("bank-seating", 0., 0., 65.5, 1., 131,
                        heights, np.zeros(heights.shape, dtype=np.uint16))
        physical = P.PhysicalFields({field.id: field}, {}, keepout_discs=[])
        west, east, later = tc.Compiler(0, 0), tc.Compiler(1, 0), tc.Compiler(1, 0)
        west_cell = tc.vertex_mask_index(*west.centre, 31., 0.)
        east_cell = tc.vertex_mask_index(*east.centre, 32., 0.)
        west.set_height(*west_cell, 0.2, 0.3)
        west.set_height(*tc.vertex_mask_index(*west.centre, 32., 0.), 7.0)
        east.set_height(*east_cell, 2.0)
        later.set_height(*east_cell, 0.0, 1.0 / 3.0)
        pair = ({"comps": {(0, 0): west, (1, 0): east}},
                {"comps": {(1, 0): later}})

        def decoded(comp, cell):
            gx, gy = cell
            return sum(tc.parse(comp.blob())["heights"][gy * tc.PITCH + gx])

        expected = 40.0 + 0.25 * decoded(west, west_cell) + 0.75 * decoded(later, east_cell)
        self.assertAlmostEqual(physical._pair_height(pair, 31.75, 0.0), expected, places=12)


class DeclaredWetCrossingTests(unittest.TestCase):
    @staticmethod
    def fixture():
        import geography
        import route
        import worldseed

        datum = route.WATER_LEVEL + route.DECK_CLEARANCE_M
        n = 385
        z = np.arange(n)[:, None] - n // 2
        heights = np.broadcast_to(np.where((z > 0) & (z < 24), 28., datum),
                                  (n, n)).astype(np.float32)
        biomes = np.ones(heights.shape, dtype=np.uint8)
        water_field = geography.crossings_survey().W.Field
        near, far = (water_field(role, 0., 0., n / 2, 1., n, heights, biomes)
                     for role in (worldseed.TRUNK_PRIMARY, worldseed.TRUNK_SECONDARY))
        field = F.Field(near.id, 0., 0., n / 2, 1., n, heights, biomes)

        class OneHandoff(P.PhysicalFields):
            def _route_paths(self, graph, bank, stats):
                # One declared handoff per side. Leave profiling, stamps,
                # rim checks and deck geometry to their real judges.
                x, z = bank["xz"]
                direction = -1 if z < 12. else 1
                nodes = [[x, z + direction * i] for i in range(0, 41, 2)]
                yield {"nodes": nodes, "goal_xz": nodes[-1]}

        physical = OneHandoff({field.id: field}, {"constructed": True}, keepout_discs=[])
        physical.approach_graphs = (None, None)
        return near, far, physical, datum

    def test_low_beach_extends_to_level_banks_without_grading_the_channel(self):
        import geography

        near, far, physical, datum = self.fixture()
        field, = physical.fields
        z = np.arange(field.n) - field.n // 2
        for heights in (field.h, near.heights, far.heights):
            heights[((z <= 0) & (z >= -5)) | ((z >= 24) & (z <= 29)), :] = 30.75
        crossing = geography.CROSSING_PLAN[0]
        reach = lambda x, z: x == 0.
        nodes, absent = geography.crossing_nodes(
            near, far, {}, plan=(crossing,), reach_near=reach, reach_far=reach,
            physical=physical, roots=((0., -60.), (0., 84.)), workers=1)
        self.assertFalse(absent, [row["reason"] for row in absent])
        a, b = (nodes[crossing[side]] for side in ("near", "far"))
        self.assertLess(a["xz"][1], -5.)
        self.assertGreater(b["xz"][1], 29.)
        self.assertTrue(a["measured"]["physical"]["approach"]["ok"])
        self.assertLessEqual(a["measured"]["span_m"], geography.BRIDGE_MAX_SPAN_M)
        self.assertEqual(physical.vertex(0, 12), 28.)

    def test_offset_reachable_banks_are_not_lost_to_nearest_projection(self):
        import geography

        near, far, physical, _ = self.fixture()
        import route
        field, = physical.fields
        corridor = route.Corridor(field, cell_m=4., grade_max=route.GRADE["trunk"])
        graph = geography.RoadGraph(field, cls="trunk",
            forbid=np.zeros((corridor.m, corridor.m), dtype=bool))
        physical.bind_approach_graphs(graph, graph)
        crossing = geography.CROSSING_PLAN[0]
        nodes, absent = geography.crossing_nodes(
            near, far, {}, plan=(crossing,), reach_near=lambda x, z: x == -4.,
            reach_far=lambda x, z: x == 4., physical=physical,
            roots=((0., -60.), (0., 84.)), workers=1)
        self.assertFalse(absent, [row["reason"] for row in absent])
        a, b = (nodes[crossing[side]] for side in ("near", "far"))
        self.assertEqual((a["xz"][0], b["xz"][0]), (-4., 4.))
        self.assertTrue(a["measured"]["physical"]["approach"]["ok"])
        self.assertEqual(physical.vertex(0, 12), 28.)

    def test_wet_crossing_and_road_share_the_verified_datum(self):
        import geography
        from road_requirements import measure_ground_grade
        import route
        import spec

        near, far, physical, datum = self.fixture()
        crossing = geography.CROSSING_PLAN[0]
        reach = lambda x, z: x == 0.
        nodes, absent = geography.crossing_nodes(
            near, far, {}, plan=(crossing,), reach_near=reach, reach_far=reach,
            physical=physical, roots=((0., -60.), (0., 84.)), workers=1)
        self.assertFalse(absent, [row["reason"] for row in absent])
        for side in ("near", "far"):
            self.assertEqual(nodes[crossing[side]]["level_y"], datum)
        published = spec._declared_crossing(crossing["id"], crossing["near"],
            crossing["far"], [], "", nodes)
        self.assertEqual(published["bank_a"]["road_deck_y"], datum)
        self.assertEqual(published["bank_b"]["road_deck_y"], datum)
        proof = nodes[crossing["near"]]["measured"]["physical"]
        self.assertTrue(proof["approach"]["ok"])
        for approach in proof["planned_approaches"]:
            self.assertLessEqual(measure_ground_grade(approach), route.GRADE["trunk"])

    def test_candidate_does_not_compile_a_relaxed_trunk_approach(self):
        _, _, physical, _ = self.fixture()
        # This flat dry shelf reaches the old low beach datum only at a
        # relaxed 25%. The old approach planner marked that stamp clear.
        near, far = {"xz": [0., -4.]}, {"xz": [0., 28.]}
        nodes = [[0., -4. - i] for i in range(0, 41, 2)]
        result = physical._compile_side({"id": "trunk"}, near, far, 30.6,
            {"nodes": nodes, "goal_xz": nodes[-1]}, 0)
        self.assertFalse(result["ok"], result.get("segment", {}).get("grade_limit"))
        self.assertEqual(result["stage"], "approach_profile")


if __name__ == '__main__':
    unittest.main()
