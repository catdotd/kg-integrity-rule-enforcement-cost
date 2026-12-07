"""Regression tests for the benchmark runner. No database connection is needed."""
import copy
import csv
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock
from benchmark.configuration import CONFIG, ROOT, QUERIES, EXPECTED, verify_database
from benchmark.measurements import schedule, summarize, statistics_for
from benchmark.runner import execute_query
from benchmark.fixtures import check_empty, DATABASE


def database_info():
    """Construct a simulated database description from the reference configuration."""
    def row(values):
        return dict(zip(('name', 'type', 'entityType', 'labelsOrTypes', 'properties'), values))
    return {'release': [{'release': 98, 'checksum': CONFIG['checksum']}],
            'server_components': [{'versions': [CONFIG['server_version']], 'edition': 'enterprise'}],
            'node_counts': copy.deepcopy(CONFIG['node_counts']),
            'indexes': [dict(row(x), state='ONLINE', populationPercent=100) for x in CONFIG['indexes']],
            'constraints': [row(x) for x in CONFIG['constraints']]}


class ScheduleTests(unittest.TestCase):
    def test_baseline_has_expected_number_of_runs(self):
        counts = Counter((phase, name) for phase, _, name in schedule('baseline'))
        self.assertEqual(len(counts), 14)
        for rule in range(1, 8):
            self.assertEqual(counts['warmup', f'R{rule}'], 3)
            self.assertEqual(counts['measured', f'R{rule}'], 30)

    def test_rule_one_order_is_balanced(self):
        measured = [name for phase, _, name in schedule('r1-access') if phase == 'measured']
        self.assertEqual(len(measured), 60)
        self.assertEqual(measured[:4], ['R1', 'R1_scan', 'R1_scan', 'R1'])
        self.assertEqual(Counter(measured[::2]), {'R1': 15, 'R1_scan': 15})

    def test_rule_four_uses_same_query_in_both_configurations(self):
        self.assertEqual(list(schedule('r4-a')), list(schedule('r4-b')))
        self.assertEqual(len(list(schedule('r4-a'))), 33)


class StatisticsTests(unittest.TestCase):
    def test_known_sample(self):
        result = summarize([1, 2, 3])
        self.assertEqual(result['mean_ms'], 2)
        self.assertEqual(result['median_ms'], 2)
        self.assertEqual(result['sample_sd_ms'], 1)
        self.assertEqual(result['cv_pct'], 50)
        self.assertIsNone(result['approx_mean_ci95_ms'])

    def test_constant_full_sample(self):
        result = summarize([100] * 30)
        self.assertEqual(result['approx_mean_ci95_ms'], [100, 100])
        self.assertEqual(result['sample_sd_ms'], 0)

    def test_warmups_and_invalid_results_are_not_summarized(self):
        def row(phase, valid, value):
            return dict(phase=phase, valid=valid, client_elapsed_ms=value, query_id='R1')
        stats = statistics_for([row('warmup', True, 1000), row('measured', False, 999),
                                row('measured', True, 10), row('measured', True, 20)])
        self.assertEqual(stats['R1']['n'], 2)
        self.assertEqual(stats['R1']['mean_ms'], 15)


class ConfigurationTests(unittest.TestCase):
    def test_reference_configuration_passes(self):
        verify_database(database_info(), 'baseline')

    def test_rule_four_requires_index_only_in_configuration_b(self):
        info = database_info()
        with self.assertRaises(RuntimeError):
            verify_database(info, 'r4-b')
        index = dict(zip(('name', 'type', 'entityType', 'labelsOrTypes', 'properties'), CONFIG['rule_4_index']))
        info['indexes'].append(dict(index, state='ONLINE', populationPercent=100))
        verify_database(info, 'r4-b')
        with self.assertRaises(RuntimeError):
            verify_database(info, 'r4-a')

    def test_wrong_release_is_rejected(self):
        info = database_info()
        info['release'][0]['release'] = 97
        with self.assertRaises(RuntimeError):
            verify_database(info, 'baseline')

    def test_incomplete_index_is_rejected(self):
        info = database_info()
        info['indexes'][0]['state'] = 'POPULATING'
        with self.assertRaises(RuntimeError):
            verify_database(info, 'baseline')

    def test_missing_constraint_is_rejected(self):
        info = database_info()
        info['constraints'].pop()
        with self.assertRaises(RuntimeError):
            verify_database(info, 'baseline')

    def test_expected_counts_match_recorded_observations(self):
        with (ROOT / 'evidence/baseline_observations.csv').open() as stream:
            for row in csv.DictReader(stream):
                self.assertEqual(EXPECTED[f"R{row['rule']}"], int(row['violations']))
        self.assertEqual(len(QUERIES), 8)


class ExecutionTests(unittest.TestCase):
    def run_fake_query(self, records, updates=False):
        session = MagicMock()
        result = session.run.return_value
        result.__iter__.return_value = iter(records)
        result.consume.return_value = SimpleNamespace(
            counters=SimpleNamespace(contains_updates=updates, contains_system_updates=False),
            result_available_after=1, result_consumed_after=2)
        row = execute_query(session, 'R4', 'measured', 1, 1)
        session.run.assert_called_once_with(QUERIES['R4'])
        result.consume.assert_called_once()
        return row

    def test_valid_result_is_recorded(self):
        row = self.run_fake_query([{'violations': 9106}])
        self.assertTrue(row['valid'])
        self.assertGreaterEqual(row['client_elapsed_ms'], 0)

    def test_wrong_count_is_rejected(self):
        self.assertFalse(self.run_fake_query([{'violations': 0}])['valid'])

    def test_missing_or_multiple_records_are_rejected(self):
        for records in ([], [{'other': 9106}], [{'violations': 9106}] * 2):
            with self.subTest(records=records):
                self.assertFalse(self.run_fake_query(records)['valid'])

    def test_unexpected_write_is_rejected(self):
        self.assertFalse(self.run_fake_query([{'violations': 9106}], updates=True)['valid'])


class FixtureSafetyTests(unittest.TestCase):
    def test_wrong_database_is_rejected(self):
        session = MagicMock()
        session.run.return_value.single.return_value = {'name': 'neo4j'}
        with self.assertRaises(RuntimeError):
            check_empty(session)
        self.assertEqual(session.run.call_count, 1)

    def test_nonempty_database_is_rejected(self):
        session = MagicMock()
        session.run.return_value.single.side_effect = [{'name': DATABASE}, {'total': 1}]
        with self.assertRaises(RuntimeError):
            check_empty(session)
        self.assertEqual(session.run.call_count, 2)


if __name__ == '__main__':
    unittest.main()
