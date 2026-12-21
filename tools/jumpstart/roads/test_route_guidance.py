"""Additive routing guidance changes prices, never physical traversability."""
from pathlib import Path
import json
import copy
import math
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import field as fieldmod
import route
from crossing_graph_snapshot import native_routing_signature, routing_snapshot
from crossing_graph_snapshot_cases import _native
from crossing_route_catalog_cases import _same_routes
from crossing_search import (EdgeCosts, TerminalSearch, approach_tree, empty_bank_key,
                             fresh_dry_approach_path, reuse_dry_approach_paths)


def corridor(height=40.0, *, guidance=None):
    n = 36
    fld = fieldmod.Field("constructed-guidance", 0.0, 0.0, n / 2, 1.0, n,
        np.full((n, n), height, dtype=np.float32),
        np.full((n, n), fieldmod.BIOME_CODE["Swamp"], dtype=np.uint8))
    return route.Corridor(fld, cell_m=4.0, guidance=guidance)


def path_cost(corr, path):
    return sum(corr._step_cost(corr.cell_of(*a), corr.cell_of(*b), math.dist(a, b))
               for a, b in zip(path, path[1:]))


class RouteGuidanceTests(unittest.TestCase):
    def test_diagonal_stations_only_enter_the_diagonal_cells(self):
        import network

        corr = corridor()
        corr.x0, corr.z0 = -2000., -50.
        mask = np.ones((corr.m, corr.m), dtype=bool)
        np.fill_diagonal(mask, False)
        path = [corr.cell_world(k, k) for k in range(6)]
        stations = network._owned_approach_stations(path)
        for points in (stations, stations[::-1]):
            self.assertFalse(network._route_crosses_forbid(corr, points, mask))
        # A real offset to either side must still trip the protection.
        for shift in (-1e-7, 1e-7):
            shifted = [(x + shift, z) for x, z in stations]
            self.assertTrue(network._route_crosses_forbid(corr, shifted, mask))
        mask[2, 2] = True
        self.assertTrue(network._route_crosses_forbid(corr, stations, mask))

    def test_default_none_and_assignment_validation(self):
        corr = corridor()
        self.assertIsNone(corr.guidance)
        self.assertIsNone(EdgeCosts(corr).corr.guidance)
        valid = np.zeros((corr.m, corr.m), dtype=np.float64)
        self.assertIs(corridor(guidance=valid).guidance, valid)
        corr.guidance = valid
        invalid = (np.zeros((corr.m - 1, corr.m - 1)), np.zeros((corr.m,)),
                   np.zeros((corr.m, corr.m + 1)), [[0.0]],
                   np.full(valid.shape, -1.0), np.full(valid.shape, np.nan),
                   np.full(valid.shape, np.inf), np.full(valid.shape, -np.inf),
                   valid.astype(complex), valid.astype(object))
        for value in invalid:
            with self.subTest(shape=np.shape(value), dtype=getattr(value, "dtype", None)):
                with self.assertRaisesRegex(ValueError, "finite nonnegative corridor-grid"):
                    corr.guidance = value
                self.assertIs(corr.guidance, valid)
                with self.assertRaises(ValueError):
                    corridor(guidance=value)
        corr.guidance = None
        self.assertIsNone(corr.guidance)

    def test_dry_and_causeway_guidance_is_added_after_biome_and_poi(self):
        for height in (40.0, 30.75):
            for poi_weight in (0.0, 7.0):
                for a, b in (((3, 2), (3, 3)), ((2, 2), (3, 3))):
                    with self.subTest(height=height, poi_weight=poi_weight, edge=(a, b)):
                        corr = corridor(height)
                        corr.poi_weight = poi_weight
                        corr.soft = np.full((corr.m, corr.m), 3.0)
                        d = corr.cell_m * math.dist(a, b)
                        original = corr._step_cost(a, b, d)
                        self.assertIsNotNone(original)
                        self.assertEqual(bool(corr.fillable[b]), height < 31.0)
                        corr.guidance = np.zeros((corr.m, corr.m))
                        corr.guidance[b] = 2.5
                        # Swamp's x4 and the causeway multiplier are already in
                        # original. Guidance is road-metres/m, not another pen.
                        self.assertEqual(corr._step_cost(a, b, d), original + d * 2.5)
                        self.assertEqual(corr._step_cost(b, a, d), original)

    def test_water_entry_and_continuation_have_the_same_additive_units(self):
        corr = corridor(30.75)
        corr.water[3, 3:5] = True
        corr.fillable[3, 3:5] = False
        corr.poi_weight = 0.0
        corr.soft = np.full((corr.m, corr.m), 100.0)
        for a, b in (((3, 2), (3, 3)), ((3, 3), (3, 4))):
            with self.subTest(edge=(a, b)):
                corr.guidance = None
                d = corr.cell_m
                original = corr._step_cost(a, b, d)
                expected = d * corr.bridge_per_m_cost
                if not corr.water[a]:
                    expected += corr.bridge_entry_cost_m
                self.assertEqual(original, expected)
                corr.guidance = np.zeros((corr.m, corr.m))
                corr.guidance[b] = 3.25
                self.assertEqual(corr._step_cost(a, b, d), original + d * 3.25)
        corr.forbid_all_water = True
        self.assertIsNone(corr._step_cost((3, 2), (3, 3), corr.cell_m))
        corr.forbid_all_water = False
        corr.water_forbidden[3, 3] = True
        self.assertIsNone(corr._step_cost((3, 2), (3, 3), corr.cell_m))

    def test_guidance_selects_a_detour_without_forbidding_any_cell(self):
        corr = corridor()
        corr.poi_weight = 0.0
        physical = {name: getattr(corr, name).copy() for name in
                    ("water", "water_forbidden", "fillable", "S", "H", "rough", "Bi")}
        start, goal = (4, 1), (4, 7)
        endpoints = corr.cell_world(*start), corr.cell_world(*goal)
        direct = corr.search(*endpoints)
        self.assertTrue(all(corr.cell_of(*xz)[0] == 4 for xz in direct))
        original_cost = path_cost(corr, direct)
        corr.guidance = np.zeros((corr.m, corr.m))
        corr.guidance[4, 3:6] = 100.0
        guided = corr.search(*endpoints)
        cells = [corr.cell_of(*xz) for xz in guided]
        self.assertNotEqual(guided, direct)
        self.assertEqual((cells[0], cells[-1]), (start, goal))
        self.assertFalse(any(corr.guidance[cell] for cell in cells))
        self.assertGreater(path_cost(corr, guided), original_cost)
        self.assertLess(path_cost(corr, guided), path_cost(corr, direct))
        self.assertIsNone(corr.forbid)
        self.assertIsNone(corr.last_terminal)
        for name, before in physical.items():
            np.testing.assert_array_equal(getattr(corr, name), before)
        for i in range(corr.m):
            for j in range(corr.m):
                for di, dj in ((1, 0), (0, 1), (1, 1), (1, -1)):
                    b = i + di, j + dj
                    if 0 <= b[0] < corr.m and 0 <= b[1] < corr.m:
                        self.assertIsNotNone(corr._step_cost((i, j), b,
                            corr.cell_m * math.hypot(di, dj)))
        pool = EdgeCosts(corr)
        tree = approach_tree({"edge_costs": pool}, pool.corr, start, base=True)
        shared = tree.path_to(goal)
        self.assertAlmostEqual(path_cost(corr, shared), path_cost(corr, guided))
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.forbid[4, 3] = True
        self.assertIsNone(corr._step_cost((4, 2), (4, 3), corr.cell_m))
        corr.forbid = None
        corr.S[4, 3] = 100.0
        self.assertIsNone(corr._step_cost((4, 2), (4, 3), corr.cell_m))

    def test_dry_approach_reuse_respects_mutated_path_mask_and_guide(self):
        corr = corridor()
        corr.forbid_all_water = True
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.guidance = np.zeros((corr.m, corr.m))
        start, goal = (4, 1), (4, 7)
        with reuse_dry_approach_paths():
            direct = fresh_dry_approach_path(corr, start, goal)
            self.assertTrue(all(corr.cell_of(*point)[0] == 4 for point in direct))
            changed_by_caller = fresh_dry_approach_path(corr, start, goal)
            changed_by_caller.pop()
            self.assertEqual(fresh_dry_approach_path(corr, start, goal), direct)

            corr.guidance[4, 3:6] = 100.
            guided = fresh_dry_approach_path(corr, start, goal)
            self.assertNotEqual(guided, direct)
            self.assertFalse(any(corr.guidance[corr.cell_of(*point)] for point in guided))
            corr.forbid[:, 4] = True
            self.assertIsNone(fresh_dry_approach_path(corr, start, goal))
            corr.forbid[3, 4] = False
            opened = fresh_dry_approach_path(corr, start, goal)
            self.assertIn(corr.cell_world(3, 4), opened)
            corr.S[3, 4] += 100.
            self.assertIsNone(fresh_dry_approach_path(corr, start, goal))

    def test_dry_route_does_not_search_large_component_for_grade_isolated_goal(self):
        from crossing_search import ApproachTree

        n = 132
        fld = fieldmod.Field("constructed-dry-approach", 0.0, 0.0, n / 2, 1.0, n,
            np.full((n, n), 40.0, dtype=np.float32),
            np.ones((n, n), dtype=np.uint8))
        corr = route.Corridor(fld, cell_m=4.0)
        corr.forbid_all_water = True
        start, goal = (15, 15), (15, 17)
        corr.S[goal] = 45.0
        settled = []
        original = ApproachTree.path_to

        def measure(tree, target):
            result = original(tree, target)
            settled.append(tree.expanded)
            return result

        with patch.object(ApproachTree, 'path_to', measure):
            self.assertIsNone(fresh_dry_approach_path(corr, start, goal))
        self.assertLessEqual(sum(settled), 128, "a proven isolated goal must not flood the bank")

        # A blocked cell may be the source because native edges test only
        # their destination. Reopening grade access must recover that path.
        corr.S[goal] = 40.0
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.forbid[start] = True
        expected = ApproachTree(corr, start).path_to(goal)
        self.assertIsNotNone(expected)
        self.assertEqual(fresh_dry_approach_path(corr, start, goal), expected)

    def test_edge_owner_isolates_source_and_replacement_uses_fresh_native_trees(self):
        corr = corridor()
        corr.guidance = np.zeros((corr.m, corr.m))
        pool = EdgeCosts(corr)
        owned = pool.corr
        start, goal = (4, 1), (4, 7)
        trees = {"edge_costs": pool}
        first = approach_tree(trees, owned, start, base=True)
        direct = first.path_to(goal)
        corr.guidance[4, 3:6] = 100.0
        self.assertIs(approach_tree(trees, owned, start, base=True), first)
        self.assertEqual(first.path_to(goal), direct)
        self.assertTrue(np.all(owned.guidance == 0.0))
        self.assertFalse(pool.compatible(corr))
        with self.assertRaises(ValueError):
            owned.guidance[4, 4] = 1.0
        with self.assertRaises(ValueError):
            owned.guidance.flags.writeable = True
        changed = copy.copy(owned)
        changed.guidance = corr.guidance.copy()
        self.assertFalse(pool.compatible(changed))
        second = approach_tree(trees, changed, start, base=True)
        self.assertIsNot(second, first)
        self.assertIsNone(second.edge_costs)
        self.assertNotEqual(second.path_to(goal), direct)
        changed.guidance[:] = 0.0
        third = approach_tree(trees, changed, start, base=True)
        self.assertIsNot(third, second)
        self.assertEqual(third.path_to(goal), direct)
        changed.guidance = None
        self.assertFalse(pool.compatible(changed))

    def test_bank_water_feedback_rechecks_changed_measurements_and_reach(self):
        from crossing_search import _bank_water_standoff

        corr = corridor()
        frame = corr.fld
        seed = (0.5, 0.5, 36.0)
        kwargs = dict(half_m=1.0, grade=1.0, reach_m=6.0)
        trees = {}
        frame.h = np.frombuffer(frame.h.tobytes(), dtype="<f4").reshape(frame.h.shape)
        frame.biome = np.frombuffer(frame.biome.tobytes(), dtype="u1").reshape(frame.biome.shape)
        original = _bank_water_standoff(trees, corr, [seed], **kwargs)
        short = _bank_water_standoff(trees, corr, [seed], **dict(kwargs, reach_m=1.0))
        self.assertLess(short.sum(), original.sum())
        # Replacing a bytes-backed raster or mutating a borrowed one must
        # read the new wet body, even when the same seed and cache are reused.
        wet = frame.h.copy()
        wet[16:21, 17:29] = 27.0
        frame.h = np.frombuffer(wet.tobytes(), dtype="<f4").reshape(wet.shape)
        expanded = _bank_water_standoff(trees, corr, [seed], **kwargs)
        self.assertGreater(expanded.sum(), original.sum())
        frame.h = wet
        np.testing.assert_array_equal(
            _bank_water_standoff(trees, corr, [seed], **kwargs), expanded)
        wet.fill(40.)
        np.testing.assert_array_equal(
            _bank_water_standoff(trees, corr, [seed], **kwargs), original)

    def test_terminal_retries_keep_live_mask_and_reprice_mutated_guide(self):
        corr = corridor()
        corr.guidance = np.zeros((corr.m, corr.m))
        retry = TerminalSearch()
        a, b = (corr.cell_world(4, j) for j in (1, 7))
        direct = corr.search(a, b)
        retry(corr, a, b)
        self.assertEqual(retry(corr, a, b), direct)

        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        blocked = (4, 4)
        corr.forbid[blocked] = True
        diverted = retry(corr, a, b)
        self.assertEqual(diverted, corr.search(a, b))
        self.assertNotEqual(diverted, direct)
        self.assertNotIn(corr.cell_world(*blocked), diverted)

        corr.forbid[blocked] = False
        corr.guidance[3:6, 3:6] = 100.0
        repriced = retry(corr, a, b)
        self.assertEqual(repriced, corr.search(a, b))
        self.assertNotEqual(repriced, diverted)
        self.assertTrue(all(corr.guidance[corr.cell_of(*xz)] == 0.0 for xz in repriced))
        self.assertIsNone(corr.last_terminal)

    def test_alternating_exact_retries_do_not_repeat_a_star_or_share_path_lists(self):
        corr = corridor()
        corr.guidance = np.zeros((corr.m, corr.m))
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        retry = TerminalSearch()
        a, b = (corr.cell_world(4, j) for j in (1, 7))
        direct = corr.search(a, b)
        retry(corr, a, b)  # The initial search uses the normal corridor path.
        first = retry(corr, a, b)
        first.clear()
        corr.forbid[4, 4] = True
        self.assertNotEqual(retry(corr, a, b), direct)
        corr.forbid[4, 4] = False
        with patch.object(route.heapq, "heappop", wraps=route.heapq.heappop) as pop:
            self.assertEqual(retry(corr, a, b), direct)
        pop.assert_not_called()
        self.assertIsNone(corr.last_terminal)

    def test_same_terminal_does_not_price_a_poisoned_unused_edge(self):
        corr = corridor()
        corr.guidance = np.zeros((corr.m, corr.m))
        retry = TerminalSearch()
        a = corr.cell_world(4, 1)
        b = corr.cell_world(4, 7)
        retry(corr, a, b)
        retry(corr, a, b)
        corr.guidance[:] = math.ldexp(1.0, 1020)
        self.assertEqual(retry(corr, a, a), [a])
        with self.assertRaises(OverflowError):
            retry(corr, a, b)

    def test_legacy_empty_bank_key_tracks_replacement_and_in_place_guidance(self):
        _physical, graph, bank = _native()
        corr = graph.corr
        original = empty_bank_key(graph, corr, bank, 8.0)
        corr.guidance = np.zeros((corr.m, corr.m))
        zero = empty_bank_key(graph, corr, bank, 8.0)
        self.assertIsNotNone(original)
        self.assertNotEqual(zero, original)
        corr.guidance[0, 0] = 3.0
        mutated = empty_bank_key(graph, corr, bank, 8.0)
        self.assertNotEqual(mutated, zero)
        corr.guidance = np.full((corr.m, corr.m), 4.0)
        self.assertNotEqual(empty_bank_key(graph, corr, bank, 8.0), mutated)
        corr.guidance = None
        self.assertEqual(empty_bank_key(graph, corr, bank, 8.0), original)

    def test_snapshot_owns_guidance_and_replacement_opts_out_of_fast_signature(self):
        _physical, graph, bank = _native()
        corr = graph.corr
        corr.guidance = np.zeros((corr.m, corr.m))
        owned = routing_snapshot(graph)
        initial = native_routing_signature(owned, bank, 8.0)
        self.assertIsNotNone(initial)
        self.assertIsNot(owned.corr.guidance, corr.guidance)
        corr.guidance[0, 0] = 7.0
        self.assertEqual(native_routing_signature(owned, bank, 8.0), initial)
        self.assertEqual(owned.corr.guidance[0, 0], 0.0)
        refreshed = routing_snapshot(graph)
        self.assertEqual(refreshed.corr.guidance[0, 0], 7.0)
        self.assertNotEqual(native_routing_signature(refreshed, bank, 8.0), initial)
        corr.guidance = np.full((corr.m, corr.m), 9.0)
        self.assertEqual(native_routing_signature(owned, bank, 8.0), initial)
        with self.assertRaises(ValueError):
            owned.corr.guidance[0, 0] = 7.0
        with self.assertRaises(ValueError):
            owned.corr.guidance.flags.writeable = True
        owned.corr.guidance = corr.guidance.copy()
        self.assertIsNone(native_routing_signature(owned, bank, 8.0))
        self.assertIs(routing_snapshot(owned), owned)
        # The same safe legacy path used by PhysicalFields remains content-bound.
        key = empty_bank_key(owned, owned.corr, bank, 8.0)
        owned.corr.guidance[0, 0] = 11.0
        self.assertNotEqual(empty_bank_key(owned, owned.corr, bank, 8.0), key)

    def test_complete_replay_tracks_mutable_guidance_in_fallback(self):
        physical, graph, bank = _native()
        graph.corr.guidance = np.zeros((graph.corr.m, graph.corr.m))
        cold_stats, warm_stats = {}, {}
        cold = list(physical._route_paths(graph, bank, cold_stats))
        warm = list(physical._route_paths(graph, bank, warm_stats))
        self.assertTrue(cold)
        self.assertTrue(_same_routes(cold, warm))
        self.assertGreater(cold_stats.get("route_queries", 0), 0)
        self.assertEqual(warm_stats.get("route_catalog_reuses"), 1)
        for replace in (False, True):
            if replace:
                graph.corr.guidance = np.full((graph.corr.m, graph.corr.m), 2.0)
            else:
                graph.corr.guidance[0, 0] = 100.0
            changed_stats, replay_stats = {}, {}
            changed = list(physical._route_paths(graph, bank, changed_stats))
            replay = list(physical._route_paths(graph, bank, replay_stats))
            self.assertGreater(changed_stats.get("route_queries", 0), 0)
            self.assertEqual(changed_stats.get("route_catalog_reuses", 0), 0)
            self.assertTrue(_same_routes(changed, replay))
            self.assertEqual(replay_stats.get("route_catalog_reuses"), 1)

    def test_owned_replay_keeps_fast_signature_then_replacement_falls_back(self):
        physical, graph, bank = _native()
        graph.corr.guidance = np.zeros((graph.corr.m, graph.corr.m))
        owned = routing_snapshot(graph)
        # No legacy grid hashing is needed for any unchanged owned yield/replay.
        with patch("crossing_search.empty_bank_key", side_effect=AssertionError(
                "unchanged owned routes must not hash coarse arrays")):
            cold = list(physical._route_paths(owned, bank, {}))
            stats = {}
            warm = list(physical._route_paths(owned, bank, stats))
            self.assertTrue(cold)
            self.assertTrue(_same_routes(cold, warm))
            self.assertEqual(stats.get("route_catalog_reuses"), 1)
            graph.corr.guidance[:] = 5.0
            source_mutation_stats = {}
            unchanged = list(physical._route_paths(owned, bank, source_mutation_stats))
            self.assertTrue(_same_routes(cold, unchanged))
            self.assertEqual(source_mutation_stats.get("route_catalog_reuses"), 1)
        owned.corr.guidance = graph.corr.guidance.copy()
        stats = {}
        changed = list(physical._route_paths(owned, bank, stats))
        self.assertTrue(changed)
        self.assertGreater(stats.get("route_queries", 0), 0)
        self.assertEqual(stats.get("route_catalog_reuses", 0), 0)
        owned.corr.guidance[0, 0] = 10.0
        stats = {}
        list(physical._route_paths(owned, bank, stats))
        self.assertGreater(stats.get("route_queries", 0), 0)
        self.assertEqual(stats.get("route_catalog_reuses", 0), 0)

    def test_crossing_routes_reuse_the_owned_graph_with_generator_keepouts(self):
        import geography
        import worldseed

        physical, fixture, bank = _native()
        with TemporaryDirectory() as tmp:
            loc = Path(tmp) / "locations.json"
            loc.write_text(json.dumps({"seed": worldseed.seed(), "locations": [
                {"name": "GeneratorSite", "x": 8., "z": 12., "exteriorRadius": 1.},
            ]}))
            graph = geography.RoadGraph(fixture.corr.fld, loc=loc)
        self.assertIsNotNone(graph._fixed_shore_masks)
        self.assertLess(np.count_nonzero(graph.ok), np.count_nonzero(fixture.ok))
        original = list(physical._route_paths_uncached(graph, bank, {}))
        self.assertTrue(original)
        owned = routing_snapshot(graph)
        with patch("crossing_search.empty_bank_key", side_effect=AssertionError(
                "a native location-derived crossing graph must not hash every handoff")):
            routed = list(physical._route_paths(owned, bank, {}))
        self.assertTrue(_same_routes(routed, original))
        np.testing.assert_array_equal(owned.ok, graph.ok)
        self.assertIs(graph._fixed_shore_masks[0], graph.ok)

    def test_guidance_assignment_rejects_costs_beyond_finite_path_range(self):
        for height in (40.0, 20.0):
            with self.subTest(height=height):
                corr = corridor(height)
                corr.forbid = np.ones((corr.m, corr.m), dtype=bool)
                corr.forbid[4, :] = False
                corr.water_forbidden[:] = False
                with self.assertRaises(OverflowError):
                    corr.guidance = np.full((corr.m, corr.m), math.ldexp(1.0, 1020))

    def test_mutated_guidance_cost_overflow_is_not_physical_unreachability(self):
        for height in (40.0, 20.0):
            with self.subTest(height=height):
                corr = corridor(height)
                corr.forbid = np.ones((corr.m, corr.m), dtype=bool)
                corr.forbid[4, :] = False
                corr.water_forbidden[:] = False
                corr.guidance = np.zeros((corr.m, corr.m))
                corr.guidance[:] = math.ldexp(1.0, 1020)
                with self.assertRaises(OverflowError):
                    corr._astar((4, 0), (4, corr.m - 1))


    def test_terminal_resnap_rechecks_mutated_unread_and_forbid_masks(self):
        corr = corridor()
        corr.forbid = np.zeros((corr.m, corr.m), dtype=bool)
        corr.forbid[2:5, 2:5] = True
        corr.forbid[3, 3] = False
        corr.unread = np.zeros_like(corr.forbid)
        start, goal = corr.cell_world(0, 0), corr.cell_world(3, 3)
        expected = corr.search(start, goal)
        moved = corr.last_terminal
        self.assertEqual(moved["end"], "goal")
        self.assertNotEqual(expected[-1], goal)

        retry = TerminalSearch()
        for _ in range(3):
            self.assertEqual(retry(corr, start, goal), expected)
            self.assertEqual(corr.last_terminal, moved)
        corr.unread[3, 4] = True
        with self.assertRaisesRegex(ValueError, "no route found"):
            retry(corr, start, goal)
        self.assertIsNone(corr.last_terminal)
        corr.unread[3, 4] = False
        self.assertEqual(retry(corr, start, goal), expected)
        corr.forbid[3, 4] = False
        self.assertEqual(retry(corr, start, goal)[-1], goal)
        self.assertIsNone(corr.last_terminal)


if __name__ == "__main__":
    unittest.main()
