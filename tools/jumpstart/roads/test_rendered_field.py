"""The measured-height verdict must come from the authenticated archive bytes."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from crossing_physical import CoverageError, PhysicalFields


SEED = 'FixtureSeed'


def archive(height):
    n = 32
    seed = SEED.encode()
    return (b'VHPATCH1' + struct.pack('<ii', 42, len(seed)) + seed
            + struct.pack('<ii', 1, 5) + b'patch'
            + struct.pack('<ffffi', 15.5, 15.5, 16, 1, n)
            + struct.pack('<f', height) * (n * n) + b'\x01' * (n * n))


class RenderedFieldTests(unittest.TestCase):
    def test_path_replacement_does_not_change_authenticated_ground(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'height.bin'
            replacement = path.with_suffix('.replacement')
            original = archive(40)
            path.write_bytes(original)
            replacement.write_bytes(archive(90))
            path.with_suffix('.bin.source.json').write_text(json.dumps({
                'seed': SEED, 'surface': 'heightmap', 'producer': 'roads.field.request',
                'sha256': sha256(original).hexdigest(),
            }))
            open_path = Path.open

            @contextmanager
            def replace_after_read(current, *args, **kwargs):
                with open_path(current, *args, **kwargs) as stream:
                    yield stream
                    if current == path and stream.tell() == len(original) and replacement.exists():
                        replacement.replace(path)

            with patch.dict(os.environ, {'VH_SEED': SEED}), patch.object(Path, 'open', replace_after_read):
                physical = PhysicalFields.from_field(path)
                self.assertEqual(physical.vertex(0, 0), 40)
                with self.assertRaises(CoverageError):
                    physical.require_field(path)
