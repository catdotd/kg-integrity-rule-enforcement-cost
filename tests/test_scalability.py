"""Verify extraction planning without an installed or running Neo4j server."""
import unittest
from unittest.mock import patch
from benchmark.analysis import witnesses
from benchmark.experiments import scalability as s, targeted
from benchmark.integrity import summarize_records


def baseline():
    return {f'R{i}':[] for i in range(1,8)}


def node(i,labels=(),**props):
    return {'identity':i,'labels':['DatabaseObject',*labels],'properties':dict(dbId=i,**props)}


def edge(a,b,kind,**props):
    return {'start':a,'end':b,'relationship_type':kind,'properties':props}


class PlanningTests(unittest.TestCase):
    def test_prefix_order_is_deterministic(self):
        ranked,cuts=s.prefixes([{'species':3,'associations':25},{'species':2,'associations':25},
                               {'species':1,'associations':50}])
        self.assertEqual([r['species'] for r in ranked],[1,2,3])
        self.assertEqual(cuts,[1,2,3])
        self.assertEqual(s.prefixes(list(reversed(ranked))),(ranked,cuts))

    def test_closure_fixed_point_and_nesting(self):
        adjacency={1:{2,3},2:{4},3:{1},4:{5},5:set(),6:{7},7:{5}}
        dependencies=lambda front:set().union(*(adjacency[n] for n in front))
        small=s.closure({1},dependencies)
        medium=s.closure({6},dependencies,small)
        self.assertEqual(small,{1,2,3,4,5});self.assertEqual(medium,set(range(1,8)))
        self.assertEqual(s.closure(medium,dependencies),medium)

    def test_required_boundary_edges(self):
        for kind,flags in [('referenceDatabase',(True,False,False)),('hasMember',(False,True,False)),
                           ('compartment',(False,True,False)),('cellType',(False,True,False)),
                           ('hasEvent',(False,False,True)),('species',(False,False,False))]:
            self.assertTrue(s.required_edge(kind,*flags))
        self.assertFalse(s.required_edge('crossReference',True,True,True))
        self.assertFalse(s.required_edge('hasEvent',False,False,False))

    def test_projection_keeps_exact_group_membership_and_parallel_edges(self):
        b=baseline()
        b['R2']=witnesses.normalize('R2',[{'node':1,'references':2},{'node':9,'references':2}])
        r={'source':1,'target':10,'relationship':{'value':1.5}}
        b['R3']=witnesses.normalize('R3',[r,r,dict(r,source=9)])
        b['R4']=witnesses.normalize('R4',[{'identifier':'a','database':10,'nodes':[1,2,9]},
                                          {'identifier':'b','database':10,'nodes':[3,9]}])
        b['R5']=witnesses.normalize('R5',[{'members':[7],'compartments':[],'cellTypes':[],'nodes':[4,5,9]}])
        b['R6']=witnesses.normalize('R6',[{'node':4},{'node':9}])
        b['R7']=witnesses.normalize('R7',[{'node':5},{'node':9}])
        p=s.project_witnesses(b,{1,2,3,4,5,7,10})
        self.assertEqual([len(p[f'R{i}']) for i in range(1,8)],[0,1,2,1,1,1,1])
        self.assertEqual(targeted.unpack(p['R4'][0])['nodes'],[1,2])
        self.assertEqual(targeted.unpack(p['R5'][0])['nodes'],[4,5])
        self.assertEqual(p['R3'],witnesses.normalize('R3',[r,r]))

    def test_projection_rejects_nonunique_reference_ids(self):
        b=baseline();b['R1']=witnesses.normalize('R1',[{'identifier':1,'occurrences':2}])
        with self.assertRaises(RuntimeError): s.project_witnesses(b,{1})

    def test_fingerprint_matches_existing_method(self):
        records=[node(1,['Species'],name=['a','b'],value=1.25),node(2),node(3)]
        for items in (records,[edge(1,2,'species',n=2),edge(1,2,'species',n=2),edge(2,1,'species')]):
            accumulator=s.Fingerprint()
            for row in reversed(items): accumulator.add(s.record_number(row))
            self.assertEqual(accumulator.value(),summarize_records(items))

    def graph(self):
        nodes=[node(1,['DatabaseIdentifier'],identifier='x'),node(2,['ReferenceDatabase']),
               node(3,['Pathway'],speciesName='a'),node(4,['Pathway']),node(5,['Species']),
               node(6,['DefinedSet']),node(7),node(8)]
        edges=[edge(1,2,'referenceDatabase'),edge(1,2,'referenceDatabase'),edge(3,4,'hasEvent'),
               edge(3,5,'species'),edge(6,7,'hasMember'),edge(6,7,'hasMember'),edge(1,8,'crossReference')]
        return nodes,edges,{'nodes':summarize_records(nodes),'relationships':summarize_records(edges)}

    def test_stream_projection_matches_independent_induced_graph(self):
        nodes,edges,full=self.graph(); ids={1,2,3,4,5,6,7}
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            out=s.measure_projection(None,{'small':{'ids':ids}},baseline(),full)
        a=out['small']; self.assertEqual(a['nodes'],7);self.assertEqual(a['relationships'],6)
        self.assertEqual(a['fingerprint']['nodes'],summarize_records([n for n in nodes if n['identity'] in ids]))
        self.assertEqual(a['fingerprint']['relationships'],summarize_records([e for e in edges if e['start'] in ids and e['end'] in ids]))
        self.assertEqual(a['omitted_outgoing_boundary_edges'],{'crossReference':1})
        self.assertEqual(a['rule_populations'],{'R1':7,'R2':1,'R3':2,'R4':1,'R5':1,'R6':2,'R7':1})
        self.assertEqual(a['pathway_edges'],1)
        self.assertEqual(a['complete_reference_edges'],2)

    def test_missing_dependency_fails_even_if_full_fingerprint_matches(self):
        nodes,edges,full=self.graph()
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            with self.assertRaisesRegex(RuntimeError,'required referenceDatabase'):
                s.measure_projection(None,{'bad':{'ids':{1,3,4,5,6,7}}},baseline(),full)

    def test_changed_source_fails(self):
        nodes,edges,full=self.graph();nodes[0]['properties']['identifier']='changed'
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            with self.assertRaisesRegex(RuntimeError,'Source node fingerprint'):
                s.measure_projection(None,{},baseline(),full)

    def test_selection_requires_separation_and_coverage(self):
        candidates={'a':{'ids':set(range(20))},'b':{'ids':set(range(55))},'c':{'ids':set(range(80))}}
        def stats(n): return {'nodes':n,'relationships':n*3,'pathway_edges':1,'rule_populations':{f'R{i}':1 for i in range(1,8)}}
        values={k:stats(len(v['ids'])) for k,v in candidates.items()};values['full']=stats(100)
        self.assertEqual(s.select_pair(candidates,values),['a','b','full'])
        values['a']['rule_populations']['R5']=0
        self.assertEqual(s.select_pair(candidates,values),['b','c','full'])
        values['c']['relationships']=285
        self.assertIsNone(s.select_pair(candidates,values))

    def test_workload(self):
        self.assertEqual(s.workload()['measured_executions'],2340)
        self.assertEqual(s.workload()['warmups'],234)
        self.assertEqual(s.workload()['profiles'],78)

    def test_refined_membership_avoids_undirected_neighbors(self):
        species=[{'species':10,'associations':1},{'species':20,'associations':1}]
        seeds={10:{1},20:{2}}
        deps={1:{3},2:{4},3:{5},4:set(),5:set(),10:set(),20:set(),99:set()}
        def ids(session,query,values):
            if query==s.SEEDS:
                return set().union(*(seeds[n] for n in values))
            self.assertEqual(query,s.REFINED_DEPENDENCIES)
            return set().union(*(deps[n] for n in values))
        with patch.object(s,'rows',return_value=iter([{'node':99}])), patch.object(s,'ids_for',side_effect=ids):
            result=s.candidate_memberships(None,species,[1,2],refined=True)
        self.assertEqual(result['prefix_1']['ids'],{1,3,5,10,99})
        self.assertEqual(result['prefix_2']['ids'],{1,2,3,4,5,10,20,99})

    def test_refined_query_preserves_required_predicates(self):
        self.assertIn("type(r)='species'",s.REFINED_DEPENDENCIES)
        self.assertIn("n:DatabaseIdentifier AND type(r)='referenceDatabase'",s.REFINED_DEPENDENCIES)
        self.assertIn("n:DefinedSet AND type(r) IN ['hasMember','compartment','cellType']",s.REFINED_DEPENDENCIES)
        self.assertIn("n:Pathway AND type(r)='hasEvent'",s.REFINED_DEPENDENCIES)
        self.assertIn("m:DatabaseIdentifier AND type(r)='crossReference'",s.REFINED_DEPENDENCIES)
        self.assertNotIn("inferredTo",s.REFINED_DEPENDENCIES)

    def test_selection_allows_constant_rule_and_pathway_populations(self):
        candidates={'a':{'ids':set(range(20))},'b':{'ids':set(range(55))}}
        def stats(n):
            return {'nodes':n,'relationships':n*3,'pathway_edges':10,
                    'rule_populations':{f'R{i}':10 for i in range(1,8)}}
        values={k:stats(len(v['ids'])) for k,v in candidates.items()}
        values['full']=stats(100)
        self.assertEqual(s.select_pair(candidates,values),['a','b','full'])
        values['a']['rule_populations']['R5']=0
        self.assertIsNone(s.select_pair(candidates,values))

    def test_reference_predicates_use_documented_target_classes(self):
        expected={'crossReference':'DatabaseIdentifier','referenceEntity':'ReferenceEntity',
                  'referenceGene':'ReferenceDNASequence','referenceSequence':'ReferenceSequence',
                  'referenceTranscript':'ReferenceRNASequence'}
        self.assertEqual(s.CONTEXT_TARGETS,expected)
        for kind,label in expected.items():
            self.assertIn(f"(m:{label} AND type(r)='{kind}')",s.REFINED_DEPENDENCIES)
        self.assertTrue(s.REFINED_DEPENDENCIES.startswith(s.DEPENDENCIES.split('RETURN DISTINCT')[0]))

    def test_context_boundary_check_distinguishes_expected_target_type(self):
        nodes=[node(1),node(2,['ReferenceDNASequence','ReferenceSequence','ReferenceEntity']),
               node(3,['ReferenceRNASequence','ReferenceSequence','ReferenceEntity'])]
        edges=[edge(1,2,'referenceGene'),edge(1,3,'referenceGene')]
        full={'nodes':summarize_records(nodes),'relationships':summarize_records(edges)}
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            with self.assertRaisesRegex(RuntimeError,'selected reference referenceGene'):
                s.measure_projection(None,{'bad':{'ids':{1}}},baseline(),full,refined=True)
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            result=s.measure_projection(None,{'good':{'ids':{1,2}}},baseline(),full,refined=True)
        self.assertEqual(result['good']['selected_reference_boundary_edges'],0)
        self.assertEqual(result['good']['omitted_outgoing_boundary_edges'],{'referenceGene':1})

    def test_observed_schema_audit_counts_and_classification(self):
        records=[{'relationship':'referenceGene','source_labels':['ReferenceGeneProduct','DatabaseObject'],
                  'target_labels':['ReferenceDNASequence','DatabaseObject'],'relationships':3},
                 {'relationship':'referenceGene','source_labels':['DatabaseObject','ReferenceGeneProduct'],
                  'target_labels':['DatabaseObject','ReferenceDNASequence'],'relationships':2},
                 {'relationship':'referenceDatabase','source_labels':['DatabaseIdentifier'],
                  'target_labels':['DatabaseObject'],'relationships':1}]
        with patch.object(s,'rows',return_value=iter(records)):
            audited=s.audit_schema(None,{'referenceGene':5,'referenceDatabase':1})
        self.assertEqual(len(audited),2)
        self.assertTrue(audited[0]['validation_dependency'])
        self.assertTrue(audited[1]['reference_context'])
        self.assertEqual(audited[1]['relationships'],5)
        with patch.object(s,'rows',return_value=iter(records)):
            with self.assertRaisesRegex(RuntimeError,'counts differ'):
                s.audit_schema(None,{'referenceGene':6,'referenceDatabase':1})

    def test_workload_metrics_count_distinct_collection_targets(self):
        nodes,edges,full=self.graph()
        with patch.object(s,'rows',side_effect=[iter(nodes),iter(edges)]):
            result=s.measure_projection(None,{'small':{'ids':{1,2,3,4,5,6,7}}},baseline(),full)
        workload=result['small']['workload_characteristics']
        self.assertEqual(workload['R5_collections']['hasMember'],
                         {'relationships':2,'distinct_targets_sum':1,'maximum_cardinality':1,'empty_collections':0})
        self.assertEqual(workload['R5_distinct_descriptors'],1)
        self.assertIsNone(workload['R4_distinct_composite_identities'])
        self.assertEqual(workload['R4_complete_reference_degree_by_target'],{2:2})
        self.assertEqual(workload['R7_eligible_source_species_edges'],1)


if __name__=='__main__': unittest.main()
