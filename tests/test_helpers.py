"""Check exact helper encoding, validation schedules, and restoration safeguards."""
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from benchmark.experiments import helpers as h
from benchmark.configuration import EXPECTED, QUERIES, REPETITIONS, WARMUPS
from benchmark.integrity import save_checkpoint, load_checkpoint
from benchmark.runner import FIELDS
from benchmark.analysis import report
from test_benchmark import database_info
from test_rule7 import Result


class SemanticsTests(unittest.TestCase):
    def test_sets_are_order_independent_and_remove_duplicates(self):
        self.assertEqual(h.encode_sets([502,501,501],[504],[]), ',501,502|,504|')
        self.assertEqual(h.encode_sets([],[],[]), '||')

    def test_collection_boundaries_and_integer_boundaries_are_preserved(self):
        values = [h.encode_sets([1,23],[],[]), h.encode_sets([12,3],[],[]),
                  h.encode_sets([1],[23],[]), h.encode_sets([1],[],[23])]
        self.assertEqual(len(set(values)), 4)
        with self.assertRaises(ValueError):
            h.encode_sets([True],[],[])

    def test_reference_is_null_without_typed_target_and_rejects_multiple_targets(self):
        self.assertIsNone(h.expected_value('R4', {'targets': []}))
        self.assertEqual(h.expected_value('R4', {'targets': [42]}),42)
        with self.assertRaises(RuntimeError):
            h.expected_value('R4', {'targets': [42,43]})

    def test_configuration_matrix_has_no_artificial_direct_set_index(self):
        self.assertEqual(h.CONFIGURATIONS['R4'], ('a','b','c','d'))
        self.assertEqual(h.CONFIGURATIONS['R5'], ('a','c','d'))
        self.assertEqual(sum(map(len,h.CONFIGURATIONS.values()))*REPETITIONS,210)
        self.assertEqual(sum(map(len,h.CONFIGURATIONS.values()))*WARMUPS,21)
        for rule in h.STAGES:
            self.assertIn('IN TRANSACTIONS OF 10000 ROWS',h.materialize_query(rule))
            self.assertNotIn('IN TRANSACTIONS',h.materialize_query(rule,False))
            self.assertIn('RETURN count(*) AS violations',h.HELPER_COUNT[rule])

    def test_helper_query_retains_zero_count_from_driver_record(self):
        session=MagicMock()
        session.run.return_value=Result({'violations':EXPECTED['R4']})
        row=h.execute_timed(session,h.HELPER_COUNT['R4'],'R4','measured',1,1)
        self.assertTrue(row['valid'])
        self.assertEqual(row['violations'],EXPECTED['R4'])
        session.run.assert_called_once_with(h.HELPER_COUNT['R4'])
        session.run.return_value=Result({'violations':None})
        self.assertFalse(h.execute_timed(session,h.HELPER_COUNT['R4'],'R4','measured',1,1)['valid'])

    def test_value_verification_checks_every_candidate(self):
        session=MagicMock()
        session.run.return_value=Result({'node':1,'targets':[42],'stored':42})
        with patch.object(h,'population',return_value=1),patch.object(h,'property_count',return_value=0):
            self.assertEqual(h.verify_values(session,'R4')['populated'],1)
            session.run.return_value=Result({'node':1,'targets':[42],'stored':43})
            with self.assertRaises(RuntimeError):
                h.verify_values(session,'R4')
            session.run.return_value=Result({'node':1,'targets':[42],'stored':True})
            with self.assertRaises(RuntimeError):
                h.verify_values(session,'R4')
        with patch.object(h,'population',return_value=2),patch.object(h,'property_count',return_value=0):
            session.run.return_value=Result({'node':1,'targets':[42],'stored':42})
            with self.assertRaises(RuntimeError):
                h.verify_values(session,'R4')


