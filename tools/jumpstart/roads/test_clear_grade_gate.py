"""A rejected road must not start the live vegetation-clearing pipeline."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import clear
import live
import replay


def spur(rise):
    return dict(id='bank-approach', cls='spur', nodes=[[0., 0.], [8., 0.]],
                terrain_y=[32.5, 32.5], profile_y=[32.5, 32.5 + rise], is_bridge=[False, False],
                grade_limit=.12, grade_max_measured=.12, width_m=4., length_m=8.)


class RoadClearingGradeTests(unittest.TestCase):
    def test_overgrade_road_does_not_open_a_live_clearing_transaction(self):
        # S7's water-clear proposal still measured 25% on a 12% spur.
        with patch.object(live, 'LiveBuilder', side_effect=AssertionError('live clearing opened')):
            with self.assertRaisesRegex(SystemExit, 'bank-approach.*25% > 12%'):
                clear.emit(spur(2.), {}, {}, {}, dry=False, actor='RoadClearTest')
            with self.assertRaisesRegex(AssertionError, 'live clearing opened'):
                clear.emit(spur(.96), {}, {}, {}, dry=False, actor='RoadClearTest')

    def test_preclear_census_refuses_overgrade_before_contacting_server(self):
        with TemporaryDirectory() as folder:
            plan = Path(folder) / 'segments.yaml'
            plan.write_text(json.dumps(dict(segments=[spur(2.)])))
            args = ['clear.py', 'census', '--segments', str(plan), '--segment', 'bank-approach',
                    '--out', str(Path(folder) / 'census.json'), '--actor', 'RoadClearTest']
            with patch.object(sys, 'argv', args), \
                 patch.object(replay, 'Server', side_effect=AssertionError('live census opened')):
                with self.assertRaisesRegex(SystemExit, 'bank-approach.*25% > 12%'):
                    clear.main()
            self.assertFalse((Path(folder) / 'census.json').exists())
