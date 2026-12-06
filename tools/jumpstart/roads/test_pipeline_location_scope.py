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
            'locations': [{'name': name, 'x': 17., 'z': -25., 'quantity': 1}]}))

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

    def test_batter_clearance_rechecks_the_dump_and_seed_after_reuse(self):
        import ribbon

        def dump(path, reach):
            path.write_text(json.dumps({'seed': self.scope.seed,
                'locationTypes': [{'prefab': 'fixture', 'znviewReachM': reach}],
                'locations': [{'name': 'MeasuredKeepout', 'prefab': 'fixture',
                               'x': 17., 'z': -25.}]}))

        dump(self.dump, 4.)
        with patch.dict(os.environ, self.scope.env(), clear=True):
            self.assertEqual(ribbon.poi_standoff_discs([(0, 0)]), [(17., -25., 5.)])
            self.assertEqual(ribbon.poi_standoff_discs([(0, 0)], 0.), [])
            replacement = self.dump.with_suffix('.next')
            dump(replacement, 8.)
            replacement.replace(self.dump)
            self.assertEqual(ribbon.poi_standoff_discs([(0, 0)]), [(17., -25., 9.)])
            with patch.dict(os.environ, {'VH_SEED': 'another-seed'}):
                with self.assertRaisesRegex(SystemExit, 'another-seed'):
                    ribbon.poi_standoff_discs([(0, 0)])


if __name__ == '__main__':
    unittest.main()
