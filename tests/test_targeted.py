"""Regression tests for scoped validation and matched timing evidence."""
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from benchmark.analysis import witnesses, report
from benchmark.experiments import targeted as t
from benchmark.integrity import save_checkpoint
from benchmark.runner import FIELDS


class ScopeTests(unittest.TestCase):
    def test_all_rules_have_count_and_detail_queries(self):
        self.assertEqual(set(t.COUNT), set(t.SCOPE_FIELDS))
        self.assertEqual(set(t.DETAIL), set(t.COUNT))
        for rule in t.COUNT:
            self.assertTrue(t.COUNT[rule].startswith('CYPHER 25\n'))
            self.assertIn('AS violations', t.COUNT[rule])
            self.assertNotIn('AS violations', t.DETAIL[rule])
            for field in t.SCOPE_FIELDS[rule]:
                self.assertIn('$'+field, t.COUNT[rule])
                self.assertIn('$'+field, t.DETAIL[rule])

    def test_composite_projection_matches_both_components(self):
        rows = [{'identifier':'a','database':1,'nodes':[3,4]},
                {'identifier':'a','database':2,'nodes':[5,6]}]
        baseline=witnesses.normalize('R4',rows)
        self.assertEqual(t.project('R4',baseline,{'identifier':'a','database':2}),witnesses.normalize('R4',rows[1:]))
        self.assertEqual(t.project('R4',baseline,{'identifier':'a','database':3}),[])

    def test_sets_use_exact_descriptor_and_empty_anchor(self):
        p=t.scope('R5',dict(members=[3,1,1],compartments=[7],cellTypes=[]))
        self.assertEqual(p,dict(members=[1,3],compartments=[7],cellTypes=[],anchor=1))
        self.assertIsNone(t.scope('R5',dict(members=[],compartments=[],cellTypes=[]))['anchor'])
        self.assertIn('NOT EXISTS', t.COUNT['R5'])
        self.assertIn('RETURN DISTINCT n', t.COUNT['R5'])
        a=dict(members=[1,3],compartments=[7],cellTypes=[],nodes=[4,5])
        b=dict(a,cellTypes=[9],nodes=[6,8])
        self.assertEqual(t.project('R5',witnesses.normalize('R5',[a,b]),p),witnesses.normalize('R5',[a]))

    def test_r3_projection_preserves_parallel_relationships(self):
        a=dict(source=1,target=2,relationship={'rank':1.5})
        b=dict(source=3,target=2,relationship={})
        self.assertEqual(t.project('R3',witnesses.normalize('R3',[a,a,b]),{'source':1}),witnesses.normalize('R3',[a,a]))

    def test_fixture_expected_counts_cover_positive_and_negative(self):
        for rule,params in t.FIXTURE_SCOPES.items():
            self.assertEqual(len(params),len(t.FIXTURE_SCOPE_COUNTS[rule]))
            self.assertIn(0,t.FIXTURE_SCOPE_COUNTS[rule])
            self.assertIn(1,t.FIXTURE_SCOPE_COUNTS[rule])

    def test_equal_count_wrong_witness_rejected(self):
        expected=witnesses.normalize('R2',[dict(node=1,references=2)])
        summary=SimpleNamespace(counters=SimpleNamespace(contains_updates=False,contains_system_updates=False))
        session=Mock()
        session.run.return_value=SimpleNamespace(data=lambda:[dict(node=1,references=3)],consume=lambda:summary)
        with self.assertRaises(RuntimeError):
            t.check_case(session,'R2',{'node':1},expected)

    def test_execute_parameterized_count_and_reject_updates(self):
        summary=SimpleNamespace(counters=SimpleNamespace(contains_updates=False,contains_system_updates=False),result_available_after=1,result_consumed_after=2)
        class Result:
            def __iter__(self): return iter([{'violations':1}])
            def consume(self): return summary
        session=Mock(); session.run.return_value=Result()
        row=t.execute(session,t.COUNT['R4'],{'identifier':'a','database':1},'targeted',1,'measured',1,1)
        self.assertTrue(row['valid'])
        session.run.assert_called_once_with(t.COUNT['R4'],parameters={'identifier':'a','database':1})
        summary.counters.contains_updates=True
        self.assertFalse(t.execute(session,t.COUNT['R4'],{},'targeted',1,'measured',1,1)['valid'])


class TimingTests(unittest.TestCase):
    def test_balanced_schedule(self):
        rows=list(t.schedule())
        self.assertEqual(len(rows),66)
        measured=[row for row in rows if row[0]=='measured']
        self.assertEqual(sum(row[2]=='full' for row in measured[::2]),15)
        self.assertEqual(sum(row[2]=='targeted' for row in measured[::2]),15)

    def test_analyze_scoped_sample_and_reject_wrong_order(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            save_checkpoint(folder/'metadata.json',dict(status='complete',expected={'full':9106,'targeted':1}))
            rows=[]
            for seq,(phase,i,mode) in enumerate(t.schedule(),1):
                count=9106 if mode=='full' else 1
                rows.append(dict(sequence=seq,phase=phase,repetition=i,query_id=mode,started_utc='test',
                    client_elapsed_ms=4 if mode=='full' else 2,server_available_ms=1,server_consumed_ms=1,
                    violations=count,expected=count,valid=True))
            def write():
                with (folder/'raw_timings.csv').open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=FIELDS);w.writeheader();w.writerows(rows)
            write()
            self.assertEqual(t.analyze_case(folder)['comparison']['median_ratio'],2)
            self.assertEqual(t.analyze_case(folder)['statistics']['targeted']['n'],30)
            rows[0]['violations']=0;write()
            with self.assertRaises(ValueError): t.analyze_case(folder)
            rows[0]['violations']=9106;rows[0],rows[1]=rows[1],rows[0];write()
            with self.assertRaises(RuntimeError): t.analyze_case(folder)
