"""Measured support choices survive publication and real native regeneration."""
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import shores as S
import shore_build as SB
import north_transport as NT
from test_native_profile_refit import native_segment


def geometry(kind="jetty", **changes):
    spec = dict(id="foundation-consumer", node="dock-stathub", kind=kind,
                root=[0., 0.], bearing=0., length_m=24., width_tiles=2,
                width_m=4., inner_width_m=S.WF.VESSELS[S.VESSEL]["hull_w"] + 1.5)
    spec.update(changes)
    return spec


def coast(*, deck_y=S.DECK_Y, dry_run=0., n=257):
    axis = np.arange(n, dtype=float) - n // 2
    z = np.broadcast_to(axis[:, None], (n, n))
    heights = np.maximum(20., deck_y - .8*np.maximum(z - dry_run, 0.)).astype(np.float32)
    field = S.W.Field("foundation-coast", 0., 0., n/2, 1., n,
                      heights, np.ones((n, n), np.uint8))
    fields = {field.id: field}
    return fields, S.GeneratedSurface(fields)


def site_on_coast(kind):
    fields, surface = coast()
    spec = geometry(kind, length_m=32.)
    bed = S.A.Bed.applied(lambda x, z: surface.at(x, z)[0], "constructed measured coast")
    prefab, pieces, verdict = S.select_foundation(spec, bed)
    bx, bz = S._boat_pose(spec["root"], spec["bearing"], spec["length_m"],
                          kind, spec["width_m"])
    spec.update(pile_prefab=prefab, structural=verdict,
                road_preview=dict(arrival_level_y=S.DECK_Y),
                boat=dict(prefab=S.VESSEL, x=bx, y=S.W.WATER_LEVEL, z=bz, yaw=0.))
    return spec, pieces, fields, surface


