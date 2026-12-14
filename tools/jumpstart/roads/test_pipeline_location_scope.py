"""Fresh-run consumers read the exact location dump produced in their work directory."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import poi
from pipeline import Scope


class PipelineLocationScopeTests(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        self.scope = Scope('native-location-handoff-fixture', 'PrivateWorld', work,
                           work / 'no-world', work / 'no-engine')
        self.dump = work / 'loc' / f'{self.scope.seed_hash}.json'
        self.dump.parent.mkdir()

    def write_dump(self, path, seed, name):
        path.write_text(json.dumps({'seed': seed,
            'locationTypes': [{'prefab': name, 'znviewReachM': 3.0}],
            'locations': [{'name': name, 'prefab': name,
                           'x': 17., 'z': -25., 'quantity': 1}]}))

    def test_geography_reader_uses_the_runs_measured_locations(self):
        other = self.scope.work / 'other-run.json'
        self.write_dump(other, self.scope.seed, 'OtherRunKeepout')
        self.write_dump(self.dump, self.scope.seed, 'MeasuredKeepout')
        with patch.dict(os.environ, {'VH_LOCATIONS': str(other)}):
            child_env = self.scope.env()
        with patch.dict(os.environ, child_env, clear=True):
            rows = poi.load()
        self.assertEqual([(p.name, p.x, p.z) for p in rows],
                         [('MeasuredKeepout', 17., -25.)])

    def test_scoped_location_dump_cannot_be_substituted_or_cross_seed(self):
        with patch.dict(os.environ, self.scope.env(), clear=True):
            with self.assertRaisesRegex(SystemExit, str(self.dump)):
                poi.load()
            self.write_dump(self.dump, 'another-seed', 'ForeignKeepout')
            with self.assertRaisesRegex(SystemExit, 'another-seed'):
                poi.load()

    def test_batter_uses_the_location_snapshot_that_passed_seed_validation(self):
        import ribbon
        import worldseed

        self.write_dump(self.dump, self.scope.seed, 'MeasuredKeepout')
        verify = worldseed.require_scope

        def replace_after_verifying(*args, **kwargs):
            verify(*args, **kwargs)
            payload = json.loads(self.dump.read_text())
            payload['seed'] = 'foreign-seed'
            payload['locations'][0]['x'] = -38.
            replacement = self.dump.with_suffix('.next')
            replacement.write_text(json.dumps(payload))
            replacement.replace(self.dump)

        with patch.dict(os.environ, self.scope.env(), clear=True):
            with patch.object(worldseed, 'require_scope', replace_after_verifying):
                discs = ribbon.poi_standoff_discs([(0, 0)])
            self.assertEqual([(x, z) for x, z, _ in discs], [(17., -25.)])
            with self.assertRaisesRegex(SystemExit, 'foreign-seed'):
                ribbon.poi_standoff_discs([(0, 0)])

    def test_batter_rereads_replaced_bytes_and_rechecks_the_requested_seed(self):
        import ribbon

        self.write_dump(self.dump, self.scope.seed, 'MeasuredKeepout')
        with patch.dict(os.environ, self.scope.env(), clear=True):
            self.assertEqual(ribbon.poi_standoff_discs([(0, 0)])[0][:2], (17., -25.))
            before = self.dump.stat()
            self.dump.write_bytes(self.dump.read_bytes().replace(b'17.0', b'27.0'))
            os.utime(self.dump, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(ribbon.poi_standoff_discs([(0, 0)])[0][:2], (27., -25.))
            with patch.dict(os.environ, {'VH_SEED': 'another-seed'}):
                with self.assertRaisesRegex(SystemExit, 'another-seed'):
                    ribbon.poi_standoff_discs([(0, 0)])


if __name__ == '__main__':
    unittest.main()
