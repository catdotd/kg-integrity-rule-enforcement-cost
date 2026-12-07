"""Check uncertainty estimates, evidence parsing and violation identity comparison."""
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benchmark.analysis import report, witnesses, environment


class StatisticalTests(unittest.TestCase):
    def test_median_interval_uses_correct_order_statistics(self):
        self.assertEqual(report.median_interval(list(range(30, 0, -1))), [10, 21])
        with self.assertRaises(ValueError):
            report.median_interval(list(range(29)))

    def test_constant_paired_effect(self):
        observed = report.paired_effect([4.0]*30, [2.0]*30, draws=100)
        self.assertEqual(observed['approx_paired_bootstrap_difference_ci95_ms'], [2.0, 2.0])
        self.assertEqual(observed['approx_paired_bootstrap_ratio_ci95'], [2.0, 2.0])

    def test_bootstrap_reproducible_and_descriptive_blocks(self):
        a, b = list(range(10, 40)), list(range(5, 35))
        self.assertEqual(report.paired_effect(a, b, draws=100), report.paired_effect(a, b, draws=100))
        self.assertNotIn('approx_paired_bootstrap_ratio_ci95', report.descriptive_effect(a, b))

    def test_partial_and_wrong_count_samples_rejected(self):
        fields = ['sequence','phase','repetition','query_id','valid','violations','expected','client_elapsed_ms']
        rows = []
        for phase, count in [('warmup', 3), ('measured', 30)]:
            for i in range(1, count+1):
                rows.append(dict(sequence=len(rows)+1, phase=phase, repetition=i, query_id='R1',
                                 valid=True, violations=0, expected=0, client_elapsed_ms=1))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'raw.csv'
            def write(sample):
                with path.open('w', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields)
                    writer.writeheader(); writer.writerows(sample)
            write(rows)
            self.assertEqual(len(report.read_sample(path, ['R1'])['R1']), 30)
            write(rows[:-1])
            with self.assertRaises(ValueError):
                report.read_sample(path, ['R1'])
            rows[-1]['violations'] = 1
            write(rows)
            with self.assertRaises(ValueError):
                report.read_sample(path, ['R1'])

    def test_missing_server_fields_are_not_zero(self):
        rows = [{'client_elapsed_ms': '2', 'server_available_ms': '', 'server_consumed_ms': '1'}]*30
        value = report.describe(rows)
        self.assertIsNone(value['server_available_ms']['median_ms'])
        self.assertEqual(value['server_consumed_ms']['median_ms'], 1)
        self.assertAlmostEqual(value['median_ci_coverage'], .9572260547429323)


class WitnessTests(unittest.TestCase):
    def test_equal_counts_do_not_imply_equal_groups(self):
        a = witnesses.normalize('R4', [{'identifier':'abc','database':1,'nodes':[2,3]}])
        b = witnesses.normalize('R4', [{'identifier':'abc','database':1,'nodes':[2,4]}])
        with self.assertRaises(RuntimeError):
            witnesses.require_equal(a, b, 'R4')

    def test_unordered_collection_and_group_membership(self):
        a = dict(members=[1,2], compartments=[5], cellTypes=[], nodes=[7,8])
        b = dict(a, members=[2,1], nodes=[8,7])
        self.assertEqual(witnesses.normalize('R5',[a]), witnesses.normalize('R5',[b]))

    def test_relationship_multiplicity_preserved(self):
        a = dict(source=1,target=2,relationship={'rank':1})
        self.assertNotEqual(witnesses.normalize('R3',[a]), witnesses.normalize('R3',[a,a]))

    def test_all_detail_queries_return_identity_fields(self):
        for rule, query in witnesses.DETAIL_QUERIES.items():
            self.assertNotIn('AS violations',query,rule)
            self.assertIn('RETURN',query,rule)

    def test_reject_wrong_witness_count_and_updates(self):
        summary = SimpleNamespace(counters=SimpleNamespace(contains_updates=False,contains_system_updates=False))
        result = SimpleNamespace(data=lambda:[{'node':1}], consume=lambda:summary)
        session = SimpleNamespace(run=lambda q:result)
        with self.assertRaises(RuntimeError):
            witnesses.collect_witnesses(session,'R7')
        summary.counters.contains_updates=True
        with self.assertRaises(RuntimeError):
            witnesses.collect_witnesses(session,'R7',expected=1)


class EnvironmentTests(unittest.TestCase):
    def test_missing_mac_tools_do_not_invent_values(self):
        with patch.object(environment.platform,'system',return_value='Darwin'), \
             patch.object(environment,'command',return_value=None):
            observed=environment.machine_snapshot()
        self.assertIsNone(observed['physical_ram_bytes'])
        self.assertIsNone(observed['storage'])
        self.assertIsNone(observed['power'])
