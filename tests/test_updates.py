"""Regression tests for controlled committed updates and recovery guards."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch
from benchmark.analysis import witnesses
from benchmark.experiments import updates as u, targeted, helpers
from benchmark.integrity import save_checkpoint


def case(rule, before, after, metadata=None):
    return {'rule':rule,'node':999,'before':before,'after':after,'metadata':metadata or {},'database':'neo4j'}


def state(rule, edges=(), **extra):
    return u.state(rule,dict(dbId=999,benchmarkUpdateOwner='controlled-update-'+rule,**extra),list(edges))


def baseline():
    return {r:[] for r in u.CONFIGURATIONS}


class UpdateSemantics(unittest.TestCase):
    def test_matrix_and_schedule(self):
        self.assertEqual(sum(map(len,u.CONFIGURATIONS.values())),13)
        self.assertEqual(len(list(u.schedule())),33)
        self.assertEqual(u.CONFIGURATIONS['R4'],('a','b','c','d'))
        self.assertEqual(u.CONFIGURATIONS['R5'],('a','c','d'))

    def test_r4_group_membership_and_helper(self):
        r='R4'; b=baseline()
        b[r]=witnesses.normalize(r,[dict(identifier='x',database=10,nodes=[1,2]),dict(identifier='z',database=20,nodes=[4,5])])
        c=case(r,state(r,identifier='x'),state(r,[u.edge('referenceDatabase',10,owned=True)],identifier='x'))
        self.assertEqual(u.raw_witnesses(r,c,b,'before'),b[r])
        actual=u.raw_witnesses(r,c,b,'after')
        self.assertEqual(actual,witnesses.normalize(r,[dict(identifier='x',database=10,nodes=[1,2,999]),dict(identifier='z',database=20,nodes=[4,5])]))
        self.assertNotIn(helpers.REF,u.helper_state(r,'d',c['before'])['properties'])
        self.assertEqual(u.helper_state(r,'d',c['after'])['properties'][helpers.REF],10)
        self.assertEqual(u.expected_scopes(c,'before'),[])
        self.assertEqual(u.expected_scopes(c,'after'),[dict(identifier='x',database=10)])

    def test_r5_old_and_new_group_membership(self):
        r='R5'; b=baseline()
        a=dict(members=[1],compartments=[7],cellTypes=[],nodes=[20,21])
        d=dict(members=[1,2],compartments=[7],cellTypes=[],nodes=[30,31,32])
        b[r]=witnesses.normalize(r,[a,d])
        old=[u.edge('hasMember',1),u.edge('compartment',7)]
        c=case(r,state(r,old),state(r,old+[u.edge('hasMember',2,owned=True)]),{'before_group':[20,21],'after_group':[30,31,32]})
        self.assertEqual(u.raw_witnesses(r,c,b,'before'),witnesses.normalize(r,[dict(a,nodes=[20,21,999]),d]))
        self.assertEqual(u.raw_witnesses(r,c,b,'after'),witnesses.normalize(r,[a,dict(d,nodes=[30,31,32,999])]))
        self.assertEqual(u.helper_state(r,'d',c['after'])['properties'][helpers.SETS],',1,2|,7|')
        self.assertEqual(len(u.union_scopes(u.expected_scopes(c,'before'),u.expected_scopes(c,'after'))),2)

    def test_r5_singleton_old_group_becomes_violation(self):
        r='R5';b=baseline();old=[u.edge('hasMember',1)]
        c=case(r,state(r,old),state(r,old+[u.edge('hasMember',2,owned=True)]),{'before_group':[20],'after_group':[30,31]})
        self.assertEqual(u.raw_witnesses(r,c,b,'before'),witnesses.normalize(r,[dict(members=[1],compartments=[],cellTypes=[],nodes=[20,999])]))

    def test_affected_cycle_has_both_endpoints(self):
        r='R6';c=case(r,state(r,[u.edge('hasEvent',1,'in')]),state(r,[u.edge('hasEvent',1,'in'),u.edge('hasEvent',1,owned=True)]))
        self.assertEqual(u.expected_scopes(c,'after'),[{'node':1},{'node':999}])
        self.assertEqual(u.raw_witnesses(r,c,baseline(),'after'),witnesses.normalize(r,[{'node':1},{'node':999}]))

    def test_other_violation_predictions(self):
        for r in ['R2','R3','R7']:
            c=case(r,state(r,[u.edge('referenceDatabase',10)]),state(r,[u.edge('referenceDatabase',10),u.edge('referenceDatabase',10,owned=True)]))
            self.assertEqual(u.raw_witnesses(r,c,baseline(),'before'),[])
            self.assertEqual(len(u.raw_witnesses(r,c,baseline(),'after')),1)

    def test_r5_query_dispatch_removes_global_fallback(self):
        p=targeted.scope('R5',dict(members=[1,2],compartments=[],cellTypes=[]))
        q,d,params=u.query_variant('R5','a',p)
        self.assertNotIn('UNION',q);self.assertNotIn('NOT EXISTS',q);self.assertIn('$anchor',q)
        p=targeted.scope('R5',dict(members=[],compartments=[],cellTypes=[]))
        q,d,params=u.query_variant('R5','a',p)
        self.assertIn('NOT EXISTS',q);self.assertNotIn('$anchor',q)
        q,d,params=u.query_variant('R5','d',p)
        self.assertIn('benchmarkSetDescriptor = $descriptor',q);self.assertEqual(params['descriptor'],'||')

    def test_exact_result_checks_reject_wrong_count_or_update(self):
        c=case('R1',None,state('R1'));p=u.scope_plan('R1','a',u.expected_scopes(c,'after'),[])
        summary=SimpleNamespace(counters=SimpleNamespace(contains_updates=False,contains_system_updates=False),result_available_after=1,result_consumed_after=2)
        self.assertEqual(u.verify_plan('R1',p,[([{'violations':0}],summary)]),(0,1,2))
        with self.assertRaises(RuntimeError): u.verify_plan('R1',p,[([{'violations':1}],summary)])
        summary.counters.contains_updates=True
        with self.assertRaises(RuntimeError): u.verify_plan('R1',p,[([{'violations':0}],summary)])

    def test_update_and_inverse_use_owned_edge_only(self):
        r='R4';c=case(r,state(r,identifier='x'),state(r,[u.edge('referenceDatabase',10,owned=True)],identifier='x'))
        tx=Mock()
        with patch.object(u,'write') as write:
            u.mutate(tx,c,'d'); self.assertIn('CREATE',write.call_args.args[1]);self.assertTrue(write.call_args.args[2]['props'][u.EDGE_OWNER])
            u.mutate(tx,c,'d',True); self.assertIn('WHERE r.benchmarkUpdateEdge=true DELETE r',write.call_args.args[1]);self.assertEqual(write.call_args.args[2],{'node':999,'target':10})

    def test_committed_update_and_maintenance_share_transaction(self):
        session=MagicMock();tx=session.begin_transaction.return_value.__enter__.return_value
        c=case('R4',state('R4'),state('R4',[u.edge('referenceDatabase',10,owned=True)]))
        with patch.object(u,'mutate') as change,patch.object(u,'maintain') as maintain:
            u.committed_mutation(session,c,'d');change.assert_called_once_with(tx,c,'d',False);maintain.assert_called_once_with(tx,'R4',999,'d');tx.commit.assert_called_once()
        with patch.object(u,'mutate'),patch.object(u,'maintain') as maintain:
            out=u.committed_mutation(session,c,'a');maintain.assert_not_called();self.assertEqual(out[2],0)

    def test_cleanup_refuses_unknown_node_state(self):
        c=case('R1',None,state('R1'));session=Mock()
        with patch.object(u,'read_state',return_value=state('R1',speciesName='unowned')),patch.object(u,'remove_node') as delete:
            with self.assertRaises(RuntimeError): u.cleanup(session,c,'a')
            delete.assert_not_called()

    def test_recovery_rejects_mismatched_provenance(self):
        with tempfile.TemporaryDirectory() as d:
            workspace=Path(d);p=workspace/'runs'/'1_r1_updates'/'a'/'operation.json'
            save_checkpoint(p,dict(status='active',case=case('R1',None,state('R1')),configuration='a',copy_sha256='wrong',experiment_sha256=u.experiment_hashes()))
            driver=Mock()
            with self.assertRaises(RuntimeError): u.recover(driver,workspace,{'database':'neo4j'},'expected')
            driver.session.assert_not_called()


class UpdateStatistics(unittest.TestCase):
    def test_complete_sample_and_reject_bad_values(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);save_checkpoint(folder/'metadata.json',dict(status='complete',expected_targeted=1,scopes=[{'node':1}]))
            rows=[]
            for seq,(phase,i) in enumerate(u.schedule(),1):
                row={f:1.0 for f in u.METRICS};row.update(sequence=seq,phase=phase,repetition=i,started_utc='test',
                    discovery_before_ms=1,discovery_after_ms=1,discovery_ms=2,end_to_end_ms=4,affected_scopes=1,
                    violations=1,expected=1,valid=True,validation_server_available_ms=0,validation_server_consumed_ms=1)
                rows.append(row)
            def write():
                with (folder/'update_timings.csv').open('w',newline='') as stream:
                    w=csv.DictWriter(stream,fieldnames=u.FIELDS);w.writeheader();w.writerows(rows)
            write();result=u.analyze_config(folder);self.assertEqual(result['measured_cycles'],30);self.assertEqual(result['statistics']['end_to_end_ms']['median_ms'],4)
            rows[0]['end_to_end_ms']=99;write()
            with self.assertRaises(RuntimeError):u.analyze_config(folder)
            rows[0]['end_to_end_ms']=4;rows.pop();write()
            with self.assertRaises(RuntimeError):u.analyze_config(folder)

    def test_checkpoint_detects_tampering(self):
        from benchmark.workflow import checked_artifacts
        from benchmark.runner import source_hashes
        with tempfile.TemporaryDirectory() as d:
            w=Path(d);folder=w/'runs'/'1_r1_updates';folder.mkdir(parents=True);p=folder/'case.json';p.write_text('{}')
            save_checkpoint(w/'r1_updates.json',dict(status='complete',copy_sha256='copy',code_sha256=source_hashes(),experiment_sha256=u.experiment_hashes(),artifacts=checked_artifacts(folder),configurations=['a'],folder=str(folder.relative_to(w))))
            self.assertEqual(u.verify_completed(w,'R1','copy'),folder)
            p.write_text('{"changed":true}')
            with self.assertRaises(RuntimeError):u.verify_completed(w,'R1','copy')


class OrchestrationTests(unittest.TestCase):
    def test_simulated_complete_r4_configuration_and_exact_reset(self):
        r='R4';b=baseline();b[r]=witnesses.normalize(r,[dict(identifier='x',database=10,nodes=[1,2])])
        c=case(r,state(r,identifier='x'),state(r,[u.edge('referenceDatabase',10,owned=True)],identifier='x'))
        config='d';before=u.helper_state(r,config,c['before']);after=u.helper_state(r,config,c['after'])
        current=[None]; commits=[]
        def require(session,node,value): self.assertEqual(current[0],value)
        def create(tx,case,value,config): current[0]=before
        def change(session,case,config,reverse=False):
            self.assertEqual(current[0],after if reverse else before)
            current[0]=before if reverse else after;commits.append(reverse)
            return 1.0,.3,.2,.4
        def discover(session,case): return u.expected_scopes(c,'before' if current[0]==before else 'after')
        def clean(session,case,config): self.assertEqual(current[0],before);current[0]=None
        def execute(session,plan):
            summary=SimpleNamespace(counters=SimpleNamespace(contains_updates=False,contains_system_updates=False),result_available_after=0,result_consumed_after=1)
            return [([{'violations':len(expected)}],summary) for _,expected in plan]
        summary=SimpleNamespace(profile={'operatorType':'mock'})
        driver=MagicMock()
        with tempfile.TemporaryDirectory() as d, patch.multiple(u, require_state=require, create_node=create,
            committed_mutation=change,discover=discover,cleanup=clean,execute_plan=execute,
            prepare_configuration=Mock(return_value={}),check_full=Mock(),verify_scope_details=Mock()), \
            patch.object(u.environment,'capture',return_value={}),patch.object(u.helpers,'verify_values',return_value={}), \
            patch.object(u.targeted,'read_rows',return_value=([{'violations':1}],summary)):
            folder=Path(d)/'d'
            u.run_configuration(driver,SimpleNamespace(conditions=None),{'database':'neo4j'},folder,c,config,b,'copy')
            self.assertEqual(commits,[v for _ in range(33) for v in (False,True)])
            self.assertIsNone(current[0]);self.assertEqual(json.loads((folder/'operation.json').read_text())['status'],'restored')
            self.assertEqual(u.analyze_config(folder)['measured_cycles'],30)

    def test_recovery_checks_original_before_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            w=Path(d);p=w/'runs'/'1_r1_updates'/'a'/'operation.json';c=case('R1',None,state('R1'))
            save_checkpoint(p,dict(status='active',case=c,configuration='a',copy_sha256='copy',experiment_sha256=u.experiment_hashes()))
            driver=MagicMock();copy={'database':'neo4j','snapshot':{'fingerprint':{}}};events=[]
            with patch.object(u,'verify_projected_original',side_effect=lambda *a:events.append('projected')), \
                 patch.object(u,'cleanup',side_effect=lambda *a:events.append('cleanup')), \
                 patch.object(u,'snapshot',return_value={}),patch.object(u,'require_matching_graph',side_effect=lambda *a:events.append('verified')):
                u.recover(driver,w,copy,'copy')
            self.assertEqual(events,['projected','cleanup','verified'])
            self.assertEqual(json.loads(p.read_text())['status'],'restored')
