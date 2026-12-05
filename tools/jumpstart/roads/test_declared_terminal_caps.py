"""Only an actual, served Crossings bank can close a road's terrain cap."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import network as N


class DeclaredTerminalCapsTests(unittest.TestCase):
    def fixture(self):
        source = dict(seed='fixture', surface='heightmap', lattice='PatchScan',
                      producer='roads.field.request', sha256='fixture-heightmap')
        approaches = [
            dict(id='geo-a', nodes=[[-8., 0.], [-6., 0.], [0., 0.], [20., 0.]],
                 profile_y=[40.] * 4, is_bridge=[False, False, False, True]),
            dict(id='geo-b', nodes=[[28., 0.], [26., 0.], [20., 0.], [0., 0.]],
                 profile_y=[40.] * 4, is_bridge=[False, False, False, True]),
        ]
        proof = dict(ok=True, status='verified', source=source,
                     planned_approaches=approaches)
        nodes = {
            'bank-a': dict(kind='abutment', crossing='C', xz=[0., 0.], level_y=40.,
                           measured=dict(physical=proof)),
            'bank-b': dict(kind='abutment', crossing='C', xz=[20., 0.], level_y=40.,
                           measured=dict(physical=proof)),
            'inland': dict(xz=[-10., 0.])}
        crossing = dict(crossing_id='C', owner='Crossings', status='declared',
                        bank_a=dict(node='bank-a', xz=[0., 0.], road_deck_y=40.),
                        bank_b=dict(node='bank-b', xz=[20., 0.], road_deck_y=40.))
        edge = dict(id='road', a='bank-a', b='inland', cls='trunk', width_m=6.)
        points = np.array([[0., 0.], [-2., 0.], [-10., 0.]])
        heights = np.full(3, 40.)
        bridge = np.zeros(3, dtype=bool)
        bank = dict(end='a', node='bank-a', level_y=40.)
        return nodes, crossing, edge, points, heights, bridge, bank

    def test_actual_bank_has_a_closed_cap_without_an_extra_ground_endpoint(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        original = points.copy()
        with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            caps, owners = N._declared_terminal_caps(edge, points, heights, bridge, [bank])
        self.assertEqual(caps, (False, True))
        self.assertEqual(owners['a']['node'], 'bank-a')
        self.assertEqual(owners['a']['opposite_node'], 'bank-b')
        np.testing.assert_array_equal(points, original)

    def test_skewed_bank_road_keeps_ground_under_declared_deck_unchanged(self):
        import ribbon

        nodes, crossing, edge, _, _, _, bank = self.fixture()
        points = np.array([[0., 0.], [-1.6, 1.2], [-4.8, 3.6], [-9.6, 7.2]])
        heights = [40.] * len(points)
        bridge = [False] * len(points)
        with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            caps, owners = N._declared_terminal_caps(edge, points, heights, bridge, [bank])
        segment = dict(edge, nodes=points.tolist(), profile_y=heights,
                       is_bridge=bridge, terminal_caps=caps, terminal_owners=owners)
        zones = ribbon.segment_zones(points, bridge, edge['width_m'])
        patches = {f'z_{x}_{z}': ribbon._flat_patch(x, z, lambda *_: 42.)
                   for x, z in zones}
        compilers, stats = ribbon.stamp(segment, patches, zones, ribbon.PadKeepOut([], []))
        writes = {(x, z) for x, z, delta in ribbon.encoded_height_vertices(compilers) if delta}
        self.assertIn((-4, 3), writes)
        self.assertFalse({(x, z) for x, z in writes if 0 < x < 20 and abs(z) <= 4})
        self.assertTrue(any(0 < x < 20 and abs(z) <= 4
                            for x, z, _, _ in stats['road_clip_at']))

    def test_reversed_road_closes_only_the_served_bank_end(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        edge.update(a='inland', b='bank-a')
        bank['end'] = 'b'
        with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            caps, owners = N._declared_terminal_caps(edge, points[::-1], heights[::-1], bridge, [bank])
        self.assertEqual(caps, (True, False))
        self.assertEqual(set(owners), {'b'})

    def test_unserved_shifted_or_bridged_terminal_cannot_claim_ground_bank_ownership(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        for shifted, flags, active in (
            (points + [.5, 0.], bridge, [bank]),
            (points, np.array([True, False, False]), [bank]),
            (points, bridge, [])):
            with self.subTest(shifted=shifted[0].tolist(), bridge=bool(flags[0]), active=bool(active)):
                with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
                    caps, owners = N._declared_terminal_caps(edge, shifted, heights, flags, active)
                self.assertEqual(caps, (True, True))
                self.assertEqual(owners, {})

    def test_crossing_identity_and_bank_geometry_must_agree(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        for field, value in (('owner', 'Other'), ('bank_a', dict(node='bank-a', xz=[1., 0.], road_deck_y=40.))):
            altered = dict(crossing, **{field: value})
            with self.subTest(field=field):
                with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', [altered]):
                    with self.assertRaises(ValueError):
                        N._declared_terminal_caps(edge, points, heights, bridge, [bank])

    def test_crossing_bank_uses_authored_trunk_limit_not_retained_summary(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        approach = nodes['bank-a']['measured']['physical']['planned_approaches'][0]
        with patch.object(N.specmod, 'NODES', nodes), \
             patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            # The first ground link runs two metres. A stale 8% summary must
            # not exclude a 10% approach; a claimed pass must not admit 12%.
            approach.update(grade_limit=.08, grade_max_measured=.08)
            approach['profile_y'][0] = 40.2
            caps, owners = N._declared_terminal_caps(edge, points, heights, bridge, [bank])
            self.assertEqual(caps, (False, True))
            self.assertEqual(owners['a']['node'], 'bank-a')
            approach['profile_y'][0] = 40.24
            with self.assertRaisesRegex(ValueError, r'ground grade 12%.*re-emit geography'):
                N._declared_terminal_caps(edge, points, heights, bridge, [bank])

    def test_old_verified_25_percent_approach_cannot_own_a_bank(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        approaches = nodes['bank-a']['measured']['physical']['planned_approaches']
        # Retained S1 evidence put a 0.5 m rise on a 2 m ground link just
        # outside the held bank run. Neither the status nor a claimed grade
        # summary makes those emitted stations a valid trunk approach.
        for old in approaches:
            changed = old['profile_y'][0]
            old['profile_y'][0] = changed + .5
            old.update(grade_limit=.08, grade_max_measured=.08)
            with self.subTest(approach=old['id']), \
                 patch.object(N.specmod, 'NODES', nodes), \
                 patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
                with self.assertRaisesRegex(ValueError, r'ground grade 25%.*re-emit geography'):
                    N._declared_terminal_caps(edge, points, heights, bridge, [bank])
            old['profile_y'][0] = changed

    def test_shore_search_reports_stale_bank_before_reading_terrain(self):
        from shore_road_preview import NativeShorePreview
        from shores import ShoreSearchRefusal, solve_site

        nodes, crossing, *_ = self.fixture()
        nodes['bank-a'].update(patch='unread', island='main')
        proof = nodes['bank-a']['measured']['physical']
        # The opposite bank's access is part of this source's authority too.
        proof['planned_approaches'][1]['profile_y'][0] = 40.5
        need = dict(id='shore-from-bank', anchor='bank-a')
        with patch.object(N.specmod, 'NODES', nodes), \
             patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            with self.assertRaisesRegex(
                    ShoreSearchRefusal, r'shore-from-bank.*bank-a.*ground grade 25%.*re-emit geography'):
                solve_site(need, nodes, {}, native_preview=NativeShorePreview(native_writer=True))

    def test_deck_planner_refuses_overgrade_crossing_at_either_bank(self):
        import copy

        with patch.object(sys, 'path', sys.path.copy()):
            from crossings import plan

        nodes, crossing, *_ = self.fixture()
        crossing.update(crossing_id='S1', significance='Measured fixture crossing')
        banks = [crossing['bank_a'], crossing['bank_b']]
        for bank in banks:
            bank['bearing_deg'] = 90.
            node = nodes[bank['node']]
            node.update(crossing='S1', patch='trunk-primary')
            node['measured'] = copy.deepcopy(node['measured'])

        with patch.object(N.specmod, 'NODES', nodes), \
             patch.object(N.specmod, 'DECLARED_CROSSINGS', [crossing]):
            deck, = plan.bridge_specs()
            self.assertEqual((deck['bank_a'], deck['bank_b'], deck['deck_y']),
                             ([0., 0.], [20., 0.], 40.))
            for bank in banks:
                with self.subTest(bank=bank['node']):
                    proof = nodes[bank['node']]['measured']['physical']
                    heights = proof['planned_approaches'][0]['profile_y']
                    heights[0] = 40.5
                    try:
                        with self.assertRaisesRegex(ValueError, r'ground grade 25%.*re-emit geography'):
                            plan.bridge_specs()
                    finally:
                        heights[0] = 40.

    def test_undeclared_abutment_retains_ordinary_ground_cap(self):
        nodes, crossing, edge, points, heights, bridge, bank = self.fixture()
        nodes['bank-a'].pop('crossing')
        with patch.object(N.specmod, 'NODES', nodes), patch.object(N.specmod, 'DECLARED_CROSSINGS', []):
            caps, owners = N._declared_terminal_caps(edge, points, heights, bridge, [bank])
        self.assertEqual(caps, (True, True))
        self.assertEqual(owners, {})


if __name__ == '__main__':
    unittest.main()