class ShoreFoundationConsumerTests(unittest.TestCase):
    def test_ferry_arrival_can_shift_along_pier_but_not_beyond_it(self):
        import shore_transport as transport
        site, _, fields, surface = site_on_coast("jetty")
        before = dict(site["boat"])
        along = before["z"]
        # Dry the inshore end of the reversed bow, leaving the next slot free.
        reversed_boat = transport._reverse_arrival(site, surface, [])
        self.assertIsNotNone(reversed_boat)
        hull = S.WF.measured_hulls(surface)[before["prefab"]]
        from accept.sections import harbours
        bow = min(harbours.footprint(hull, before["x"], along, 180.), key=lambda p: p[1])
        field = next(iter(fields.values()))
        field.heights[field.index(*bow)] = 32.
        surface = S.GeneratedSurface(fields)
        self.assertIsNone(transport._reverse_arrival(site, surface, []))
        arrival = transport._reverse_arrival(site, surface, [], offset=2.)
        self.assertIsNotNone(arrival)
        self.assertEqual(arrival["boat"]["z"], float(S.A.fmt(along + 2.)))
        self.assertEqual(site["boat"], before)
        short = dict(site, length_m=along + 3.)
        self.assertIsNone(transport._fairway_arrival(
            site, short, surface, [], lambda *_: self.fail("ran off the pier"),
            hull.radius_m, None))

    def test_construction_refuses_depth_clear_voyage_through_buildable_dock(self):
        source, _, fields, surface = site_on_coast("jetty")
        source.update(id="ferry-terminal-east", node="ferry-east")
        far = dict(source, id="ferry-terminal-eastisle", node="ferry-terminal-eastisle",
                   root=[36., 0.], boat=dict(source["boat"], x=source["boat"]["x"]+36.))
        pair = dict(id="ferry-east-isle", a=source["id"], b=far["id"],
                    sea_route=[[site["boat"]["x"], site["boat"]["z"]]
                               for site in (source, far)])
        plans = {site["id"]: SB.plan_site(site, surface) for site in (source, far)}
        depth_only = NT.measure_passage(pair, plans, fields, surface=surface)
        source["pair_requirement"] = dict(pair, status="measured", measurement=depth_only)

        with self.assertRaisesRegex(NT.PassageRefusal, "blocked swept hull by ferry-terminal"):
            SB.plan([source, far], fields, surface)

    def test_measured_voyage_to_wrong_harbour_does_not_admit_named_ferry(self):
        source, _, fields, surface = site_on_coast("jetty")
        source.update(id="ferry-terminal-east", node="ferry-east")
        far = dict(source, id="ferry-terminal-eastisle", node="ferry-terminal-eastisle",
                   root=[36., 0.], boat=dict(source["boat"], x=source["boat"]["x"]+36.))
        wrong = dict(far, id="harbour-vestvik", node="harbour-vestvik")
        sites = [source, far, wrong]
        plans = {site["id"]: SB.plan_site(site, surface) for site in sites}
        for destination in (far, wrong):
            pair = dict(id="ferry-east-isle", a=source["id"], b=destination["id"],
                        sea_route=[[site["boat"]["x"], site["boat"]["z"]]
                                   for site in (source, destination)])
            proof = NT.measure_passage(pair, plans, fields, surface=surface)
            source["pair_requirement"] = dict(pair, status="measured", measurement=proof)
            if destination is far:
                S.require_pairs(sites)
            else:
                with self.assertRaisesRegex(SystemExit, "paired dock\\+boat transport"):
                    S.require_pairs(sites)

    def test_reloaded_voyage_must_match_the_measured_route_and_boats(self):
        source, _, fields, surface = site_on_coast("jetty")
        source.update(id="ferry-terminal-east", node="ferry-east")
        far = dict(source, id="ferry-terminal-eastisle", node="ferry-terminal-eastisle",
                   root=[36., 0.], boat=dict(source["boat"], x=source["boat"]["x"]+36.))
        plans = {site["id"]: SB.plan_site(site, surface) for site in (source, far)}
        route = [[site["boat"]["x"], site["boat"]["z"]] for site in (source, far)]
        pair = dict(S.FERRY_REQUIREMENT, sea_route=route)
        proof = NT.measure_passage(pair, plans, fields, surface=surface)
        source["pair_requirement"] = dict(pair, status="measured", measurement=proof)
        S.require_pairs(yaml.safe_load(yaml.safe_dump([source, far])))

        for stale in ("route", "boat", "receipt"):
            with self.subTest(stale=stale):
                current_pair, current_far = dict(source["pair_requirement"]), dict(far)
                if stale == "route":
                    current_pair["sea_route"] = [route[0], [18., route[0][1]+2.], route[-1]]
                elif stale == "boat":
                    current_far["boat"] = dict(far["boat"], x=far["boat"]["x"]+1.)
                else:
                    current_pair["measurement"] = dict(proof, b="harbour-vestvik")
                with self.assertRaisesRegex(SystemExit, "paired dock\\+boat transport"):
                    S.require_pairs([dict(source, pair_requirement=current_pair), current_far])

    def test_shallow_choice_preserves_original_timber_commands(self):
        spec = geometry()
        bed = S.A.Bed.applied(lambda x, z: 28., "ordinary shallow applied bed")
        prefab, pieces, verdict = S.select_foundation(spec, bed)
        original = S.emitted_pieces(S.A.jetty(spec["root"], spec["bearing"],
            spec["length_m"], S.DECK_Y, bed, width_tiles=2, name=spec["id"]))
        self.assertEqual(prefab, "wood_pole_log_4")
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual([S.A.command(p) for p in pieces],
                         [S.A.command(p) for p in original])

    def test_deep_choice_uses_stone_without_moving_deck_or_rails(self):
        spec = geometry(bearing=37.)
        bed = S.A.Bed.applied(lambda x, z: 20., "deep applied bed")
        timber = S.waterfront_pieces(dict(spec, pile_prefab="wood_pole_log_4"), bed)
        failed = S.A.verify(timber, bed, note="unchanged timber")
        self.assertFalse(failed["ok"], failed)
        self.assertTrue(any(f["min_support"] == 10. and f["needed"] == 20.
                            for f in failed["failures"]), failed)
        prefab, pieces, verdict = S.select_foundation(spec, bed)
        self.assertEqual(prefab, "stone_pillar")
        self.assertTrue(verdict["ok"], verdict)
        non_piles = lambda rows: [S.A.command(p) for p in rows if not p.role.endswith("/pile")]
        self.assertEqual(non_piles(pieces), non_piles(timber))
        self.assertTrue(all(p.yaw == 37. for p in pieces if p.prefab == "stone_pillar"))

    def test_deep_jetty_tries_iron_without_moving_the_deck(self):
        spec = geometry(bearing=335., length_m=12.)
        bed = S.A.Bed.applied(lambda x, z: 16., "deep applied bed")
        originals = [S.waterfront_pieces(dict(spec, pile_prefab=prefab), bed)
                     for prefab in ("wood_pole_log_4", "stone_pillar")]
        for original in originals:
            self.assertFalse(S.A.verify(original, bed)["ok"])

        prefab, pieces, verdict = S.select_foundation(spec, bed)
        self.assertEqual(prefab, "woodiron_pole")
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(verdict["safety_factor"], 2.)
        self.assertEqual(verdict["no_in_water_violations"], [])
        piles = [p for p in pieces if p.role.endswith("/pile")]
        self.assertTrue(any(p.on_terrain for p in piles))
        self.assertTrue(all(p.prefab == prefab and p.support >= 40. for p in piles))
        self.assertEqual(
            [S.A.command(p) for p in pieces if not p.role.endswith("/pile")],
            [S.A.command(p) for p in originals[0] if not p.role.endswith("/pile")])

        recorded = yaml.safe_load(yaml.safe_dump(dict(spec, pile_prefab=prefab)))
        self.assertEqual([S.A.command(p) for p in S.waterfront_pieces(recorded, bed)],
                         [S.A.command(p) for p in pieces])

    def test_all_designs_refuse_with_ordered_numeric_support_evidence(self):
        bed = S.A.Bed.applied(lambda x, z: -25., "too deep for every measured foundation")
        with self.assertRaises(S.FoundationRefusal) as caught:
            S.select_foundation(geometry(), bed)
        attempts = caught.exception.attempts
        self.assertEqual([a["pile_prefab"] for a in attempts], list(S.A.JETTY_PILE_PREFABS))
        for attempt in attempts:
            self.assertTrue(attempt["failures"], attempt)
            self.assertEqual(attempt["safety_factor"], 2.)
            self.assertTrue(all(f["support"] < f["needed"] for f in attempt["failures"]))

    def test_persisted_choice_is_binding_and_still_requires_actual_support(self):
        shallow = S.A.Bed.applied(lambda x, z: 28., "shallow applied bed")
        chosen, pieces, verdict = S.select_foundation(geometry(pile_prefab="stone_pillar"), shallow)
        self.assertEqual(chosen, "stone_pillar")
        self.assertTrue(verdict["ok"], verdict)
        self.assertTrue(any(p.prefab == "stone_pillar" for p in pieces))
        deep = S.A.Bed.applied(lambda x, z: 20., "deep applied bed")
        with self.assertRaises(S.FoundationRefusal) as caught:
            S.select_foundation(geometry(pile_prefab="wood_pole_log_4"), deep)
        self.assertEqual([a["pile_prefab"] for a in caught.exception.attempts], ["wood_pole_log_4"])

    def test_yaml_selected_jetty_and_slip_emit_same_verified_stone_design(self):
        for kind in ("jetty", "slip"):
            with self.subTest(kind=kind):
                site, pieces, fields, surface = site_on_coast(kind)
                self.assertEqual(site["pile_prefab"], "stone_pillar")
                restored = yaml.safe_load(yaml.safe_dump(site))
                model = SB.plan_site(restored, surface)
                self.assertEqual(model["pile_prefab"], "stone_pillar")
                self.assertTrue(model["boat_clearance"]["ok"], model["boat_clearance"])
                dock = model["ops"][0]
                self.assertEqual(dock["meta"]["pile_prefab"], "stone_pillar")
                self.assertTrue(dock["meta"]["structural_verdict"]["ok"])
                self.assertEqual(dock["wire"], [S.A.command(p) for p in pieces])
                self.assertEqual(model["pieces"], NT._piece_rows(dock["wire"]))
                self.assertTrue(any(p["prefab"] == "stone_pillar" for p in model["pieces"]))
                self.assertFalse(any(op["op"] == "terrain_write" for op in model["ops"]))

    def test_published_datum_controls_the_road_and_rebuilt_dock(self):
        level_y = S.W.WATER_LEVEL + S.route.ROAD_FREEBOARD_M
        _, surface = coast(deck_y=level_y, dry_run=4.)
        site = geometry(length_m=32., island="coast", patch="foundation-coast",
                        measurement_patch="foundation-coast", why="measured",
                        arrive_bearing_deg=180.,
                        road_preview=dict(arrival_level_y=level_y))
        bed = S.A.Bed.applied(lambda x, z: surface.at(x, z)[0], "measured coast")
        site["pile_prefab"], _, _ = S.select_foundation(site, bed, level_y=level_y)
        bx, bz = S._boat_pose(site["root"], site["bearing"], site["length_m"],
                             site["kind"], site["width_m"])
        site["boat"] = dict(prefab=S.VESSEL, x=bx, y=S.W.WATER_LEVEL, z=bz, yaw=0.)
        selected = yaml.safe_load(yaml.safe_dump(site))
        road = S.road_nodes([selected])[site["node"]]
        self.assertEqual(road["level_y"], level_y)
        model = SB.plan_site(selected, surface)
        self.assertTrue(model["boat_clearance"]["ok"])
        self.assertEqual(model["ops"][0]["params"]["anchor"]["y"], level_y)
        floor_top = S.A.facts()["wood_floor"].hi[1]
        floors = [row for row in model["pieces"] if row["prefab"] == "wood_floor"]
        self.assertTrue(floors)
        for row in floors:
            self.assertAlmostEqual(row["pos"][1] + floor_top, level_y, places=3)

    def test_native_shore_requires_a_supported_class_appropriate_datum(self):
        import ribbon
        from road_requirements import ground_grade_refusal, measure_ground_grade
        from shore_rays import ShoreRays
        from shore_road_preview import NativeShorePreview
        from test_native_shore_preview import SOURCE_ID, TERMINAL_ID

        floor = S.W.WATER_LEVEL + S.route.ROAD_FREEBOARD_M
        requirement = dict(id="measured-dry-floor", anchor=SOURCE_ID,
                           node=TERMINAL_ID, kind="jetty", cls="spur", width_tiles=2)

        def graph(field, cls):
            corridor = S.route.Corridor(field, cell_m=4., grade_max=S.route.GRADE[cls])
            return S.geography.RoadGraph(field, cls=cls,
                forbid=np.zeros((corridor.m, corridor.m), dtype=bool))

        aims = ShoreRays.aims

        def fixed_contact(ray, length, need):
            return [row for row in aims(ray, length, need) if row[1] == 0] if length == 32 else []

        root = (0., 0.)
        def solve(ground_level, *, source_datum=None):
            fields, surface = coast(deck_y=ground_level, dry_run=4., n=1537)
            field_id, = fields
            source = dict(xz=(0., -100.), patch=field_id, island="numeric")
            if source_datum is not None:
                source["level_y"] = source_datum
            preview = NativeShorePreview(native_writer=True)
            kernel = preview._prepare()
            kernel.writer_patches = lambda _f, zones: {
                f"z_{x}_{z}": ribbon._flat_patch(x, z, lambda a, b: surface.at(a, b)[0])
                for x, z in zones}
            kernel.writer_keepouts = lambda zones: []
            # Isolate one actual contact, not its route, emitted terrain or berth.
            with (patch.object(S, "_shore_candidates", return_value=([root], None)),
                  patch.object(ShoreRays, "aims", fixed_contact)):
                return S.solve_site(requirement, {SOURCE_ID: source}, fields,
                                    native_preview=preview, graph_factory=graph)

        selected = solve(floor)
        record = selected["road_preview"]["native_approach"]
        self.assertIsNone(ground_grade_refusal(measure_ground_grade(record), "spur"))
        self.assertEqual(S.road_nodes([selected])[TERMINAL_ID]["level_y"], floor)
        self.assertTrue(selected["structural"]["ok"])
        self.assertTrue(selected["boat_clearance"]["ok"])
        self.assertEqual(selected["root"], list(root))
        with self.assertRaisesRegex(S.ShoreSearchRefusal, r"emitted ground grade .* > 12%"):
            solve(S.DECK_Y, source_datum=floor)
        # The 31 m coast refuses the old 30.6 m dock at its measured
        # first step. A higher, already owned source is not a reason to
        # rule out the same legal 31 m dock at the other end.
        owned_y = floor + .125
        selected = solve(floor, source_datum=owned_y)
        record = selected["road_preview"]["native_approach"]
        self.assertEqual(record["profile_y"][0], owned_y)
        self.assertIsNone(ground_grade_refusal(measure_ground_grade(record), "spur"))
        self.assertEqual(S.road_nodes([selected])[TERMINAL_ID]["level_y"], floor)
        self.assertTrue(selected["structural"]["ok"])
        self.assertTrue(selected["boat_clearance"]["ok"])

    def test_load_refuses_an_overgrade_or_unbound_waterfront_publication(self):
        # The old native Temple preview's 25% track was marked accepted
        # despite being a trunk. Do not trust its claimed class or summary.
        east = next(r for r in S.REQUIREMENTS if r["node"] == "ferry-east")
        requirements = [*S.REQUIREMENTS, dict(east, node=S.FERRY_REQUIREMENT["b"],
                                              id=S.FERRY_REQUIREMENT["b"])]
        sites = [
            dict(requirement, rail_from="wood_pole", rail_post_prefabs=["wood_pole"],
                 road_preview=dict(arrival_level_y=S.DECK_Y,
                     native_approach=native_segment([[0., 0.], [2., 0.]],
                                                    profile=[30.6, 30.7])))
            for requirement in requirements
        ]
        source = next(s for s in sites if s["id"] == east["id"])
        destination = sites[-1]
        route = [[0., 0.], [2., 0.]]
        for site, (x, z) in zip((source, destination), route):
            site["boat"] = dict(prefab=S.VESSEL, x=x, z=z)
        source["pair_requirement"] = dict(S.FERRY_REQUIREMENT, status="measured",
            sea_route=route, measurement=dict(S.FERRY_REQUIREMENT, vessel=S.VESSEL,
                waypoints=[route[0], *route, route[-1]]))
        temple = next(s for s in sites if s["node"] == "harbour-south")
        temple["cls"] = "spur"
        road = temple["road_preview"]["native_approach"]
        road["profile_y"] = [30.6, 31.1]
        with TemporaryDirectory() as scratch:
            field = Path(scratch) / "field.bin"
            field.write_bytes(b"only field identity is used by the loader")
            publication = Path(scratch) / "waterfront.yaml"
            doc = dict(schema_version=1, seed=S.worldseed.seed(), world=S.worldseed.world(),
                       derived_by="roads.shores.solve_site", field=str(field),
                       field_sha256=sha256(field.read_bytes()).hexdigest(),
                       semantic_anchors=S._semantic_anchors({}), sites=sites)
            with (patch.object(S, "publication_path", return_value=publication),
                  patch.object(S.F, "require_seed"), patch.object(S, "semantic_nodes", return_value={}),
                  patch.object(S, "_PREPARED_SCOPE", None), patch.object(S, "_PREPARED_SITES", ())):
                publication.write_text(yaml.safe_dump(doc))
                with self.assertRaisesRegex(SystemExit, r"harbour-temple-south: emitted ground grade 25% > 11%"):
                    S.load()
                temple["cls"] = "trunk"
                road["profile_y"] = [30.6, 30.7]
                publication.write_text(yaml.safe_dump(doc))
                self.assertEqual(len(S.load()), len(requirements))
                road.pop("native_profile_model")
                publication.write_text(yaml.safe_dump(doc))
                with self.assertRaisesRegex(SystemExit,
                        r"harbour-temple-south: segment has no complete native_profile_model"):
                    S.load()

    def test_supported_stone_cannot_accept_a_boat_inside_its_pier(self):
        site, pieces, fields, surface = site_on_coast("jetty")
        site["boat"].update(x=0., z=16.)
        with self.assertRaisesRegex(SystemExit, "obstructs its measured hull"):
            SB.plan_site(site, surface)

    def test_north_terminal_rebuild_honors_yaml_selected_foundation(self):
        fields, surface = coast()
        seed, world = S.worldseed.seed(), S.worldseed.world()
        terminals = {
            "north-dock-test": dict(xz=[0., 0.], sea_xz=[0., 24.],
                segment_id="test-road", final_departure=False, vessel=S.VESSEL),
            "north-dock-final": dict(xz=[60., 0.], sea_xz=[60., 24.],
                segment_id="final-road", final_departure=True),
        }
        itinerary = dict(schema_version=1, seed=seed, world=world, provisional=False,
            nodes={"a": {"xz": [0., -8.]}, "b": {"xz": [0., 0.]},
                   "c": {"xz": [60., -8.]}, "d": {"xz": [60., 0.]}},
            road_edges=[dict(id="test-road", a="a", b="b"),
                        dict(id="final-road", a="c", b="d")],
            terminals=terminals, final_departure="north-dock-final",
            transport=[dict(id="test-passage", a="north-dock-test", b="north-dock-final",
                            sea_route=[[0., 24.], [60., 24.]])])
        scoped = NT.ScopedFields(fields, seed, source="constructed measured coast")
        model = NT.plan_terminal(itinerary, "north-dock-test", scoped, surface=surface)
        self.assertEqual(model["pile_prefab"], "stone_pillar")
        terminals["north-dock-test"]["pile_prefab"] = model["pile_prefab"]
        restored = yaml.safe_load(yaml.safe_dump(itinerary))
        rebuilt = NT.plan_terminal(restored, "north-dock-test", scoped, surface=surface)
        self.assertEqual(rebuilt["ops"][0]["wire"], model["ops"][0]["wire"])
        self.assertEqual(rebuilt["pieces"], model["pieces"])
        self.assertEqual(rebuilt["ops"][0]["meta"]["pile_prefab"], "stone_pillar")
        self.assertTrue(rebuilt["boat_clearance"]["ok"], rebuilt["boat_clearance"])
        self.assertFalse(any(op["op"] == "terrain_write" for op in rebuilt["ops"]))


if __name__ == "__main__":
    unittest.main()
