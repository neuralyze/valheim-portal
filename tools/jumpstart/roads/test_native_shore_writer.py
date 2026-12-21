"""A profile-clear shore cannot authorize water fills on the native lattice."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from crossing_physical import CoverageError
from shore_road_preview import NativeShorePreview
from test_native_shore_preview import mixed_channel_fixture, native_call


class NativeShoreWriterTests(unittest.TestCase):
    def preview(self, *, inlet=False, seaward=False, missing=False):
        preview = NativeShorePreview(native_writer=True)
        kernel = preview._prepare()
        import ribbon

        def patches(_field, zones):
            if missing:
                raise CoverageError('missing measured integer shore zone')

            def ground(x, z):
                if inlet and x == 2. and z == -24.:
                    return 29.9
                if seaward and z >= 3.:
                    return 28.9
                return 30.6 + .2 * np.clip(-z - 6., 0., 4.)

            return {f'z_{x}_{z}': ribbon._flat_patch(x, z, ground)
                    for x, z in zones}

        kernel.writer_patches = patches
        # This constructed fixture has no POI population; the real stamp,
        # water-sign, rim and collar logic are never replaced.
        kernel.writer_keepouts = lambda zones: []
        return preview

    def test_hillside_detour_keeps_the_dock_and_meets_spur_grade(self):
        from types import SimpleNamespace
        import ribbon
        import shores as S
        from road_requirements import measure_ground_grade

        def ground(x, z):
            return 31. + .17 * np.clip(-z - 15., 0., 205.)

        n = 513
        axis = np.arange(n) - n // 2
        x, z = np.meshgrid(axis, axis)
        heights = ground(x, z).astype(np.float32)
        biomes = np.ones_like(heights, dtype=np.uint8)
        field = S.W.Field('hill', 0., 0., n / 2, 1., n, heights, biomes)
        native = S.F.Field('hill', 0., 0., n / 2, 1., n, heights, biomes)
        corr = S.route.Corridor(native, cell_m=1., grade_max=S.route.GRADE_CEILING)
        # The direct lane passes terrain checks but is too steep. The side
        # lane adds climbing distance without changing either attachment.
        ok = ((x == 0) | ((x == 35) & (z >= -175) & (z <= -45))
              | ((x >= 0) & (x <= 35) & ((z == -175) | (z == -45))))
        corr.forbid = ~ok
        preview = self.preview()
        preview._prepare().writer_patches = lambda field, zones: {
            f'z_{i}_{j}': ribbon._flat_patch(i, j, ground) for i, j in zones}
        result = preview(
            graph=SimpleNamespace(corr=corr, ok=ok, cls='spur'),
            surf=S.GeneratedSurface({'hill': field}), source_id='ferry-eastisle-inland',
            source_node=dict(xz=(0., -220.), island='numeric', patch='hill'),
            terminal_id='ferry-terminal-eastisle', root=(0., 0.), bearing=0.,
            width_m=4., level_y=31.)
        road = result['native_approach']
        self.assertLessEqual(measure_ground_grade(road), S.route.GRADE['spur'] + 1e-6)
        self.assertEqual(road['nodes'][0], [0., -220.])
        self.assertEqual(road['nodes'][-1], [0., 0.])
        self.assertEqual(road['writer_water']['verdict'], 'CLEAR')
        np.testing.assert_array_equal(corr.forbid, ~ok)

    def test_integer_inlet_refuses_a_profile_clear_shore(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        before = native_call(NativeShorePreview(), graph, surface, source)
        self.assertEqual(before['native_approach']['residual_infeasible'], [])
        self.assertEqual(before['native_approach']['profile_constraints']['verdict'], 'CLEAR')
        self.assertIsNone(native_call(self.preview(inlet=True), graph, surface, source))

    def test_dry_integer_terrain_keeps_the_owned_landing_and_writer_receipt(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        preview = self.preview()
        original_path = list(sys.path)
        forbids = graph.corr.forbid.copy()
        result = native_call(preview, graph, surface, source)
        record = result['native_approach']
        self.assertEqual(record['writer_water']['verdict'], 'CLEAR')
        self.assertEqual(record['writer_water']['drained'], 0)
        self.assertEqual(record['writer_water']['steps'], 0)
        points = np.asarray(record['nodes'])
        heights = np.asarray(record['profile_y'])
        landing = points[:, 1] >= -6.
        np.testing.assert_allclose(heights[landing], 30.6, atol=.0005)
        np.testing.assert_array_equal(points[-1], [0., 0.])
        np.testing.assert_array_equal(graph.corr.forbid, forbids)
        self.assertEqual(sys.path, original_path)

    def test_road_hands_off_at_dock_without_paving_the_water_beyond_it(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        record = native_call(NativeShorePreview(), graph, surface, source)['native_approach']
        kernel = self.preview(seaward=True)._prepare()
        kernel._PLAN_PATCHES = kernel.writer_patches
        kernel._PLAN_KEEPOUTS = kernel.writer_keepouts

        result = kernel.writer_water(record, graph.corr.fld)

        self.assertEqual(kernel.final_verdict(result), 'CLEAR', result)
        self.assertEqual(record['nodes'][-1], [0., 0.])
        self.assertAlmostEqual(record['profile_y'][-1], 30.6)

    def test_reroutable_integer_inlet_does_not_discard_the_owned_shore(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        graph.corr.forbid.fill(False)
        graph.ok = np.ones_like(graph.corr.forbid)
        physical = graph.corr.forbid.copy()
        result = native_call(self.preview(inlet=True), graph, surface, source)
        self.assertIsNotNone(result)
        record = result['native_approach']
        self.assertEqual(record['writer_water']['verdict'], 'CLEAR')
        self.assertEqual(record['writer_water']['drained'], 0)
        self.assertEqual(record['nodes'][-1], [0., 0.])
        self.assertEqual(record['residual_infeasible'], [])
        np.testing.assert_array_equal(graph.corr.forbid, physical)

    def test_repeated_writer_input_does_not_hide_a_new_integer_inlet(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        record = native_call(NativeShorePreview(), graph, surface, source)['native_approach']
        kernel = self.preview()._prepare()
        kernel._PLAN_PATCHES = kernel.writer_patches
        kernel._PLAN_KEEPOUTS = kernel.writer_keepouts
        field = graph.corr.fld
        read = kernel._preview_water_reader()
        import ribbon

        with patch.object(ribbon, 'stamp', wraps=ribbon.stamp) as stamp:
            first = read(record, field)
            self.assertEqual(kernel.final_verdict(first), 'CLEAR')
            duplicate = read({**record, 'search_contacts': {'retry': True}}, field)
            self.assertEqual(first, duplicate)
            self.assertEqual(stamp.call_count, 1)

            kernel._PLAN_PATCHES = self.preview(inlet=True)._prepare().writer_patches
            changed = read(record, field)
            self.assertEqual(kernel.final_verdict(changed), 'REFUSED')
            self.assertEqual(changed, kernel.writer_water(record, field))

    def test_initial_native_build_restores_a_cold_import_path(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        preview = NativeShorePreview()
        preview._prepare()
        with patch.dict(sys.modules):
            sys.modules.pop('ribbon', None)
            original_path = list(sys.path)
            result = native_call(preview, graph, surface, source)
            self.assertEqual(sys.path, original_path)
            self.assertEqual(result['native_approach']['nodes'][-1], [0., 0.])

    def test_unread_retry_ground_is_not_a_physical_shore_refusal(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        graph.corr.forbid.fill(False)
        graph.ok = np.ones_like(graph.corr.forbid)
        # The initial straight line is measured; avoiding the integer inlet
        # asks for a different part of the field, which has not been read.
        at, batch = surface.at, surface.sample_points
        surface.at = lambda x, z: at(x, z) if abs(x) <= 3.5 else (np.nan, 0.)
        surface.sample_points = lambda points: np.where(
            abs(points[:, 0]) <= 3.5, batch(points), np.nan)
        self.assertIsNotNone(native_call(NativeShorePreview(), graph, surface, source))
        with self.assertRaises(CoverageError):
            native_call(self.preview(inlet=True), graph, surface, source)

    def test_missing_integer_measurements_do_not_fall_back_to_smooth_field(self):
        graph, surface, source = mixed_channel_fixture(inland_channel=False)
        with self.assertRaisesRegex(CoverageError, 'missing measured integer shore zone'):
            native_call(self.preview(missing=True), graph, surface, source)


if __name__ == '__main__':
    unittest.main()
