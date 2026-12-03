"""A road Census reads a zone only after native generation is confirmed."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from live import PostconditionFailed
import precensus


def generation_failure(zone=(-18, 13)):
    exc = PostconditionFailed('native generation left no zone controller')
    exc.checks = [{'check': 'zone_ctrl', 'want': 1, 'got': 0,
                   'ungenerated': [list(zone)], 'ok': False}]
    return exc


class CensusZoneReadinessTest(unittest.TestCase):
    def setUp(self):
        self.generation = Mock()
        self.reader = Mock()
        clear = SimpleNamespace(list_box=self.reader)
        context = patch.object(precensus, '_clear', return_value=clear)
        context.start()
        self.addCleanup(context.stop)

    def survey(self):
        return precensus.survey(None, None, cells=[(-72, 52)], progress=False,
                                builder=SimpleNamespace(emit=self.generation),
                                world='Fixture', seed='Fixture')

    def test_transient_generation_failure_recovers_before_observing_cells(self):
        seen_ready = False
        failure = generation_failure()

        def generate(op, **call):
            nonlocal seen_ready
            self.assertEqual(op, 'zones_generate')
            self.assertEqual(call['params']['zones'], [[-18, 13]])
            self.assertEqual(call['expect'], {'zone_ctrl': 1})
            self.assertFalse(call['params'].get('empty'))
            if self.generation.call_count == 1:
                raise failure
            seen_ready = True

        def read(*_args):
            self.assertTrue(seen_ready, 'ungenerated content cannot be measured as empty')
            return {}, [], 1, 'fixture'

        self.generation.side_effect = generate
        self.reader.side_effect = read
        census = self.survey()
        self.assertEqual(census.cells, [(-72, 52)])
        self.assertEqual(census.failed_reads, [])
        self.assertIn('-18,13', census.zones_censused_utc)
        self.reader.assert_called()
        self.assertEqual(self.generation.call_count, 2)

    def test_persistent_native_refusal_never_reads_the_zone(self):
        first, last = generation_failure(), generation_failure()
        self.generation.side_effect = [first, last]
        with self.assertRaises(PostconditionFailed) as raised:
            self.survey()
        self.assertIs(raised.exception, last)
        self.reader.assert_not_called()

    def test_failure_for_a_different_zone_does_not_retry_or_read(self):
        self.generation.side_effect = generation_failure((-17, 13))
        with self.assertRaises(PostconditionFailed):
            self.survey()
        self.generation.assert_called_once()
        self.reader.assert_not_called()
