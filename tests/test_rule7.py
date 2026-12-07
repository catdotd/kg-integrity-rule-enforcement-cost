"""Verify the Rule 7 experiment, including its timing, safety and restart behavior."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benchmark.configuration import QUERIES, EXPECTED, WARMUPS, REPETITIONS
from benchmark.experiments import rule7 as r7
from benchmark.integrity import file_digest, save_checkpoint
from benchmark.runner import source_hashes
from benchmark.workflow import checked_artifacts
from test_benchmark import database_info
from test_driver_records import SequenceRecord


def extra_index():
    return dict(zip(('name', 'type', 'entityType', 'labelsOrTypes', 'properties'), r7.INDEX),
                state='ONLINE', populationPercent=100)


class SchemaTests(unittest.TestCase):
    def test_exact_index_is_the_only_allowed_addition(self):
        info = database_info()
        self.assertFalse(r7.index_state(info))
        info['indexes'].append(extra_index())
        self.assertTrue(r7.index_state(info))
        for field, value in [('properties', ['dbId']), ('state', 'POPULATING'), ('populationPercent', 99)]:
            with self.subTest(field=field):
                modified = database_info()
                modified['indexes'].append(dict(extra_index(), **{field: value}))
                with self.assertRaises(RuntimeError):
                    r7.index_state(modified)
        info['indexes'].pop(0)
        with self.assertRaises(RuntimeError):
            r7.index_state(info)

    def test_unexpected_index_name_is_rejected(self):
        info = database_info()
        info['indexes'].append(dict(extra_index(), name='different_index'))
        with self.assertRaises(RuntimeError):
            r7.index_state(info)

    def test_index_nonuse_is_a_valid_result(self):
        scan = {'operatorType': 'NodeByLabelScan', 'args': {'Details': 'n:DatabaseObject'}}
        index = {'operatorType': 'NodeIndexScan', 'args': {'Details': 'RANGE INDEX n:DatabaseObject(speciesName)'}}
        self.assertFalse(r7.access_evidence(scan, True)['species_name_index_used'])
        self.assertTrue(r7.access_evidence(index, True)['species_name_index_used'])
        with self.assertRaises(RuntimeError):
            r7.access_evidence(index, False)


class Result:
    """Simulate the Neo4j result API, including sequence-style records."""
    def __init__(self, fields, profile=None):
        self.fields = fields
        self.summary = SimpleNamespace(profile=profile, plan=None,
            result_available_after=1, result_consumed_after=2,
            counters=SimpleNamespace(contains_updates=False, contains_system_updates=False))

    def __iter__(self):
        return iter([SequenceRecord(self.fields)])

    def single(self):
        return SequenceRecord(self.fields)

    def data(self):
        return self.fields if isinstance(self.fields, list) else [self.fields]

    def consume(self):
        return self.summary


class SimulatedServer:
    """Respond to the real experiment code while recording its database operations."""
    def __init__(self):
        self.indexed = False
        self.operations = []
        self.executions = []
        self.fail_indexed_timing = False
        self.graph = {'fingerprint': {'nodes': 'node-hash', 'relationships': 'edge-hash'},
                      'violations': {f'R{i}': EXPECTED[f'R{i}'] for i in range(1, 8)}}

    def session(self, database, **kwargs):
        if database not in ('neo4j', 'system'):
            raise AssertionError(f'Unexpected database: {database}')
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def info(self):
        info = database_info()
        if self.indexed:
            info['indexes'].append(extra_index())
        return info

    def run(self, query, **parameters):
        for rule, detail in r7.witnesses.DETAIL_QUERIES.items():
            if query == detail:
                return Result([{"node": i} for i in range(EXPECTED[rule])])
        if query.startswith('CALL db.info()'):
            return Result({'name': 'neo4j'})
        if query == r7.CREATE:
            if self.indexed:
                raise AssertionError('Duplicate index creation')
            self.operations.append('create')
            self.indexed = True
            return Result({})
        if query == r7.DROP:
            if not self.indexed:
                raise AssertionError('Missing index')
            self.operations.append('drop')
            self.indexed = False
            return Result({})
        if query == 'CALL db.awaitIndexes(600)':
            return Result({})
        if query == QUERIES['R7'].replace('CYPHER 25\n', 'CYPHER 25 PROFILE\n', 1):
            self.executions.append(('profile', self.indexed))
            op = 'NodeIndexScan' if self.indexed else 'NodeByLabelScan'
            return Result({'violations': 0}, {'operatorType': op, 'args': {'Details': 'n:DatabaseObject(speciesName)'}})
        if query == QUERIES['R7']:
            self.executions.append(('timing', self.indexed))
            return Result({'violations': 1 if self.indexed and self.fail_indexed_timing else 0})
        raise AssertionError(f'Unexpected query: {query}')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        self.args = SimpleNamespace(uri='neo4j://127.0.0.1:7687')
        self.server = SimulatedServer()
        hashes = source_hashes()
        source = {'status': 'complete', 'code_sha256': hashes, 'snapshot': self.server.graph,
                  'uri': self.args.uri, 'database': 'neo4j'}
        save_checkpoint(self.workspace / 'source.json', source)
        copy = dict(source, instance='experimental', source_sha256=file_digest(self.workspace / 'source.json'))
        save_checkpoint(self.workspace / 'copy.json', copy)
        self.copy = copy
        self.copy_hash = file_digest(self.workspace / 'copy.json')
        for stage in ('baseline', 'r1_access', 'r4_comparison'):
            folder = self.workspace / 'runs' / stage
            folder.mkdir(parents=True)
            (folder / 'result.txt').write_text('Completed sample')
            save_checkpoint(self.workspace / f'{stage}.json', {'status': 'complete', 'code_sha256': hashes,
                'copy_sha256': self.copy_hash, 'folder': str(folder.relative_to(self.workspace)),
                'artifacts': checked_artifacts(folder)})
        # Simulate the server and fingerprint scans, not the experiment's timing or index control.
        for name, replacement in [('inspect_database', lambda session: self.server.info()),
                                  ('snapshot', lambda driver, database: self.server.graph),
                                  ('fixtures', lambda driver: None),
                                  ('indexed_snapshot', lambda driver, database: self.server.graph)]:
            patcher = patch.object(r7, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(r7.environment, 'capture', return_value={'test': 'simulated environment'})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('builtins.input', return_value='experimental')
        patcher.start()
        self.addCleanup(patcher.stop)
        # The real driver is optional for offline tests. Its field behavior is tested separately.
        try:
            import neo4j
        except ImportError:
            import sys
            patcher = patch.dict(sys.modules, {'neo4j': SimpleNamespace(READ_ACCESS='READ', __version__='simulated')})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_sequence_and_resume(self):
        r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, ['create', 'drop'])
        self.assertFalse(self.server.indexed)
        checkpoint = json.loads((self.workspace / 'r7_comparison.json').read_text())
        self.assertEqual(checkpoint['status'], 'complete')
        self.assertEqual(checkpoint['experiment_sha256'], r7.experiment_hashes())
        folder = self.workspace / checkpoint['folder']
        self.assertEqual(checkpoint['artifacts'], checked_artifacts(folder))
        self.assertTrue((folder / 'baseline_witnesses.json').exists())
        for suite in ('r7-a', 'r7-b'):
            self.assertEqual(json.loads((folder / suite / 'violation_witnesses.json').read_text())['witnesses'], [])
        for suite in ('r7-a', 'r7-b'):
            with (folder / suite / 'raw_timings.csv').open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), WARMUPS + REPETITIONS)
            self.assertEqual(sum(row['phase'] == 'measured' for row in rows), REPETITIONS)
            self.assertTrue(all(row['valid'] == 'True' and row['violations'] == '0' for row in rows))
            self.assertEqual(json.loads((folder / suite / 'summary.json').read_text())['R7']['n'], REPETITIONS)
        self.assertEqual(self.server.executions, [('profile', False)] + [('timing', False)] * 33 +
                         [('profile', True)] + [('timing', True)] * 33)
        r7.run(self.server, self.args, self.workspace)
        self.assertEqual(len(self.server.executions), 68)
        self.assertEqual(self.server.operations, ['create', 'drop'])

    def test_unexpected_violation_restores_schema_and_retains_partial_run(self):
        self.server.fail_indexed_timing = True
        with self.assertRaisesRegex(RuntimeError, 'Unexpected result'):
            r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, ['create', 'drop'])
        self.assertFalse((self.workspace / 'r7_comparison.json').exists())
        partial = list(self.workspace.glob('runs/*_r7_comparison/r7-b/metadata.json'))
        self.assertEqual(len(partial), 1)
        self.assertEqual(json.loads(partial[0].read_text())['status'], 'incomplete')
        self.server.fail_indexed_timing = False
        r7.run(self.server, self.args, self.workspace)
        self.assertTrue((self.workspace / 'r7_comparison.json').exists())
        self.assertTrue(partial[0].exists())

    def test_unowned_index_is_not_removed(self):
        self.server.indexed = True
        with self.assertRaisesRegex(RuntimeError, 'unexpected Rule 7 index'):
            r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, [])

    def test_owned_interrupted_index_is_recovered(self):
        self.server.indexed = True
        save_checkpoint(self.workspace / 'runs/interrupted_r7_comparison/index_operation.json',
                        dict(r7.journal_data(self.copy_hash), status='pending'))
        r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, ['drop', 'create', 'drop'])

    def test_modified_previous_result_blocks_experiment(self):
        (self.workspace / 'runs/baseline/result.txt').write_text('Modified result')
        with self.assertRaisesRegex(RuntimeError, 'missing or modified'):
            r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, [])

    def test_modified_new_result_blocks_resume(self):
        r7.run(self.server, self.args, self.workspace)
        checkpoint = json.loads((self.workspace / 'r7_comparison.json').read_text())
        (self.workspace / checkpoint['folder'] / 'r7-a/summary.json').write_text('{}')
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, ['create', 'drop'])

    def test_wrong_server_confirmation_blocks_database_writes(self):
        with patch('builtins.input', return_value='reference'):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                r7.run(self.server, self.args, self.workspace)
        self.assertEqual(self.server.operations, [])


if __name__ == '__main__':
    unittest.main()
