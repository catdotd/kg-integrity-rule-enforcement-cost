"""Regression tests for the size-aware scalability workload."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from benchmark.experiments import scalability_run as run
from benchmark.configuration import QUERIES
from benchmark.integrity import save_checkpoint
from benchmark.runner import FIELDS


class ScalingTests(unittest.TestCase):
    def test_workload(self):
        self.assertEqual(sum(map(len,run.CONFIGURATIONS.values())),13)
        self.assertEqual(len(list(run.targeted.schedule())),66)
        self.assertEqual(13*3*2*30,2340)

    def test_fixed_scope_query_variants(self):
        params={'members':[1,2],'compartments':[3],'cellTypes':[],'anchor':1}
        direct=run.query_pair('R5','a',params)
        helper=run.query_pair('R5','d',params)
        self.assertEqual(direct['full'][0],QUERIES['R5'])
        self.assertNotIn('UNION',direct['targeted'][0])
        self.assertIn('WITH DISTINCT n',direct['targeted'][0])
        self.assertEqual(helper['targeted'][2]['descriptor'],',1,2|,3|')
        self.assertNotIn('descriptor',params)
        self.assertEqual(helper['full'][0],run.helpers.HELPER_COUNT['R5'])
        empty=run.query_pair('R5','a',dict(params,members=[],anchor=None))
        self.assertIn('NOT EXISTS',empty['targeted'][0])
        self.assertNotIn('UNION',empty['targeted'][0])

    def test_r4_and_r7_indexes_use_same_direct_queries(self):
        for rule,params in [('R4',{'identifier':'a','database':1}),('R7',{'node':1})]:
            self.assertEqual(run.query_pair(rule,'a',params),run.query_pair(rule,'b',params))

    def test_size_specific_schema(self):
        config={'release':[{'release':98}], 'server_components':[], 'node_counts':{'DatabaseObject':3},'constraints':[], 'indexes':[]}
        graph={'database':'small','configuration':config}
        session=MagicMock(); session.run.return_value.single.return_value={'name':'small'}
        with patch.object(run,'inspect_database',return_value=config):
            self.assertFalse(run.schema_check(session,graph,'R4','a'))
            with self.assertRaises(RuntimeError): run.schema_check(session,graph,'R4','b')
        name,kind,entity,labels,props=run.updates.index_definition('R4','b')
        index=dict(name=name,type=kind,entityType=entity,labelsOrTypes=labels,properties=props,state='ONLINE',populationPercent=100)
        with patch.object(run,'inspect_database',return_value=dict(config,indexes=[index])):
            self.assertTrue(run.schema_check(session,graph,'R4','b'))
            with self.assertRaises(RuntimeError): run.schema_check(session,graph,'R4','a')
        with patch.object(run,'inspect_database',return_value=dict(config,node_counts={'DatabaseObject':4})):
            with self.assertRaises(RuntimeError): run.schema_check(session,graph,'R4','a')

    def test_verify_modes_exact_members(self):
        queries=run.query_pair('R4','a',{'identifier':'a','database':1})
        expected=run.witnesses.normalize('R4',[{'identifier':'a','database':1,'nodes':[2,3]}])
        with patch.object(run.targeted,'read_rows',side_effect=[([{'violations':1}],None),([{'identifier':'a','database':1,'nodes':[2,4]}],None)]):
            with self.assertRaises(RuntimeError): run.verify_modes(None,'R4',queries,{'full':expected,'targeted':expected})

    def test_scope_requires_present_node(self):
        with patch.object(run.targeted,'read_rows',return_value=([{'matching_nodes':0}],None)):
            with self.assertRaises(RuntimeError): run.scope_characteristics(None,'R1',{'identifier':2})

    def test_r5_scope_population(self):
        params={'members':[1],'compartments':[],'cellTypes':[],'anchor':1}
        with patch.object(run.targeted,'read_rows',side_effect=[([{'matching_nodes':1}],None),([{'candidate_sets':3}],None)]) as read:
            got=run.scope_characteristics(None,'R5',params)
        self.assertEqual(got,{'matching_nodes':1,'candidate_sets':3,'member_cardinality':1})
        query=read.call_args_list[0].args[1]
        self.assertIn('RETURN count(DISTINCT n) AS matching_nodes',query)
        self.assertNotIn('occurrences',query)

    def test_checkpoint_rejects_modified_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); folder=root/'runs'/'example'; folder.mkdir(parents=True)
            sample=folder/'file'; sample.write_text('original')
            save_checkpoint(root/'scalability_small.json',{'status':'complete','size':'small','folder':'runs/example','provenance':{},'artifacts':run.checked_artifacts(folder)})
            self.assertEqual(run.verify_completed(root,'small',{}),folder)
            sample.write_text('changed')
            with self.assertRaises(RuntimeError): run.verify_completed(root,'small',{})

    def test_recovery_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); path=root/'runs'/'123_scalability_small'/'R4'/'d'/'operation.json'
            save_checkpoint(path,{'status':'active','size':'small','rule':'R4','configuration':'d','database':'small','provenance':{}})
            driver=MagicMock(); graph={'database':'small'}; calls=[]
            with patch.object(run,'verify_original',side_effect=lambda *a:calls.append('verify')),patch.object(run,'cleanup',side_effect=lambda *a:calls.append('cleanup')),patch.object(run,'verify_graph',side_effect=lambda *a:calls.append('final')):
                run.recover(driver,root,{'small':graph},{})
            self.assertEqual(calls,['verify','cleanup','final'])
            self.assertEqual(json.loads(path.read_text())['status'],'restored')

    def test_recovery_refuses_changed_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); path=root/'runs'/'123_scalability_small'/'R4'/'d'/'operation.json'
            save_checkpoint(path,{'status':'active','size':'small','rule':'R4','configuration':'d','database':'small','provenance':{}})
            with patch.object(run,'verify_original',side_effect=RuntimeError('changed')),patch.object(run,'cleanup') as cleanup:
                with self.assertRaises(RuntimeError): run.recover(MagicMock(),root,{'small':{'database':'small'}},{})
            cleanup.assert_not_called()
            self.assertEqual(json.loads(path.read_text())['status'],'active')

    def test_sample_analysis_retains_all_repetitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp); save_checkpoint(folder/'metadata.json',{'status':'complete','expected':{'full':7,'targeted':0}})
            with (folder/'raw_timings.csv').open('w',newline='') as f:
                writer=csv.DictWriter(f,fieldnames=FIELDS); writer.writeheader()
                for seq,(phase,i,mode) in enumerate(run.targeted.schedule(),1):
                    n=7 if mode=='full' else 0
                    writer.writerow(dict(sequence=seq,phase=phase,repetition=i,query_id=mode,client_elapsed_ms=10 if mode=='full' else 2,server_available_ms=0,server_consumed_ms=1,violations=n,expected=n,valid=True))
            result=run.targeted.analyze_case(folder)
            self.assertEqual(result['comparison']['median_ratio'],5)


if __name__=='__main__': unittest.main()
