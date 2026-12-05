"""A road ending at its destination centre still has a walked arrival."""
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import ribbon as R


class CentredArrivalTests(unittest.TestCase):
    def setUp(self):
        self.pads = R.pad_keepouts_from_chain([], [], planned=[{
            'site_id': 'destination', 'name': 'destination',
            'x': 0., 'z': 0., 'hw': 4., 'hd': 4., 'datum_y': 40.}])

    def segment(self, nodes):
        return dict(id='approach', nodes=nodes, width_m=2.,
                    profile_y=[40.] * len(nodes),
                    is_bridge=[False] * len(nodes))

    def test_both_centred_ends_probe_along_their_arriving_bearing(self):
        for nodes, end, sample in (
                ([[-30., 0.], [0., 0.]], 'B', (1, 0)),
                ([[0., 0.], [30., 0.]], 'A', (-1, 0))):
            with self.subTest(end=end):
                walks = self.pads.arrival_walks(self.segment(nodes))
                self.assertEqual([w['end'] for w in walks], [end])
                self.assertIn(sample, walks[0]['vertices'])

    def test_curved_road_uses_terminal_tangent_not_far_endpoint(self):
        seg = self.segment([[-30., -30.], [0., -10.], [0., 0.]])
        walks = self.pads.arrival_walks(seg)
        self.assertEqual([w['end'] for w in walks], ['B'])
        self.assertIn((0, 1), walks[0]['vertices'])
        self.assertTrue(all(x == 0 for x, _ in walks[0]['vertices']))

    def test_later_compiler_detects_step_on_legacy_terminal_bearing(self):
        legacy = dict(seq=1, actor='factory', op='terrain_write', params=dict(
            name='road_prior', role='road_segment', profile=dict(nodes=[
                [-30., 0., 40.], [-26., -8., 40.], [-8., -10., 40.],
                [0., -10., 40.], [0., 0., 40.]])))
        prior = R.built_arrival_segments([legacy], 'road_successor')
        later = self.segment([[-8., 1.], [8., 1.]])
        comp = R.tcdata.Compiler(0, 0)
        gx, gz = R.tcdata.vertex_mask_index(*comp.centre, 0, 1)
        index = gz * R.tcdata.PITCH + gx
        comp.modified_height[index] = True
        comp.level_delta[index] = 1.25
        comps = {(0, 0): comp}
        verdict = R.prior_arrival_judgement(
            later, prior, self.pads, comps, lambda _x, _z: 40.,
            lambda x, z: 40. + R.delta_at(comps, int(x), int(z)), 'factory')
        self.assertTrue(any(f['check']=='terminus_step' and
                            f['prior_segment']=='road_prior' and f['measured']==1.25
                            for f in verdict['failures']), verdict)
        self.assertEqual(verdict['claims'], [])

    def test_actual_step_on_centred_arrival_is_not_silently_accepted(self):
        seg = self.segment([[-30., 0.], [0., 0.]])
        flat = self.pads.arrivals(seg, lambda _x, _z: 40.)
        self.assertEqual(flat, [])
        stepped = self.pads.arrivals(seg, lambda x, _z: 40. if x < 1 else 41.)
        self.assertTrue(any(f['check'] == 'terminus_step' and
                            f['destination'] == 'destination'
                            for f in stepped), stepped)

    def test_measured_ground_step_does_not_direct_a_terminal_regrade(self):
        seg = self.segment([[-30., 0.], [0., 0.]])
        terrain = {1: 41.25, 2: 40.75, 3: 40.25}
        step, = [f for f in self.pads.arrivals(seg, lambda x, _z: terrain.get(x, 40.))
                 if f['check'] == 'terminus_step']
        self.assertEqual(step['measured'], 1.25)
        self.assertEqual(R.arrival_claims(seg, [step]), [])

    def test_unread_ground_preserves_separate_measured_step_refusal(self):
        seg = self.segment([[-30., 0.], [0., 0.]])
        terrain = {1: 41.25, 2: None}
        findings = {f['check']: f for f in
                    self.pads.arrivals(seg, lambda x, _z: terrain.get(x, 40.))}
        self.assertGreater(findings['terminus_step_unresolved']['measured'], 0)
        self.assertEqual(findings['terminus_step']['measured'], 1.25)

    def test_measured_destination_riser_still_directs_terminal_regrade(self):
        seg = self.segment([[-40., 0.], [-10., 0.]])
        step, = [f for f in self.pads.arrivals(seg, lambda _x, _z: 38.8)
                 if f['check'] == 'terminus_step']
        self.assertAlmostEqual(step['rise_m'], 1.2)
        claim, = R.arrival_claims(seg, [step])
        self.assertGreater(claim['h'], 40.)

    def test_berm_repair_can_raise_the_end_as_far_as_a_rim_repair_requires(self):
        seg = self.segment([[-8., 0.], [-4., 0.], [0., 0.]])
        seg['grade_limit'] = .12
        R._selftest_native_profile(seg, generated_y=40., held=(0,))
        # Ordered West Tower feedback had an uphill berm and a rim that
        # required the terminal to rise farther than the berm's minimum.
        berm = dict(end='B', check='terminus_berm', destination='destination',
                    measured=.268, limit=.245, where=(1., 0.))
        arrival, = R.arrival_claims(seg, [berm])
        rim = dict(s=8., h=40.45, slack=.01)
        fit = R.profilerefit.refit_native_profile(seg, [arrival, rim])
        self.assertTrue(fit['feasible'], fit['why'])
        self.assertGreaterEqual(fit['profile'][-1], 40.44 - 1e-9)
        self.assertEqual(fit['profile'][0], 40.)
        self.assertGreaterEqual(fit['profile'][-1], 40. + .268 - .9 * .245)

        held = dict(seg)
        R._selftest_native_profile(held, generated_y=40., held=(0, 2))
        blocked = R.profilerefit.refit_native_profile(held, [arrival, rim])
        self.assertFalse(blocked['feasible'])
        self.assertEqual(blocked['refusal_kind'], 'NATIVE_PROFILE_CLAIMS_INFEASIBLE')


if __name__ == '__main__':
    unittest.main()
