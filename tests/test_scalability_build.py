import unittest
from unittest.mock import patch, MagicMock
from types import SimpleNamespace
from benchmark.experiments import scalability_build as b
from benchmark.experiments import scalability as s


class BuildTests(unittest.TestCase):
    def test_destination_names_not_source_names(self):
        self.assertEqual(len(set(b.NAMES.values())), 2)
        self.assertFalse(set(b.NAMES.values()) & {'system','neo4j','reactome','reactomeexperiment','reactomesource'})

    def test_storage_guard(self):
        evidence={'volumes':[{'path':'/tmp','required_free_bytes':b.RESERVE*2}]}
        with patch.object(b.shutil,'disk_usage',return_value=SimpleNamespace(free=b.RESERVE)):
            b.guard_space(evidence)
            with self.assertRaises(RuntimeError): b.guard_space(evidence, initial=True)

    def test_copy_induced_parallel_edges(self):
        one={'start':1,'end':2,'relationship_type':'hasMember','properties':{'order':1}}
        outside={'start':1,'end':3,'relationship_type':'hasMember','properties':{}}
        rows=[one,one.copy(),outside]
        target=MagicMock()
        target.run.return_value.consume.return_value.counters.relationships_created=2
        with patch.object(s,'rows',return_value=iter(rows)), patch.object(b,'guard_space'):
            got,count=b.copy_records(None,target,s.EDGE_SCAN,b.CREATE_EDGES,{1,2},False,{})
        self.assertEqual(count,2)
        self.assertEqual(got['count'],3)
        self.assertIn('CREATE (a)-[r:',b.CREATE_EDGES)
        self.assertNotIn('MERGE',b.CREATE_EDGES)

    def test_copy_rejects_missing_endpoint(self):
        target=MagicMock(); target.run.return_value.consume.return_value.counters.relationships_created=0
        rows=[{'start':1,'end':2,'relationship_type':'hasMember','properties':{}}]
        with patch.object(s,'rows',return_value=iter(rows)), patch.object(b,'guard_space'):
            with self.assertRaises(RuntimeError): b.copy_records(None,target,s.EDGE_SCAN,b.CREATE_EDGES,{1,2},False,{})

    def test_copy_preserves_node_properties(self):
        row={'identity':1,'labels':['DatabaseObject','DefinedSet'],'properties':{'dbId':1,'name':['a','b']}}
        target=MagicMock(); target.run.return_value.consume.return_value.counters.nodes_created=1
        with patch.object(s,'rows',return_value=iter([row])), patch.object(b,'guard_space'):
            _,count=b.copy_records(None,target,s.NODE_SCAN,b.CREATE_NODES,{1},True,{})
        self.assertEqual(count,1)
        self.assertIn('SET n = row.properties',b.CREATE_NODES)


if __name__=='__main__': unittest.main()
