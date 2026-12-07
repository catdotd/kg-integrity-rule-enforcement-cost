"""Test database preparation and copy safeguards without starting Neo4j."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from benchmark.configuration import CONFIG, EXPECTED, verify_database
from benchmark.setup import copy_store, identifier, schema_commands, verify_rules
from test_benchmark import database_info


class PreparationTests(unittest.TestCase):
    def test_complete_schema_needs_no_changes(self):
        self.assertEqual(schema_commands(database_info()), [])

    def test_empty_schema_recreates_reference_definitions(self):
        info = database_info()
        info['constraints'] = []
        info['indexes'] = []
        commands = schema_commands(info)
        self.assertEqual(len(commands), 38)
        self.assertEqual(sum(c.startswith('CREATE CONSTRAINT') for c in commands), 23)
        self.assertEqual(sum(c.startswith('CREATE RANGE INDEX') for c in commands), 13)
        self.assertEqual(sum(c.startswith('CREATE LOOKUP INDEX') for c in commands), 2)
        self.assertTrue(all('DROP' not in c and 'REPLACE' not in c for c in commands))

    def test_missing_lookup_index_is_created(self):
        info = database_info()
        info['indexes'].pop()
        self.assertEqual(schema_commands(info), [
            'CREATE LOOKUP INDEX `rel_type_lookup_index` FOR ()-[r]-() ON EACH type(r)'])

    def test_different_generated_names_are_accepted(self):
        info = database_info()
        for row in info['constraints'] + info['indexes']:
            row['name'] = 'other_' + row['name']
        self.assertEqual(schema_commands(info), [])
        verify_database(info, 'baseline')

    def test_extra_index_blocks_preparation(self):
        info = database_info()
        info['indexes'].append(dict(name='unexpected', type='RANGE', entityType='NODE',
                                    labelsOrTypes=['DatabaseIdentifier'], properties=['identifier'],
                                    state='ONLINE', populationPercent=100))
        with self.assertRaises(RuntimeError):
            schema_commands(info)

    def test_wrong_release_blocks_preparation(self):
        info = database_info()
        info['release'][0]['release'] = 97
        with self.assertRaises(RuntimeError):
            schema_commands(info)

    def test_constraint_with_conflicting_index_is_not_replaced(self):
        info = database_info()
        info['constraints'].pop()
        with self.assertRaises(RuntimeError):
            schema_commands(info)

    def test_all_seven_validation_counts_are_checked(self):
        session = MagicMock()
        expected = {f'R{i}': EXPECTED[f'R{i}'] for i in range(1, 8)}
        session.run.return_value.data.side_effect = [[{'violations': v}] for v in expected.values()]
        self.assertEqual(verify_rules(session), expected)
        self.assertEqual(session.run.call_count, 7)

    def test_unexpected_validation_count_stops_verification(self):
        session = MagicMock()
        session.run.return_value.data.return_value = [{'violations': 999}]
        with self.assertRaises(RuntimeError):
            verify_rules(session)
        self.assertEqual(session.run.call_count, 1)


class CopyTests(unittest.TestCase):
    def test_invalid_database_names_are_rejected(self):
        for name in ('system', 'a', 'bad; DROP DATABASE neo4j', 'neo*'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                identifier(name)

    def test_source_cannot_be_destination(self):
        with self.assertRaises(ValueError):
            copy_store('unused', 'reactomeexperiment', 'reactomeexperiment', 'unused')

    def test_existing_archive_directory_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            admin = root / 'bin' / 'neo4j-admin'
            admin.parent.mkdir()
            admin.touch()
            with patch('benchmark.setup.subprocess.run') as run:
                with self.assertRaises(FileExistsError):
                    copy_store(admin, 'reactomesource', 'reactomeexperiment', root)
                run.assert_not_called()

    def test_copy_uses_dump_and_non_overwriting_load(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            admin = root / 'bin' / 'neo4j-admin'
            admin.parent.mkdir()
            admin.touch()
            folder = root / 'archive'

            def fake_admin(command, **kwargs):
                if command[2] == 'dump':
                    (folder / 'reactomesource.dump').write_bytes(b'test archive')
                else:
                    self.assertEqual(kwargs['stdin'].read(), b'test archive')

            with patch('benchmark.setup.subprocess.run', side_effect=fake_admin) as run:
                archive = copy_store(admin, 'reactomesource', 'reactomeexperiment', folder)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0].args[0][1:4], ['database', 'dump', 'reactomesource'])
                self.assertEqual(run.call_args_list[1].args[0][1:],
                                 ['database', 'load', 'reactomeexperiment', '--from-stdin', '--overwrite-destination=false'])
                self.assertTrue(archive.exists())


if __name__ == '__main__':
    unittest.main()
