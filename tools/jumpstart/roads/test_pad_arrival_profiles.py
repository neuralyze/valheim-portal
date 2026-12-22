"""A locally reachable pad must also be reachable along the incoming road."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parent),
               str(Path(__file__).resolve().parents[1])]
import network as N
import ribbon as R


class PadArrivalProfileTests(unittest.TestCase):
    def test_setback_reaches_past_spur_but_not_shared_or_bridge_terrain(self):
        road = {"from": "west", "to": "east", "nodes": [(i, 0) for i in range(50)],
                "is_bridge": [i == 43 for i in range(50)]}
        with patch.dict(N._NODE_ANCHORS, {"west": (0, 0)}, clear=True):
            self.assertEqual(list(N._pad_setback_cuts(road, "a", 2, 0)), [1, 2])
            self.assertEqual(list(N._pad_setback_cuts(road, "b", 2, 1)), [2, 3, 4, 5, 6])
        with patch.dict(N._NODE_ANCHORS, clear=True):
            self.assertEqual(max(N._pad_setback_cuts(road, "a", 2, 0)), 30)

    def setUp(self):
        n = 128
        axis = np.arange(n, dtype=float) - n / 2 + .5
        x, z = np.meshgrid(axis, axis)
        # The pad and its short added spur stand on a higher terrace. The
        # incoming west road crosses a low shelf too close to the pad to
        # climb to its datum inside the unchanged cut/fill and grade limits.
        heights = np.full((n, n), 44., dtype=np.float32)
        heights[(x <= -5.) & (np.abs(z - .5) < 12.)] = 40.
        self.field = N.fieldmod.Field(
            'arrival-terrain', 0., 0., n / 2, 1., n, heights,
            np.ones((n, n), dtype=np.uint8))
        self.pad = dict(site_id='terrace', name='terrace', x=14.5, z=.5,
                        hw=10., hd=10., datum_y=50., planned=True,
                        role='site_pad')
        self.pads = R.pad_keepouts_from_chain([], [], planned=[self.pad])
        self.nodes = {
            'source': dict(xz=(-45.5, .5), patch=self.field.id, island='test'),
            'target': dict(xz=(14.5, .5), patch=self.field.id, island='test')}
        self.edge = dict(id='incoming', a='source', b='target', cls='spur', pri=1)
        self.corr = N.routemod.Corridor(
            self.field, cell_m=1., grade_max=N.routemod.GRADE_CEILING)
        self.corr.forbid = N.pad_forbid_mask(
            [self.pad], self.corr.x0, self.corr.z0, self.corr.cell_m,
            self.corr.m, N.routemod.footprint_half_m(N.WIDTH_M['spur']))
        self.corr.arrival_forbid = np.zeros_like(self.corr.forbid)
        self.anchors = {'target': (-3.5, .5)}
        self.enterContext(patch.object(N.specmod, 'NODES', self.nodes))
        self.enterContext(patch.object(N, '_PAD_CLAIMS', [self.pad]))
        self.enterContext(patch.object(N, '_PAD_DATUMS', {'terrace': 50.}))
        self.enterContext(patch.object(N, '_NODE_ANCHORS', self.anchors))
        self.enterContext(patch.object(N, '_ARRIVAL_STARTS', {}))
        self.enterContext(patch.object(N, '_PLAN_PAD_KEEPOUTS', lambda: self.pads))

    def test_wide_search_mask_still_requires_a_clear_spur(self):
        point = (14.5, 20.5)
        self.corr.forbid[:] = True
        self.corr.forbid[self.corr.cell_of(*point)] = False
        dest = dict(pad='terrace', datum_y=50.)

        def choices():
            return N._pad_arrival_candidates(
                self.edge, 'b', dest, self.corr, self.field, 4., None)

        self.assertEqual(choices(), [point])
        self.corr.arrival_forbid[self.corr.cell_of(14.5, 17.5)] = True
        self.assertEqual(choices(), [])

    def test_blocked_hall_approach_joins_only_a_clear_walkable_street(self):
        import json
        import tempfile
        self.nodes['target']['kind'] = 'town'
        claims = [self.pad, dict(self.pad, site_id='manor', name='manor', x=-6., hw=1., hd=1.)]
        self.pads = R.pad_keepouts_from_chain([], [], planned=claims)
        plan = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plan.json'
        self.enterContext(patch.object(N.worldseed, 'plan_path', return_value=plan))
        street = dict(name='main', nodes=[[-12., 5.5], [41., .5]], walkable=True)
        town = dict(centre=self.nodes['target']['xz'], streets=[street])
        plan.write_text(json.dumps(dict(world=N.WORLD, seed=N.SEED, towns=dict(target=town))))
        line = [(-40., .5), (-12., .5)]
        for reverse in (False, True):
            edge = dict(self.edge, a='target', b='source') if reverse else self.edge
            result = N.arrive_on_pads(line[::-1] if reverse else line, edge, 3., self.corr)
            self.assertEqual(result['pts'][0 if reverse else -1], (-12., 5.5))
        self.corr.arrival_forbid[self.corr.cell_of(-12., 3.)] = True
        blocked = N.arrive_on_pads(line, self.edge, 3., self.corr)
        self.assertIn('manor', blocked['ends']['target']['blocked_by']['why'])
        self.assertNotIn((-12., 5.5), blocked['pts'])

    def test_dry_road_can_meet_low_pad_without_lowering_road_freeboard(self):
        # The pad is lower than the minimum ground-road height. At the
        # pad edge the unchanged slide limit cannot span the difference.
        self.field.h.fill(33.)
        self.pad['datum_y'] = 29.9
        self.pads = R.pad_keepouts_from_chain([], [], planned=[self.pad])
        self.enterContext(patch.object(
            N, '_PLAN_PAD_KEEPOUTS', lambda: self.pads))
        self.enterContext(patch.object(N, '_PAD_DATUMS', {'terrace': 29.9}))

        self.corr = N.routemod.Corridor(
            self.field, cell_m=1., grade_max=N.routemod.GRADE_CEILING)
        half = N.routemod.footprint_half_m(N.WIDTH_M['spur'])
        self.corr.forbid = N.pad_forbid_mask(
            [self.pad], self.corr.x0, self.corr.z0, self.corr.cell_m, self.corr.m, half)
        self.corr.arrival_forbid = np.zeros_like(self.corr.forbid)
        floor = N.WATER_LEVEL + N.routemod.ROAD_FREEBOARD_M
        gate = N.routemod._junction()
        self.assertGreater(floor - self.pad['datum_y'], gate.slide_allow(0.))

        seg = N.build_segment(self.field, self.edge, self.corr, [], census=None)
        self.assertFalse(any(seg['is_bridge']))
        self.assertGreaterEqual(min(seg['profile_y']), floor - 1e-6)
        walk, = self.pads.arrival_walks(seg)
        self.assertEqual(walk['nums']['destination'], 'terrace')
        self.assertEqual(walk['datum'], 29.9)
        run = walk['gap_m'] - half
        self.assertGreater(run, 1.0)
        self.assertLessEqual(abs(seg['profile_y'][-1] - walk['datum']),
                             gate.slide_allow(run) + 1e-6)

    def test_short_spur_can_meet_datum_but_full_fixed_line_cannot(self):
        local = N.arrival_reach(
            (-3.5, .5), self.nodes['target']['xz'], [self.pad],
            {'terrace': 50.}, self.field, N.WIDTH_M['spur'])
        self.assertEqual(local['verdict'], 'MEETS')
        # The nearest attachment's short spur is not a feasibility proof for
        # this complete line. Never move fixed geometry or return a profile
        # metres below the pad and wait for the network-wide joint to fail.
        points = [[float(x), .5] for x in np.arange(-45.5, -.5, 2.)]
        points.append([1.45, .5])
        with self.assertRaises(ValueError) as caught:
            N.build_segment(self.field, self.edge, self.corr, [], census=None,
                            fixed_pts=points)
        binding = caught.exception.refusal['binding']
        self.assertIn('terrace', binding['segments'])

    def test_search_retries_current_pad_even_if_old_snapshot_has_the_same_id(self):
        # A same-id foundation in another build must not replace the current
        # destination's rectangle or datum when the route tries another entry.
        historic = dict(self.pad, planned=False, seq=387, x=-94.5,
                        z=85.5, datum_y=40.45)
        self.enterContext(patch.object(N, '_PAD_CLAIMS', [historic]))
        self.enterContext(patch.object(N, '_PAD_DATUMS', {'terrace': 40.45}))
        old_mask = self.corr.forbid.copy()
        old_anchors = dict(self.anchors)
        joint = {}
        # Keep the initial route on the direct west approach without
        # forbidding the viable northern attachment. Retries must retain
        # this real soft-cost overlay, not turn it into a physical wall.
        _, z = np.meshgrid(np.arange(self.corr.m), np.arange(self.corr.m))
        centre_row = self.corr.cell_of(-3.5, .5)[0]
        guidance = np.where(np.abs(z - centre_row) > 1, 1000., 0.)
        result = N.build_segment(
            self.field, self.edge, self.corr, [], census=None, joint=joint,
            extra_guidance=guidance)
        # No datum, clamp, ladder, pad footprint, shared anchor, or physical
        # search mask was relaxed to make the alternative attachment work.
        self.assertEqual(self.pad['datum_y'], 50.)
        self.assertEqual(self.anchors, old_anchors)
        np.testing.assert_array_equal(self.corr.forbid, old_mask)
        y = np.asarray(result['profile_y'])
        self.assertTrue(np.all(y >= joint['lo'] - .001))
        self.assertTrue(np.all(y <= joint['hi'] + .001))
        self.assertTrue(np.all(np.abs(np.diff(y)) <=
                               result['grade_limit'] * np.diff(joint['s']) + .002))
        self.assertLessEqual(result['grade_limit'], N.routemod.GRADE_CEILING)
        # Ask the native pad-pair gate again on the emitted, rounded profile.
        gate = N.routemod._junction()
        ribs = gate.ribbons_from_segments({'segments': [result]}, 'test')
        pads, missing = N.pad_participants()
        self.assertFalse(missing)
        rows = gate.find_conflicts(ribs, pads, ('pad_datums',))['pairs']
        self.assertTrue(rows)
        self.assertTrue(all(row['spread_m'] <= row['slide_allow_m'] + 1e-6
                            for row in rows))

    def test_resnapped_approach_can_change_face_without_moving_shared_anchor(self):
        self.pad['datum_y'] = 46.
        self.pads = R.pad_keepouts_from_chain([], [], planned=[self.pad])
        self.enterContext(patch.object(N, '_PAD_DATUMS', {'terrace': 46.}))
        original = dict(self.anchors)
        road = N.build_segment(self.field, self.edge, self.corr, [], census=None)
        # The shared cell itself must not be displaced for another leg.
        self.anchors['target'] = tuple(road['search_contacts']['b'])
        road['writer_water'] = dict(pad_steps=1, verdict='REFUSED',
                                    worst_at=road['nodes'][-1])
        self.assertFalse(list(N._pad_writer_alternatives(road, self.corr, self.field)))
        self.anchors['target'] = tuple(self.nodes['target']['xz'])
        end, point = next(N._pad_writer_alternatives(road, self.corr, self.field))
        self.assertEqual(end, 'b')
        self.assertNotEqual(point, tuple(road['search_contacts']['b']))
        alternate = N.build_segment(self.field, self.edge, self.corr, [], census=None,
                                    _pad_contacts={end: point})
        self.assertEqual(tuple(alternate['search_contacts']['b']), point)
        self.assertEqual(alternate['search_contacts']['a'], road['search_contacts']['a'])
        walk, = self.pads.arrival_walks(alternate)
        self.assertEqual((walk['nums']['destination'], walk['datum']), ('terrace', 46.))
        self.assertEqual(self.anchors['target'], tuple(self.nodes['target']['xz']))
        self.anchors.update(original)

    def test_pad_contact_search_prefers_authored_grade_to_relaxed_fit(self):
        from road_requirements import measure_ground_grade

        self.pad['datum_y'] = 49.
        self.pads = R.pad_keepouts_from_chain([], [], planned=[self.pad])
        self.enterContext(patch.object(N, '_PAD_DATUMS', {'terrace': 49.}))
        row = self.corr.cell_of(*self.anchors['target'])[0]
        guidance = np.where(abs(np.arange(self.corr.m)[:, None] - row) > 1,
                            1000., 0.) * np.ones_like(self.corr.forbid)
        old_mask = self.corr.forbid.copy()

        seg = N.build_segment(self.field, self.edge, self.corr, [], census=None,
                              extra_guidance=guidance)

        self.assertLessEqual(measure_ground_grade(seg), .12 + 1e-6)
        walk, = self.pads.arrival_walks(seg)
        self.assertEqual((walk['nums']['destination'], walk['datum']), ('terrace', 49.))
        gate = N.routemod._junction()
        pad = dict(kind='pad', id='terrace', label='terrace', role='site_pad',
                   x=14.5, z=.5, hw=10., hd=10., datum_y=49.)
        ribbons = gate.ribbons_from_segments({'segments': [seg]}, 'test')
        pairs = gate.find_conflicts(ribbons, [pad], ('pad_datums',))['pairs']
        self.assertTrue(pairs)
        self.assertTrue(all(p['spread_m'] <= p['slide_allow_m'] + 1e-6 for p in pairs))
        np.testing.assert_array_equal(self.corr.forbid, old_mask)

    def _probe_unread_pad(self, physical_arrival):
        physical_search = self.corr.forbid | physical_arrival
        unread = np.ones_like(physical_search)
        self.corr.forbid = physical_search | unread
        self.corr.arrival_forbid = physical_arrival | unread
        self.corr.unread = unread
        confined = (self.corr.forbid, self.corr.arrival_forbid, self.corr.unread)
        _, z = np.meshgrid(np.arange(self.corr.m), np.arange(self.corr.m))
        centre_row = self.corr.cell_of(-3.5, .5)[0]
        guidance = np.where(np.abs(z-centre_row) > 1, 1000., 0.)

        def build(**kwargs):
            joint = {}
            segment = N.build_segment(
                self.field, self.edge, self.corr, [], census=None, joint=joint,
                extra_guidance=guidance, **kwargs)
            return segment, joint

        # Exercise the actual whole-line fitter and native pad constraints.
        # Water continuation is independent of this pad-attachment unit.
        with patch.object(N, '_PLAN_PLACED_OBJECTS', []):
            result = N.band_free_probe(
                self.corr, physical_search, build,
                free_arrival_forbid=physical_arrival,
                water=lambda segment, joint, _build: (segment, joint),
                refusal=lambda segment: (
                    N.profile_constraint_rejection(segment)
                    or N.native_profile_prerequisite(segment)
                    or N.self_adjacency_rejection(segment)))
        self.assertIs(self.corr.forbid, confined[0])
        self.assertIs(self.corr.arrival_forbid, confined[1])
        self.assertIs(self.corr.unread, confined[2])
        return result

    def test_census_free_probe_can_fit_an_uncensused_alternate_pad_attachment(self):
        result = self._probe_unread_pad(np.zeros_like(self.corr.forbid))
        self.assertEqual(result['verdict'], 'SERVABLE', result)
        segment, joint = result['_rec'], result['_joint']
        x, z = segment['nodes'][-1]
        gap = np.hypot(max(abs(x-14.5)-10., 0.), max(abs(z-.5)-10., 0.))
        self.assertLessEqual(gap, N._level_half(segment)+N.ARRIVAL_EPS_M+1e-9)
        y = np.asarray(segment['profile_y'])
        self.assertTrue(np.all(y >= joint['lo']-.001))
        self.assertTrue(np.all(y <= joint['hi']+.001))
        self.assertTrue(np.all(np.abs(np.diff(y)) <=
                               segment['grade_limit']*np.diff(joint['s'])+.002))
        gate = N.routemod._junction()
        ribs = gate.ribbons_from_segments({'segments': [segment]}, 'test')
        pad = dict(kind='pad', id='terrace', label='terrace', role='site_pad',
                   x=14.5, z=.5, hw=10., hd=10., datum_y=50.)
        rows = gate.find_conflicts(ribs, [pad], ('pad_datums',))['pairs']
        self.assertTrue(rows)
        self.assertTrue(all(row['spread_m'] <= row['slide_allow_m']+1e-6
                            for row in rows))
        self.assertEqual(self.anchors, {'target': (-3.5, .5)})
        self.assertEqual(self.pad['datum_y'], 50.)

    def test_census_free_probe_cannot_erase_a_poi_overlapping_unread_ground(self):
        blocked = np.abs(np.arange(self.corr.m)[:, None] -
                         self.corr.cell_of(-3.5, .5)[0]) > 1
        physical_arrival = np.broadcast_to(blocked, self.corr.forbid.shape).copy()
        result = self._probe_unread_pad(physical_arrival)
        self.assertEqual(result['verdict'], 'UNROUTABLE', result)
        self.assertEqual(self.anchors, {'target': (-3.5, .5)})
        self.assertEqual(self.pad['datum_y'], 50.)

    def test_no_eligible_same_pad_escape_remains_numerically_refused(self):
        # Census/POI-style exclusion leaves only a thin west approach. The
        # retry may not remove that mask or escape to an unrelated pad.
        blocked = np.abs(np.arange(self.corr.m)[:, None] -
                         self.corr.cell_of(-3.5, .5)[0]) > 1
        self.corr.arrival_forbid = np.broadcast_to(
            blocked, self.corr.forbid.shape).copy()
        self.corr.forbid |= self.corr.arrival_forbid
        before = self.corr.forbid.copy()
        with self.assertRaises(ValueError):
            N.build_segment(self.field, self.edge, self.corr, [], census=None)
        np.testing.assert_array_equal(self.corr.forbid, before)
        self.assertEqual(self.anchors, {'target': (-3.5, .5)})

    def _corner_arrival(self):
        # Both coordinates miss the southwest corner. The semantic arrival
        # walk reaches the pad, but the actual ribbon has no pad contact.
        points = [[-45.5, -47.5], [-15.5, -25.5], [-.55, -14.55]]
        joint = {}
        with patch.object(N, '_PLAN_PAD_KEEPOUTS', None):
            seg = N.build_segment(
                self.field, self.edge, self.corr, [], census=None,
                fixed_pts=points, joint=joint)
        walks = self.pads.arrival_walks(seg)
        self.assertEqual(len(walks), 1)
        walk = walks[0]
        self.assertEqual(walk['end'], 'B')
        self.assertEqual(walk['nums']['destination'], 'terrace')
        np.testing.assert_allclose(seg['nodes'][-1], points[-1], atol=.001)
        gate = N.routemod._junction()
        pad = dict(kind='pad', id='terrace', label='terrace', role='site_pad',
                   x=self.pad['x'], z=self.pad['z'],
                   hw=self.pad['hw'], hd=self.pad['hd'], datum_y=50.)
        ribs = gate.ribbons_from_segments({'segments': [seg]}, 'corner-test')
        self.assertEqual(
            gate.find_conflicts(ribs, [pad], ('pad_datums',))['pairs'], [])
        half = N.routemod.footprint_half_m(seg['width_m'])
        self.assertGreater(walk['gap_m'], half)
        allowance = max(
            0., gate.slide_allow(max(0., walk['gap_m'] - half))
            - N.routemod.JUNCTION_DATUM_MARGIN_M)
        self.assertFalse(joint['spans'])
        return seg, joint, allowance

    def _fit_corner_datum(self, seg, joint, datum):
        pad = dict(self.pad, datum_y=float(datum))
        pads = R.pad_keepouts_from_chain([], [], planned=[pad])
        with patch.object(N, '_PLAN_PAD_KEEPOUTS', lambda: pads):
            return N._fit_pad_arrivals(seg, joint)

    def test_corner_walk_without_pad_pairs_raises_full_native_profile(self):
        seg, joint, allowance = self._corner_arrival()
        before = np.asarray(seg['profile_y']).copy()
        lo, hi = joint['lo'].copy(), joint['hi'].copy()
        # Keep the requested endpoint safely below every original upper
        # bound: a constant profile at this level is a feasibility witness.
        endpoint_floor = float(np.min(hi)) - .5
        ladder = tuple(joint['ladder'])
        self.assertGreater(endpoint_floor, float(np.max(before)) + 1.)
        datum = endpoint_floor + allowance
        self._fit_corner_datum(seg, joint, datum)
        y = np.asarray(seg['profile_y'])
        self.assertLessEqual(abs(datum - y[-1]), allowance + .002)
        self.assertGreater(y[-1], before[-1] + 1.)
        # An endpoint-only repair violates the incoming grade chain. The
        # native solve must carry the rise into earlier real stations.
        self.assertTrue(np.any(y[:-1] > before[:-1] + .01))
        np.testing.assert_array_equal(joint['lo'], lo)
        np.testing.assert_array_equal(joint['hi'], hi)
        self.assertTrue(np.all(y >= lo - .001))
        self.assertTrue(np.all(y <= hi + .001))
        self.assertIn(seg['grade_limit'], ladder)
        self.assertEqual(tuple(joint['ladder']), ladder)
        self.assertLessEqual(seg['grade_limit'], N.routemod.GRADE_CEILING)
        self.assertTrue(np.all(
            np.abs(np.diff(y)) <=
            seg['grade_limit'] * np.diff(joint['s']) + .002))

    def test_resited_terminal_keeps_the_native_walk_obligation(self):
        points = [[-35.5, 18.5], [-15.5, 18.5], [1.45, 12.5]]
        joint = {}
        with patch.object(N, '_PLAN_PAD_KEEPOUTS', None):
            seg = N.build_segment(
                self.field, self.edge, self.corr, [], census=None,
                fixed_pts=points, joint=joint)
        other = dict(site_id='approach', name='approach', x=-25.5, z=25.5,
                     hw=2., hd=2., datum_y=44., planned=True)
        pads = R.pad_keepouts_from_chain([], [], planned=[other])
        walk = next(w for w in pads.arrival_walks(seg) if w['end'] == 'A')
        self.assertEqual(walk['nums']['destination'], 'approach')
        self.assertEqual(N.terminal_pads('source', N._level_half(seg)), [])
        gap = max(0., walk['gap_m'] -
                  N.routemod.footprint_half_m(seg['width_m']))
        allowance = max(0., N.routemod._junction().slide_allow(gap) -
                        N.routemod.JUNCTION_DATUM_MARGIN_M)
        before = seg['profile_y'][0]
        datum = before + allowance + .5
        other['datum_y'] = datum
        pads = R.pad_keepouts_from_chain([], [], planned=[other])
        with patch.object(N, '_PAD_CLAIMS', [other]), \
                patch.object(N, '_PLAN_PAD_KEEPOUTS', lambda: pads):
            N._fit_pad_arrivals(seg, joint)
        self.assertLessEqual(abs(datum - seg['profile_y'][0]),
                             allowance + .002)
        self.assertGreater(seg['profile_y'][0], before + .25)

    def test_incompatible_foreign_and_owned_corner_walks_are_refused(self):
        seg, joint, allowance = self._corner_arrival()
        datum = float(np.min(joint['hi'])) - .5 + allowance
        owned = dict(self.pad, datum_y=datum)
        foreign = dict(site_id='foreign', name='foreign', x=-.55, z=-8.55,
                       hw=1., hd=1., datum_y=44., planned=True)
        pads = R.pad_keepouts_from_chain([], [], planned=[owned, foreign])
        # The unrestricted native walk really selects the closer foreign
        # foundation; post-filtering that walk would lose the owed arrival.
        self.assertEqual(
            pads.arrival_walks(seg)[0]['nums']['destination'], 'foreign')
        with patch.object(N, '_PAD_CLAIMS', [owned, foreign]), \
                patch.object(N, '_PLAN_PAD_KEEPOUTS', lambda: pads):
            with self.assertRaises(ValueError) as caught:
                N._fit_pad_arrivals(seg, joint)
        binding = caught.exception.refusal['binding']
        self.assertTrue({'terrace', 'foreign'} & set(binding['segments']))

    def test_corner_walk_above_native_bounds_is_numerically_refused(self):
        seg, joint, allowance = self._corner_arrival()
        datum = float(np.max(joint['hi'])) + allowance + 10.
        self.assertGreater(datum - allowance, joint['hi'][-1])
        with self.assertRaises(ValueError) as caught:
            self._fit_corner_datum(seg, joint, datum)
        # The complete-line gate must refuse the impossible pad obligation,
        # not return an UNSHARED classification or an accepted low endpoint.
        binding = caught.exception.refusal['binding']
        self.assertIn('terrace', binding['segments'])


class UnlaidPadOwnershipTests(unittest.TestCase):
    def test_overlapping_foundations_preserve_writer_boundary_and_order(self):
        pads = R.PadKeepOut(
            [("first", -65.25, 63.25, 1., .5),
             ("second", -64., 64., 2., 2.)],
            [],
            {"first": {"pad_y": 42., "levelled": False},
             "second": {"pad_y": 44., "levelled": False}},
            {(-63, 64): "laid"},
        )
        self.assertEqual(pads.contains(-64., 64.), "first")
        self.assertEqual(pads.finished_y(-64., 64.), 42.)
        self.assertEqual(pads.finished_y(-64., 64., {"second"}), 44.)
        self.assertIsNone(pads.finished_y(-64., 64., set()))
        self.assertEqual(pads.contains(-63.999, 64.), "laid")
        self.assertEqual(pads.finished_y(-63.999, 64.), 44.)
        self.assertEqual(pads.contains(-64., 64.001), "second")


if __name__ == '__main__':
    unittest.main()
