"""Network nodes and unavailable crossings must describe one generation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import geography
import worldseed


class GeographySnapshotTests(unittest.TestCase):
    def test_replacement_during_decode_cannot_mix_crossing_decisions(self):
        def revision(bank, missing):
            doc = {key: [] for key in geography.REQUIRED_DECLARATIONS}
            doc.update(world=worldseed.world(), seed=worldseed.seed(),
                       nodes=[dict(id=bank, xz=[1, 2])],
                       no_crossing=[dict(node_ids=[missing], reason="no shore")])
            return yaml.safe_dump(doc)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "geography.yaml"
            path.write_text(revision("east", "west"))
            decode = yaml.load

            def replace_after_read(*args, **kwargs):
                decoded = decode(*args, **kwargs)
                path.write_text(revision("west", "east"))
                return decoded

            with patch.object(yaml, "load", replace_after_read):
                nodes, absent = geography.load_network(path)
            self.assertEqual(set(nodes), {"east"})
            self.assertEqual(set(absent), {"west"})
            self.assertEqual(set(geography.load(path)), {"west"})
            self.assertEqual(set(geography.absent_nodes(path)), {"east"})
