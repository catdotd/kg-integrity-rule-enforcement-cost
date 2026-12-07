"""Test the timing runner with records that expose the driver's field lookup behavior."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from benchmark.configuration import EXPECTED, QUERIES
from benchmark.runner import execute_query

try:
    from neo4j import Record
except ImportError:
    Record = None


class SequenceRecord(tuple):
    """Represent a record whose membership test searches values, not field names."""

    def __new__(cls, fields):
        record = super().__new__(cls, fields.values())
        record.fields = dict(fields)
        return record

    def get(self, name, default=None):
        return self.fields.get(name, default)

    def __getitem__(self, name):
        if isinstance(name, str):
            return self.fields[name]
        return super().__getitem__(name)


class RecordContractTests(unittest.TestCase):
    def execute(self, records, rule='R1', updates=False):
        """Supply records without a server, and verify the full result is consumed."""
        session = MagicMock()
        result = session.run.return_value
        result.__iter__.return_value = iter(records)
        result.consume.return_value = SimpleNamespace(
            counters=SimpleNamespace(contains_updates=updates, contains_system_updates=False),
            result_available_after=1, result_consumed_after=2)
        row = execute_query(session, rule, 'warmup', 1, 1)
        session.run.assert_called_once_with(QUERIES[rule])
        result.consume.assert_called_once()
        return row

    def test_zero_count_with_sequence_membership(self):
        record = SequenceRecord({'violations': 0})
        self.assertNotIn('violations', record)
        row = self.execute([record])
        self.assertEqual(row['violations'], 0)
        self.assertTrue(row['valid'])

    def test_nonzero_count_with_sequence_membership(self):
        row = self.execute([SequenceRecord({'violations': 9106})], 'R4')
        self.assertEqual(row['violations'], 9106)
        self.assertTrue(row['valid'])

    def test_invalid_sequence_records_remain_invalid(self):
        for fields in ({'other': 0}, {'violations': None}, {'violations': False},
                       {'violations': 1}, {'violations': '0'}):
            with self.subTest(fields=fields):
                self.assertFalse(self.execute([SequenceRecord(fields)])['valid'])
        self.assertFalse(self.execute([])['valid'])
        self.assertFalse(self.execute([SequenceRecord({'violations': 0})] * 2)['valid'])
        self.assertFalse(self.execute([SequenceRecord({'violations': 0})], updates=True)['valid'])

    @unittest.skipIf(Record is None, 'Install requirements.txt to test the actual Neo4j Record class.')
    def test_actual_driver_records(self):
        """Use the installed driver itself to check every expected rule count."""
        for rule, expected in EXPECTED.items():
            with self.subTest(rule=rule):
                row = self.execute([Record([('violations', expected)])], rule)
                self.assertEqual(row['violations'], expected)
                self.assertTrue(row['valid'])
        for fields in ([('other', 0)], [('violations', None)], [('violations', False)]):
            with self.subTest(fields=fields):
                self.assertFalse(self.execute([Record(fields)])['valid'])


if __name__ == '__main__':
    unittest.main()
