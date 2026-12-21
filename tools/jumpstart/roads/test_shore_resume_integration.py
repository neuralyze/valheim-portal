"""Physical search callbacks and actual file-content checkpoint invalidation."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import poi
import route
import ribbon
import shores as S
from shore_basis import checkpoint_basis
from shore_progress import ShoreProgress
from test_native_profile_refit import native_segment


class ResumeIntegrationTests(unittest.TestCase):
    def test_checkpoint_binds_but_does_not_embed_bridge_terrain(self):
        with tempfile.TemporaryDirectory() as temporary, patch('sys.argv', ['shore-search']):
            root = Path(temporary)
            heights = [32.5]
            nodes = {'bank': {'xz': (1., 2.), 'measured': {'heights': heights}}}

            def basis():
                return checkpoint_basis(root/'field.bin', {'sha256': 'fixed'}, nodes,
                                        [dict(id='dock', node='dock', anchor='bank')])

            small = root/'small.json'
            ShoreProgress(small, basis()).complete_requirement('dock', {'id': 'dock'})
            heights.extend([32.5] * 10000)
            path = root/'progress.json'
            ShoreProgress(path, basis()).complete_requirement('dock', {'id': 'dock'})
            self.assertLessEqual(path.stat().st_size, small.stat().st_size + 100)
            self.assertIn('dock', ShoreProgress(path, basis()).load_completed())
            heights[-1] += .01
            self.assertEqual(ShoreProgress(path, basis()).load_completed(), {})

    def test_changed_resolved_location_dump_invalidates_completed_geometry(self):
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary)
            dump = root / 'resolved-location.json'
            dump.write_text(json.dumps({'locations': [{'prefab': 'ruin', 'reach': 8}]}))
            requirements = [dict(id='dock', node='dock', anchor='anchor')]
            with patch.object(poi, 'location_dump', return_value=dump), patch('sys.argv', ['shore-search']):
                before = checkpoint_basis(root/'field.bin', {'sha256': 'unchanged-field'}, {}, requirements)
                progress = ShoreProgress(root/'progress.json', before)
                progress.complete_requirement('dock', {'id': 'dock', 'accepted': True})
                dump.write_text(json.dumps({'locations': [{'prefab': 'ruin', 'reach': 80}]}))
                after = checkpoint_basis(root/'field.bin', {'sha256': 'unchanged-field'}, {}, requirements)
                resumed = ShoreProgress(root/'progress.json', after)
            self.assertEqual(resumed.load_completed(), {})

    def test_changed_pad_datum_or_effective_ground_invalidates_completed_geometry(self):
        for change in ("datum", "effective_ground"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                rects = [("dock", 0., 0., 4., 4.)]
                info = {"dock": {"pad_y": 30.6, "levelled": change != "datum"}}
                pads = ribbon.PadKeepOut(
                    rects, [], by_id=info,
                    levelled={} if change == "datum" else {(0, 0): "dock"})
                requirements = [dict(id="dock", node="dock", anchor="anchor")]
                with patch("sys.argv", ["shore-search"]):
                    before = checkpoint_basis(
                        root/"field.bin", {"sha256": "unchanged-field"}, {},
                        requirements, pad_keepouts=pads)
                    path = root/"progress.json"
                    progress = ShoreProgress(path, before)
                    accepted = {"id": "dock", "accepted": True}
                    progress.complete_requirement("dock", accepted)
                    self.assertEqual(ShoreProgress(path, before).load_completed(),
                                     {"dock": accepted})
                    if change == "datum":
                        self.assertEqual(pads.finished_y(0., 0.), 30.6)
                        pads.by_id["dock"]["pad_y"] = 34.
                        self.assertEqual(pads.finished_y(0., 0.), 34.)
                    else:
                        self.assertEqual(pads.contains(0., 0.), "dock")
                        pads.levelled = {(1, 0): "dock"}
                        self.assertIsNone(pads.contains(0., 0.))
                    after = checkpoint_basis(
                        root/"field.bin", {"sha256": "unchanged-field"}, {},
                        requirements, pad_keepouts=pads)
                    self.assertEqual(ShoreProgress(path, after).load_completed(), {})

    def test_changed_pad_routing_role_invalidates_completed_geometry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            claim = dict(site_id="neighbour", name="neighbour",
                         role="site_pad", x=12., z=0., hw=1., hd=2.,
                         datum_y=30.6)
            requirements = [dict(id="dock", node="dock", anchor="anchor")]
            with patch("sys.argv", ["shore-search"]):
                before = checkpoint_basis(
                    root/"field.bin", {"sha256": "unchanged-field"}, {},
                    requirements, pad_keepouts=ribbon.pad_keepouts_from_chain(
                        [], [], planned=[claim]))
                path = root/"progress.json"
                progress = ShoreProgress(path, before)
                progress.complete_requirement("dock", {"id": "dock"})
                # The same rectangle now precedes roads and reserves an
                # installation batter margin. Its old landing cannot be reused.
                claim["role"] = "installation_pad"
                after = checkpoint_basis(
                    root/"field.bin", {"sha256": "unchanged-field"}, {},
                    requirements, pad_keepouts=ribbon.pad_keepouts_from_chain(
                        [], [], planned=[claim]))
            self.assertEqual(ShoreProgress(path, after).load_completed(), {})

    def test_changed_observed_body_invalidates_completed_shore(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            requirements = [dict(id="dock", node="dock", anchor="anchor")]
            body = poi.Poi("observed-rock", 80., 40., 30.2, 0., True, 1)
            with patch("sys.argv", ["shore-search"]):
                before = checkpoint_basis(
                    root/"field.bin", {"sha256": "unchanged-field"}, {},
                    requirements, known_pois=[body])
                path = root/"progress.json"
                progress = ShoreProgress(path, before)
                accepted = {"id": "dock"}
                progress.complete_requirement("dock", accepted)
                self.assertEqual(ShoreProgress(path, before).load_completed(),
                                 {"dock": accepted})
                body.x, body.z = 3., 1.
                after = checkpoint_basis(
                    root/"field.bin", {"sha256": "unchanged-field"}, {},
                    requirements, known_pois=[body])
            self.assertEqual(ShoreProgress(path, after).load_completed(), {})

    def test_ferry_resume_skips_refused_native_contact_not_interrupted_contact(self):
        from shore_road_preview import NativeShorePreview

        class ReviewDue(BaseException):
            pass

        half = 800.5
        axis = -half + 0.5 + np.arange(1601)
        z = np.broadcast_to(axis[:, None], (1601, 1601))
        heights = np.where(z <= 0, S.DECK_Y,
                           np.maximum(25., S.DECK_Y - z * .8)).astype(np.float32)
        field = S.W.Field("shore-trunk-primary", 0, 0, half, 1, 1601, heights,
                          np.ones((1601, 1601), dtype=np.uint8))
        fields = {field.id: field}
        nodes = {"anchor": dict(xz=(0., -40.), patch=field.id, island="spawn")}
        req = dict(id="ferry-terminal-eastisle", node="ferry-terminal-eastisle",
                   anchor="anchor", kind="jetty", cls="spur", width_tiles=2, survey_patch=field.id)
        heights_field = S.F.Field(field.id, field.cx, field.cz, field.half,
                                  field.step, field.n, field.heights, field.biomes)
        corridor = route.Corridor(heights_field, cell_m=4., grade_max=route.GRADE["spur"])
        graph = S.geography.RoadGraph(heights_field, cls="spur",
                                      forbid=np.zeros((corridor.m, corridor.m), dtype=bool))
        basis = {"requirement_ids": ["ferry-east-isle"],
                 "immutable_writer_patches_sha256": "a" * 64}
        calls = []

        def native(**query):
            calls.append((query["root"], query["bearing"], query["level_y"]))
            if len(calls) > 1:
                raise ReviewDue
            return None

        with (tempfile.TemporaryDirectory() as temporary,
              contextlib.redirect_stdout(io.StringIO()),
              patch.object(S, "_shore_candidates", return_value=([(0., -4.)], None)),
              patch.object(NativeShorePreview, "_evaluate", side_effect=native)):
            checkpoint = Path(temporary) / "pair.json"
            args = dict(graph_factory=lambda field, cls: graph,
                        native_preview=NativeShorePreview(native_writer=True))
            first_scope = [["ferry-source", "isle"], [10., 20.], 45., 60.]
            for scope in (first_scope, first_scope, [*first_scope[:-1], 64.]):
                with self.assertRaises(ReviewDue):
                    S.solve_site(req, nodes, fields, **args, resume_scope=scope,
                                 progress=ShoreProgress(checkpoint, basis))
        refused, interrupted, replayed, other_source = calls
        self.assertNotEqual(refused, interrupted)
        self.assertEqual(replayed, interrupted)
        self.assertEqual(other_source, refused)

    def test_source_context_is_restored_after_nested_candidate_refusal(self):
        half = 800.5
        axis = -half + 0.5 + np.arange(1601)
        z = np.broadcast_to(axis[:, None], (1601, 1601))
        # Keep the constructed wooden jetty supportable so this case reaches
        # its nested callback instead of exhausting an invalid deep-bed fixture.
        heights = np.where(z <= 0, S.DECK_Y,
                           np.maximum(25., S.DECK_Y-z*.8)).astype(np.float32)
        field = S.W.Field('shore-trunk-primary', 0, 0, half, 1, 1601, heights,
                          np.ones((1601, 1601), dtype=np.uint8))
        fields = {field.id: field, 'trunk-primary': field}
        nodes = {'stathub': dict(xz=(0., -40.), patch='trunk-primary', island='spawn')}
        requirement = next(r for r in S.REQUIREMENTS if r['id'] == 'dock-stationhub')
        make_road_graph = S.geography.RoadGraph
        def graph(field, cls):
            corridor = route.Corridor(field, cell_m=4., grade_max=route.GRADE[cls])
            return make_road_graph(field, cls=cls,
                forbid=np.zeros((corridor.m, corridor.m), dtype=bool))
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            path = Path(temporary)/'progress.json'
            progress = ShoreProgress(path, {'requirement_ids': [requirement['id']]},
                                     interval_seconds=1e-9)
            attempts = 0
            def accept(candidate):
                nonlocal attempts
                if candidate['length_m'] < 60:
                    return False
                attempts += 1
                if attempts == 1:
                    # The far-end search changes shared progress, then refuses.
                    progress(dict(requirement_id='far-end', root_index=999,
                                  root_total=999, length=94, bearing=180))
                    return False
                event = json.loads(path.read_text())['progress']['event']
                self.assertEqual(event['requirement_id'], requirement['id'])
                self.assertNotEqual(event['root_index'], 999)
                self.assertEqual(event['length'], candidate['length_m'])
                self.assertEqual(event['bearing'], candidate['bearing'])
                return True
            result = S.solve_site(requirement, nodes, fields, graph_factory=graph,
                                  accept=accept, progress=progress)
            self.assertTrue(result['structural']['ok'])
            self.assertGreaterEqual(attempts, 2)

        class Interrupted(BaseException):
            pass

        class Boundary(ShoreProgress):
            def __call__(self, event):
                super().__call__(event)
                if event.get("root_index") == 2 and event.get("phase") == "search":
                    self({"phase": "failed"})
                    raise Interrupted

        # The first root exhausts its rays before reaching water. The second
        # is the real supported site selected above, interrupted before work.
        accepted = tuple(result["root"])
        roots = [(accepted[0], -120.), accepted]
        basis = {"requirement_ids": [requirement["id"]],
                 "immutable_writer_patches_sha256": "a" * 64}
        with (tempfile.TemporaryDirectory() as temporary,
              contextlib.redirect_stdout(io.StringIO()),
              patch.object(S, "_shore_candidates", return_value=(roots, None))):
            checkpoint = Path(temporary) / "roots.json"
            args = dict(graph_factory=graph, resume_scope=["fixed-measured-test"])
            def first_run(site):
                self.assertEqual(tuple(site["root"]), roots[0])
                return False
            with self.assertRaises(Interrupted):
                S.solve_site(requirement, nodes, fields, **args, accept=first_run,
                             progress=Boundary(checkpoint, basis))

            seen = []
            def accept_second(site):
                seen.append(tuple(site["root"]))
                return seen[-1] == roots[1]
            result = S.solve_site(requirement, nodes, fields, **args,
                                  accept=accept_second,
                                  progress=ShoreProgress(checkpoint, basis))
            self.assertEqual(seen, [roots[1]])
            self.assertTrue(result["structural"]["ok"])
            self.assertEqual(ShoreProgress(checkpoint, basis).load_completed(), {})

        # The authoritative reducer must propagate the same immutable scope
        # for a non-ferry requirement. Interrupt after the exhausted root,
        # then prove it is never visited again on the same basis.
        from shore_connectivity import CompleteLand
        from shore_road_preview import NativeShorePreview
        import shore_transport

        complete = CompleteLand(field, 750.)
        with (tempfile.TemporaryDirectory() as temporary,
              contextlib.redirect_stdout(io.StringIO()),
              patch.object(S, "REQUIREMENTS", [requirement]),
              patch.object(S.geography, "RoadGraph", side_effect=graph),
              patch.object(S, "_shore_candidates", return_value=(roots, None)),
              patch.object(shore_transport, "solve_pair", side_effect=Interrupted)):
            checkpoint = Path(temporary) / "ordinary.json"
            args = dict(complete=complete, ferry_search=[],
                        native_preview=NativeShorePreview())
            with self.assertRaises(Interrupted):
                S.derive(nodes, fields, **args, progress=Boundary(checkpoint, basis))
            self.assertEqual(ShoreProgress(checkpoint, basis).load_completed(), {})

            class Resumed(ShoreProgress):
                def __call__(self, event):
                    self_test.assertNotEqual(event.get("root_index"), 1)
                    super().__call__(event)

            self_test = self
            resumed = Resumed(checkpoint, basis)
            with self.assertRaises(Interrupted):  # The unrelated ferry starts after the dock.
                S.derive(nodes, fields, **args, progress=resumed)
            self.assertEqual(tuple(resumed.load_completed()[requirement["id"]]["root"]), roots[1])

    def test_completed_sites_recheck_native_profile_and_emitted_grade(self):
        ordinary = [r for r in S.REQUIREMENTS if r["node"] != "ferry-east"]
        ferry = next(r for r in S.REQUIREMENTS if r["node"] == "ferry-east")
        ends = [ferry, dict(ferry, id=S.FERRY_REQUIREMENT["b"],
                            node=S.FERRY_REQUIREMENT["b"])]
        requirements = ordinary + ends
        basis = {"requirement_ids": [r["id"] for r in ordinary] + ["ferry-east-isle"]}
        cases = [(None, None)] + [(site_id, error)
            for site_id in (ordinary[0]["id"], ends[1]["id"])
            for error in ("overgrade", "stale")]
        for affected, flaw in cases:
            with (self.subTest(affected=affected, flaw=flaw),
                  tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO())):
                path = Path(temporary) / "shore.json"
                progress = ShoreProgress(path, basis)
                sites = []
                for i, requirement in enumerate(requirements):
                    x = i * 50.
                    datum = 30.6
                    road = native_segment([[x, -8.], [x, -6.], [x, 0.]],
                                          profile=[datum + .1, datum, datum])
                    if requirement["id"] == affected:
                        road["profile_y"][0] = datum + (.5 if flaw == "overgrade" else .05)
                    sites.append(dict(id=requirement["id"], node=requirement["node"],
                                      structural={"ok": True},
                                      occupied_bounds=[x, x + 8., 0., 15.],
                                      road_preview=dict(arrival_level_y=datum, native_approach=road)))
                route = [[0., 0.], [50., 0.]]
                for site, (x, z) in zip(sites[-2:], route):
                    site["boat"] = dict(prefab=S.VESSEL, x=x, z=z)
                sites[-2]["pair_requirement"] = dict(S.FERRY_REQUIREMENT, status="measured",
                    sea_route=route, measurement=dict(S.FERRY_REQUIREMENT, vessel=S.VESSEL,
                        waypoints=[route[0], *route, route[-1]]))
                for site in sites[:-2]:
                    progress.complete_requirement(site["id"], site)
                progress.complete_requirement("ferry-east-isle", sites[-2:])

                def resume():
                    return S.derive({}, {}, ferry_search=None, complete=None,
                                    progress=ShoreProgress(path, basis))

                if flaw is None:
                    self.assertEqual(resume(), sites)
                else:
                    why = ("emitted ground grade 25%" if flaw == "overgrade" else
                           "native profile model geometry/profile/ownership binding mismatch")
                    with self.assertRaisesRegex(SystemExit, rf"{affected}: {why}"):
                        resume()


if __name__ == '__main__':
    unittest.main()
