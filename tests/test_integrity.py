"""Test graph comparisons, saved checkpoints and automated safety checks."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from benchmark.integrity import (canonical, file_digest, load_checkpoint,
                                 require_matching_graph, save_checkpoint,
                                 summarize_records, require_unique_node_ids,
                                 graph_fingerprint, FINGERPRINT_METHOD)
from benchmark.workflow import (access_evidence, checked_artifacts, stage_is_complete,
                                recover_index, accept_copy)
from benchmark.configuration import CONFIG
from benchmark.progress import configure_logging, logger
import contextlib
import io
from test_benchmark import database_info


class FingerprintTests(unittest.TestCase):
    def test_record_and_label_order_do_not_matter(self):
        first = {'identity': 1, 'labels': ['B', 'A'], 'properties': {'y': 1, 'x': [2, 3]}}
        second = {'identity': 2, 'labels': [], 'properties': {}}
        same = {'identity': 1, 'labels': ['A', 'B'], 'properties': {'x': [2, 3], 'y': 1}}
        self.assertEqual(summarize_records([first, second]), summarize_records([second, same]))

    def test_property_type_and_array_order_matter(self):
        self.assertNotEqual(canonical(True), canonical(1))
        self.assertNotEqual(canonical(1), canonical(1.0))
        self.assertNotEqual(canonical([1, 2]), canonical([2, 1]))

    def test_relationship_endpoint_and_duplicate_records_matter(self):
        edge = {'identity': 7, 'start': 1, 'end': 2, 'relationship_type': 'R', 'properties': {}}
        self.assertNotEqual(summarize_records([edge]), summarize_records([dict(edge, end=3)]))
        self.assertNotEqual(summarize_records([edge]), summarize_records([edge, edge]))

    def test_matching_graph_requires_fingerprints_and_counts(self):
        source = {'fingerprint': {'nodes': 'abc', 'relationships': 'def'}, 'violations': {'R1': 0}}
        require_matching_graph(source, source)
        for copy in ({'violations': source['violations']},
                     dict(source, fingerprint={'nodes': 'xyz'}), dict(source, violations={'R1': 1})):
            with self.assertRaises(RuntimeError):
                require_matching_graph(source, copy)

    def test_unrecognized_property_types_are_not_silently_ignored(self):
        with self.assertRaises(TypeError):
            canonical(object())


class PersistentIdentityTests(unittest.TestCase):
    def test_unique_node_identifier_check(self):
        tx = MagicMock()
        tx.run.return_value.single.return_value = {'total': 3, 'identified': 3, 'unique': 3}
        self.assertEqual(require_unique_node_ids(tx), 3)

    def test_missing_or_repeated_node_identifiers_stop_the_scan(self):
        tx = MagicMock()
        for counts in ({'total': 3, 'identified': 2, 'unique': 2},
                       {'total': 3, 'identified': 3, 'unique': 2}):
            with self.subTest(counts=counts):
                tx.run.return_value.single.return_value = counts
                with self.assertRaisesRegex(RuntimeError, 'unique dbId'):
                    require_unique_node_ids(tx)

    def test_node_identifier_must_be_an_integer(self):
        for identity in (None, '123', True):
            with self.subTest(identity=identity), self.assertRaisesRegex(RuntimeError, 'integer dbId'):
                summarize_records([{'identity': identity, 'labels': [], 'properties': {}}], 'nodes', 1)

    def test_missing_relationship_endpoint_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'integer dbId'):
            summarize_records([{'start': 1, 'end': None, 'relationship_type': 'R', 'properties': {}}],
                              'relationships', 1)

    def test_parallel_edges_are_not_collapsed(self):
        edge = {'start': 101, 'end': 102, 'relationship_type': 'R', 'properties': {'a': 1}}
        self.assertNotEqual(summarize_records([edge]), summarize_records([edge, edge]))
        self.assertNotEqual(summarize_records([edge]), summarize_records([dict(edge, start=102, end=101)]))

    def test_incomplete_scan_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'expected 2 records, scanned 1'):
            summarize_records([{'identity': 1, 'labels': [], 'properties': {}}], 'nodes', 2)

    def test_fingerprint_queries_use_persistent_identifiers(self):
        session = MagicMock()
        tx = session.begin_transaction.return_value.__enter__.return_value
        node_counts, rel_counts, nodes, relationships = [MagicMock() for _ in range(4)]
        node_counts.single.return_value = {'total': 2, 'identified': 2, 'unique': 2}
        rel_counts.single.return_value = {'total': 1}
        nodes.__iter__.return_value = iter([{'identity': 101, 'labels': ['A'], 'properties': {'dbId': 101}},
                                            {'identity': 102, 'labels': ['B'], 'properties': {'dbId': 102}}])
        relationships.__iter__.return_value = iter([{'start': 101, 'end': 102, 'relationship_type': 'R', 'properties': {}}])
        tx.run.side_effect = [node_counts, rel_counts, nodes, relationships]
        actual = graph_fingerprint(session)
        self.assertEqual(actual['method'], FINGERPRINT_METHOD)
        self.assertEqual(actual['nodes']['count'], 2)
        self.assertEqual(actual['relationships']['count'], 1)
        queries = [call.args[0] for call in tx.run.call_args_list]
        self.assertTrue(all('CYPHER 25' in q for q in queries))
        self.assertTrue(all('id(' not in q.lower() for q in queries))
        self.assertIn('n.dbId AS identity', queries[2])
        self.assertIn('a.dbId AS start, b.dbId AS end', queries[3])


class ProgressTests(unittest.TestCase):
    def test_progress_is_sent_to_terminal_and_file(self):
        # Restore any existing logging configuration so other tests stay independent.
        previous = list(logger.handlers)
        level, propagate = logger.level, logger.propagate
        for handler in previous:
            logger.removeHandler(handler)
        try:
            with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()) as terminal:
                path = Path(temp) / 'progress.log'
                configure_logging(path)
                summarize_records([{'identity': 1, 'labels': [], 'properties': {}}], 'nodes', 1)
                self.assertIn('1 / 1 (100.0%)', terminal.getvalue())
                self.assertIn('PASS: nodes fingerprint', path.read_text())
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for handler in previous:
                logger.addHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate


class CheckpointTests(unittest.TestCase):
    def test_complete_checkpoint_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            value = {'status': 'complete', 'count': 123}
            save_checkpoint(path, value)
            self.assertEqual(load_checkpoint(path), value)
            self.assertFalse(path.with_name('checkpoint.json.tmp').exists())

    def test_incomplete_checkpoint_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            save_checkpoint(path, {'status': 'pending'})
            with self.assertRaises(RuntimeError):
                load_checkpoint(path)

    def test_completed_stage_checks_artifacts_and_code(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'result'
            folder.mkdir()
            artifact = folder / 'raw.csv'
            artifact.write_text('measurement\n1\n')
            self.assertFalse(stage_is_complete(root, 'baseline', 'copy'))
            with patch('benchmark.workflow.source_hashes', return_value={'query': 'hash'}):
                save_checkpoint(root / 'baseline.json', {'status': 'complete', 'copy_sha256': 'copy',
                                'code_sha256': {'query': 'hash'}, 'folder': 'result',
                                'artifacts': checked_artifacts(folder)})
                self.assertTrue(stage_is_complete(root, 'baseline', 'copy'))
                with self.assertRaises(RuntimeError):
                    stage_is_complete(root, 'baseline', 'wrong-copy')
                artifact.write_text('measurement\n2\n')
                with self.assertRaises(RuntimeError):
                    stage_is_complete(root, 'baseline', 'copy')


class AccessTests(unittest.TestCase):
    def profile(self, folder, name, op, args):
        (folder / f'{name}_profile.json').write_text(json.dumps({'profile': {'operatorType': 'ProduceResults',
            'children': [{'operatorType': op, 'args': {'Details': args}, 'children': []}]}}))

    def test_rule_one_access_methods_are_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.profile(root, 'R1', 'NodeIndexScan', 'n:DatabaseObject(dbId)')
            self.profile(root, 'R1_scan', 'NodeByLabelScan', 'n:DatabaseObject')
            self.assertIn('indexed', access_evidence(root, 'r1-access'))
            self.profile(root, 'R1', 'NodeByLabelScan', 'n:DatabaseObject')
            with self.assertRaises(RuntimeError):
                access_evidence(root, 'r1-access')

    def test_rule_four_index_nonuse_is_a_valid_observation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.profile(root, 'R4', 'NodeByLabelScan', 'n:DatabaseIdentifier')
            self.assertFalse(access_evidence(root, 'r4-b')['identifier_index_used'])
            self.profile(root, 'R4', 'NodeIndexScan', 'n:DatabaseIdentifier(identifier)')
            self.assertTrue(access_evidence(root, 'r4-b')['identifier_index_used'])
            with self.assertRaises(RuntimeError):
                access_evidence(root, 'r4-a')


class RecoveryTests(unittest.TestCase):
    def indexed_info(self):
        info = database_info()
        index = dict(zip(('name', 'type', 'entityType', 'labelsOrTypes', 'properties'), CONFIG['rule_4_index']))
        info['indexes'].append(dict(index, state='ONLINE', populationPercent=100))
        return info

    def test_recovery_refuses_unowned_index(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_checkpoint(root / 'copy.json', {'status': 'complete'})
            with patch('benchmark.workflow.inspect_database', return_value=self.indexed_info()), \
                    patch('benchmark.workflow.set_index') as operation:
                with self.assertRaises(RuntimeError):
                    recover_index(MagicMock(), {'database': 'reactomeexperiment'}, root)
                operation.assert_not_called()

    def test_recovery_removes_only_recorded_index_after_graph_check(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_checkpoint(root / 'copy.json', {'status': 'complete'})
            save_checkpoint(root / 'runs' / 'sample_r4_comparison' / 'index_operation.json', {
                'status': 'pending', 'copy_sha256': file_digest(root / 'copy.json'), 'index': CONFIG['rule_4_index']})
            snap = {'fingerprint': {'nodes': 'a', 'relationships': 'b'}, 'violations': {'R1': 0}}
            driver = MagicMock()
            with patch('benchmark.workflow.inspect_database', return_value=self.indexed_info()), \
                    patch('benchmark.workflow.snapshot', return_value=snap), \
                    patch('benchmark.workflow.set_index') as operation:
                recover_index(driver, {'database': 'reactomeexperiment', 'snapshot': snap}, root)
                operation.assert_called_once_with(driver, 'reactomeexperiment', False)


if __name__ == '__main__':
    unittest.main()