class SchemaTests(unittest.TestCase):
    def test_only_expected_index_is_accepted(self):
        session=MagicMock()
        session.run.return_value=Result({'name':'neo4j'})
        info=database_info()
        row=dict(zip(('name','type','entityType','labelsOrTypes','properties'),h.INDEXES['R4']['d']),state='ONLINE',populationPercent=100)
        info['indexes'].append(row)
        with patch.object(h,'inspect_database',return_value=info):
            self.assertEqual(h.check_schema(session,'neo4j','R4','d')[1],'d')
            with self.assertRaises(RuntimeError):
                h.check_schema(session,'neo4j','R4','a')
            row['state']='FAILED'
            with self.assertRaises(RuntimeError):
                h.check_schema(session,'neo4j','R4','d')
            self.assertEqual(h.check_schema(session,'neo4j','R4',recovery=True)[1],'d')
            row['properties']=['dbId']
            with self.assertRaises(RuntimeError):
                h.check_schema(session,'neo4j','R4',recovery=True)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.workspace=Path(self.temp.name)
        self.driver=MagicMock()
        self.copy={'database':'neo4j','snapshot':{'fingerprint':{'example':'a'},'violations':{}}}
        self.args=SimpleNamespace(uri='neo4j://localhost:7687',conditions=None)

    def test_unowned_properties_are_not_removed(self):
        with patch.object(h,'check_schema',return_value=({},None)),patch.object(h,'property_count',side_effect=[1,0]),patch.object(h,'remove_helpers') as remove:
            with self.assertRaises(RuntimeError):
                h.recover(self.driver,self.workspace,self.copy,'hash','R4')
            remove.assert_not_called()

    def test_recovery_checks_projection_before_removing_owned_properties(self):
        journal=self.workspace/'runs'/'attempt_r4_helpers'/'operation.json'
        save_checkpoint(journal,dict(h.operation_identity('hash','R4'),status='active'))
        with patch.object(h,'check_schema',return_value=({},'d')),patch.object(h,'property_count',side_effect=[1,0]),patch.object(h,'projected_snapshot',return_value={'fingerprint':{'example':'different'},'violations':{}}),patch.object(h,'remove_helpers') as remove,patch.object(h,'drop_index') as drop:
            with self.assertRaises(RuntimeError):
                h.recover(self.driver,self.workspace,self.copy,'hash','R4')
            remove.assert_not_called(); drop.assert_not_called()
        with patch.object(h,'check_schema',return_value=({},'d')),patch.object(h,'property_count',side_effect=[1,0]),patch.object(h,'projected_snapshot',return_value=self.copy['snapshot']),patch.object(h,'snapshot',return_value=self.copy['snapshot']),patch.object(h,'remove_helpers') as remove,patch.object(h,'drop_index') as drop:
            h.recover(self.driver,self.workspace,self.copy,'hash','R4')
            remove.assert_called_once(); drop.assert_called_once()
        self.assertEqual(load_checkpoint_status(journal),'restored')

    def test_complete_rule_workflow_order_and_checkpoints(self):
        for rule in h.STAGES:
            calls=[]
            def config(driver,args,copy,folder,rule,config,expected):
                calls.append(config); folder.mkdir(); (folder/'result').write_text('valid')
            with patch.object(h,'recover',return_value=[]),patch.object(h,'snapshot',return_value=self.copy['snapshot']),patch.object(h,'property_count',return_value=0),patch.object(h,'precondition'),patch.object(h,'fixture_check',return_value={'status':'complete'}),patch.object(h,'run_configuration',side_effect=config),patch.object(h,'create_index',return_value={}),patch.object(h,'drop_index'),patch.object(h,'check_schema'),patch.object(h,'scalar',return_value=10),patch.object(h,'population',return_value=10),patch.object(h,'verify_values',return_value={}),patch.object(h,'remove_helpers',return_value=10):
                self.assertTrue(h.run_rule(self.driver,self.args,self.workspace,self.copy,'hash',rule,[]))
            self.assertEqual(calls,list(h.CONFIGURATIONS[rule]))
            self.assertTrue(h.verify_completed(self.workspace,rule,'hash'))
            checkpoint=load_checkpoint(self.workspace/f'{h.STAGES[rule]}.json')
            (self.workspace/checkpoint['folder']/'a'/'result').write_text('changed')
            with self.assertRaises(RuntimeError):
                h.verify_completed(self.workspace,rule,'hash')

    def test_configuration_writes_complete_timing_sample_and_verifies_identities(self):
        folder=self.workspace/'a'; rule='R4'
        def timed(session,query,rule,phase,i,seq):
            return dict(zip(FIELDS,[seq,phase,i,rule,'time',1.0,0,1,EXPECTED[rule],EXPECTED[rule],True]))
        session=self.driver.session.return_value.__enter__.return_value
        session.run.return_value=Result({'violations':EXPECTED[rule]},profile={'operatorType':'NodeByLabelScan','args':{'Details':'n'}})
        import sys
        from unittest.mock import patch as mock_patch
        # No live Neo4j connection is required for this orchestration test.
        fake=SimpleNamespace(READ_ACCESS='READ',__version__='test')
        with mock_patch.dict(sys.modules,{'neo4j':fake}),patch.object(h,'check_schema',return_value=({},None)),patch.object(h,'property_count',return_value=0),patch.object(h.witnesses,'collect_witnesses',return_value=[]),patch.object(h.environment,'capture',return_value={}),patch.object(h,'execute_timed',side_effect=timed):
            h.run_configuration(self.driver,self.args,self.copy,folder,rule,'a',[])
        rows=report.read_sample(folder/'raw_timings.csv',[rule])[rule]
        self.assertEqual(len(rows),30)
        self.assertEqual(load_checkpoint(folder/'metadata.json')['status'],'complete')


def load_checkpoint_status(path):
    import json
    return json.loads(path.read_text())['status']
